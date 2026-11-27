import json
import logging
import logging.config
import zipfile
from pathlib import Path

from loguru import logger

from src.common import logging as app_logging
from src.schema.system.logs import LogExportRange
from src.service.system import log_export_service


def _read_logs(log_dir: Path) -> str:
    return "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(log_dir.glob("app.log*"), reverse=True)
    )


def test_configure_logging_writes_uvicorn_and_loguru_to_rotated_file(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(app_logging, "_LOG_MAX_BYTES", 1024)
    monkeypatch.setattr(app_logging, "_LOG_BACKUP_COUNT", 10)
    monkeypatch.setattr(log_export_service, "LOG_DIR", tmp_path)
    app_logging.configure_logging(enable_file_log=True, log_dir=tmp_path)
    try:
        logging.getLogger("uvicorn.error").info("uvicorn-error-marker")
        logging.getLogger("uvicorn.access").info("uvicorn-access-marker")
        logger.info("loguru-marker")
        combined = (tmp_path / "app.log").read_text(encoding="utf-8")
        assert "uvicorn-error-marker" in combined
        assert "uvicorn-access-marker" in combined
        assert "loguru-marker" in combined
        # loguru 写盘不应产生多余空行。
        assert "\n\n" not in combined
        for index in range(10):
            logging.getLogger("src.test").warning(
                "rotation-padding-%s-%s", index, "x" * 40
            )
        logger.info("loguru-after-rotation")

        assert (tmp_path / "app.log.1").is_file()
        combined = _read_logs(tmp_path)
        assert "uvicorn-error-marker" in combined
        assert "uvicorn-access-marker" in combined
        assert "loguru-marker" in combined
        assert "loguru-after-rotation" in combined

        archive = log_export_service.build_archive(
            export_range=LogExportRange.LAST_24_HOURS,
            redact_sensitive=False,
        )
        try:
            with zipfile.ZipFile(archive.stream) as zipped:
                exported = zipped.read("app.log").decode("utf-8")
        finally:
            archive.stream.close()
        assert "uvicorn-error-marker" in exported
        assert "uvicorn-access-marker" in exported
        assert "loguru-marker" in exported
        assert "loguru-after-rotation" in exported
    finally:
        app_logging.configure_logging()


def test_uvicorn_config_does_not_duplicate_error_logs_to_stderr(tmp_path, capsys):
    config_path = (
        Path(__file__).resolve().parents[2] / "src" / "api" / "uvicorn_config.json"
    )
    uvicorn_logger = logging.getLogger("uvicorn")
    access_logger = logging.getLogger("uvicorn.access")
    orig_uvicorn_handlers = list(uvicorn_logger.handlers)
    orig_uvicorn_propagate = uvicorn_logger.propagate
    orig_access_handlers = list(access_logger.handlers)
    orig_access_propagate = access_logger.propagate
    try:
        logging.config.dictConfig(json.loads(config_path.read_text(encoding="utf-8")))
        app_logging.configure_logging(enable_file_log=True, log_dir=tmp_path)
        capsys.readouterr()

        logging.getLogger("uvicorn.error").info("single-uvicorn-error")

        stderr = capsys.readouterr().err
        assert stderr.count("single-uvicorn-error") == 1
        app_log = (tmp_path / "app.log").read_text(encoding="utf-8")
        assert app_log.count("single-uvicorn-error") == 1
    finally:
        app_logging.configure_logging()
        uvicorn_logger.handlers[:] = orig_uvicorn_handlers
        uvicorn_logger.propagate = orig_uvicorn_propagate
        access_logger.handlers[:] = orig_access_handlers
        access_logger.propagate = orig_access_propagate
