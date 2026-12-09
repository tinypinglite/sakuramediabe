import json
import logging
import logging.config
import shutil
import signal
import subprocess
import warnings
import zipfile
from pathlib import Path

import pytest
from loguru import logger

from src.common import logging as app_logging
from src.common.runtime_time import runtime_now
from src.schema.system.logs import LogExportRange
from src.service.system import log_export_service

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _compile_log_rotator(tmp_path: Path) -> Path:
    compiler = shutil.which("cc") or shutil.which("gcc")
    if compiler is None:
        pytest.skip("C compiler unavailable")
    binary = tmp_path / "log-rotator"
    subprocess.run(
        [
            compiler,
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(binary),
            str(_REPO_ROOT / "docker" / "backend" / "log_rotator.c"),
        ],
        check=True,
    )
    return binary


def test_configure_logging_formats_stdlib_warnings_and_uvicorn_without_duplicates(capsys):
    config_path = _REPO_ROOT / "src" / "api" / "uvicorn_config.json"
    uvicorn_logger = logging.getLogger("uvicorn")
    access_logger = logging.getLogger("uvicorn.access")
    orig_uvicorn_handlers = list(uvicorn_logger.handlers)
    orig_uvicorn_propagate = uvicorn_logger.propagate
    orig_access_handlers = list(access_logger.handlers)
    orig_access_propagate = access_logger.propagate
    try:
        logging.config.dictConfig(json.loads(config_path.read_text(encoding="utf-8")))
        # pytest 的 warning 插件会覆盖 warnings.showwarning，先重置再验证 configure_logging 的接管行为。
        logging.captureWarnings(False)
        app_logging.configure_logging()
        capsys.readouterr()

        logging.getLogger("uvicorn.error").info("single-uvicorn-error")
        logging.getLogger("apscheduler.scheduler").info("stdlib-timestamp-marker")
        warnings.warn("captured-warning-marker", UserWarning, stacklevel=1)
        logger.info("loguru-marker")

        stderr = capsys.readouterr().err
        lines = [line for line in stderr.splitlines() if line.strip()]
        assert stderr.count("single-uvicorn-error") == 1
        assert "stdlib-timestamp-marker" in stderr
        assert "captured-warning-marker" in stderr
        assert "loguru-marker" in stderr
        # 所有输出行都必须以标准时间戳开头，确保导出器可按时间筛选。
        for marker in (
            "single-uvicorn-error",
            "stdlib-timestamp-marker",
            "captured-warning-marker",
            "loguru-marker",
        ):
            matched = [line for line in lines if marker in line]
            assert matched
            assert log_export_service._LOG_TIMESTAMP_PATTERN.match(matched[0])
    finally:
        app_logging.configure_logging()
        uvicorn_logger.handlers[:] = orig_uvicorn_handlers
        uvicorn_logger.propagate = orig_uvicorn_propagate
        access_logger.handlers[:] = orig_access_handlers
        access_logger.propagate = orig_access_propagate


def test_log_rotator_shifts_appends_ignores_sigterm_and_exports(tmp_path, monkeypatch):
    binary = _compile_log_rotator(tmp_path)
    log_path = tmp_path / "app.log"
    now_text = runtime_now().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    # 预置旧日志，验证重启追加不截断。
    log_path.write_text(f"{now_text},000 | INFO | preexisting-line\n", encoding="utf-8")

    proc = subprocess.Popen(
        [str(binary), str(log_path), "200", "2"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    # 先写并读回首行，确认 log-rotator 已进入主循环并完成 SIGTERM 忽略注册。
    ready_line = f"{now_text},050 | INFO | rotator-ready\n"
    proc.stdin.write(ready_line.encode("utf-8"))
    proc.stdin.flush()
    assert proc.stdout.readline().decode("utf-8") == ready_line
    # 发送 SIGTERM，轮转器必须忽略信号直到 stdin EOF。
    proc.send_signal(signal.SIGTERM)
    for idx in range(6):
        line = f"{now_text},10{idx} | INFO | rotated-entry-{idx}-" + ("x" * 60) + "\n"
        proc.stdin.write(line.encode("utf-8"))
        proc.stdin.flush()
    proc.stdin.close()
    stdout_bytes = proc.stdout.read()
    assert proc.wait(timeout=5) == 0

    stdout_text = stdout_bytes.decode("utf-8")
    assert "rotated-entry-0-" in stdout_text
    assert "rotated-entry-5-" in stdout_text
    assert (tmp_path / "app.log").is_file()
    assert (tmp_path / "app.log.1").is_file()
    assert (tmp_path / "app.log.2").is_file()
    assert not (tmp_path / "app.log.3").exists()

    monkeypatch.setattr(log_export_service, "LOG_DIR", tmp_path)
    archive = log_export_service.build_archive(
        export_range=LogExportRange.LAST_24_HOURS,
        redact_sensitive=False,
    )
    try:
        with zipfile.ZipFile(archive.stream) as zipped:
            exported = zipped.read("app.log").decode("utf-8")
    finally:
        archive.stream.close()
    assert "rotated-entry-5-" in exported


def test_get_task_logger_tags_stderr_without_creating_per_task_log_file(
    tmp_path, monkeypatch, capsys
):
    log_dir = tmp_path / "task-logs"
    monkeypatch.setattr("src.common.logging.settings.scheduler.log_dir", str(log_dir))
    app_logging.configure_logging()
    try:
        capsys.readouterr()
        app_logging.get_task_logger("download-task-sync").info("task-tag-marker")
        stderr = capsys.readouterr().err
        matched = [line for line in stderr.splitlines() if "task-tag-marker" in line]
        assert len(matched) == 1
        assert "[task=download-task-sync]" in matched[0]
        assert log_export_service._LOG_TIMESTAMP_PATTERN.match(matched[0])
        assert not (log_dir / "download-task-sync.log").exists()
    finally:
        app_logging.configure_logging()
