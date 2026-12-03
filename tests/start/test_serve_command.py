import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from src.start import commands


def test_serve_runs_uvicorn_and_hard_exits_after_graceful_shutdown(monkeypatch):
    uvicorn_calls: list[tuple[str, dict[str, Any]]] = []
    exit_codes: list[int] = []

    def fake_uvicorn_run(app_target: str, **kwargs: Any) -> None:
        uvicorn_calls.append((app_target, kwargs))

    monkeypatch.setattr("uvicorn.run", fake_uvicorn_run)
    monkeypatch.setattr(commands.os, "_exit", exit_codes.append)

    result = CliRunner().invoke(
        commands.main,
        [
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            "9000",
            "--timeout-graceful-shutdown",
            "7",
            "--log-config",
            "/app/src/api/uvicorn_config.json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert exit_codes == [0]
    assert uvicorn_calls == [
        (
            "src.api.app:app",
            {
                "host": "127.0.0.1",
                "port": 9000,
                "workers": 1,
                "timeout_graceful_shutdown": 7,
                "log_config": "/app/src/api/uvicorn_config.json",
            },
        )
    ]


def test_serve_omits_log_config_when_not_provided(monkeypatch):
    uvicorn_calls: list[dict[str, Any]] = []
    exit_codes: list[int] = []

    monkeypatch.setattr(
        "uvicorn.run",
        lambda _app_target, **kwargs: uvicorn_calls.append(kwargs),
    )
    monkeypatch.setattr(commands.os, "_exit", exit_codes.append)

    result = CliRunner().invoke(commands.main, ["serve"])

    assert result.exit_code == 0, result.output
    assert exit_codes == [0]
    assert uvicorn_calls == [
        {
            "host": "0.0.0.0",
            "port": 8000,
            "workers": 1,
            "timeout_graceful_shutdown": 5,
        }
    ]


def test_serve_preserves_nonzero_exit_code_on_startup_failure(monkeypatch):
    exit_codes: list[int] = []

    def fake_uvicorn_run(_app_target: str, **_kwargs: Any) -> None:
        sys.exit(3)

    monkeypatch.setattr("uvicorn.run", fake_uvicorn_run)
    monkeypatch.setattr(commands.os, "_exit", exit_codes.append)

    result = CliRunner().invoke(commands.main, ["serve"])

    assert result.exit_code == 3
    assert exit_codes == []


def test_serve_exits_immediately_despite_pending_thread_pool_work():
    # 真实子进程验证：后台 daemon 线程持有运行中的 ThreadPoolExecutor 时，
    # serve 在 uvicorn.run 返回后会刷新输出并跳过 atexit._python_exit 立即退出。
    repo_root = Path(__file__).resolve().parents[2]
    script = textwrap.dedent(
        """
        import sys
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        import uvicorn
        from src.start.commands import main

        started = threading.Event()
        holder = []

        def fake_uvicorn_run(_app_target, **_kwargs):
            def background_worker():
                pool = ThreadPoolExecutor(max_workers=1)
                holder.append(pool)
                def slow_task():
                    started.set()
                    time.sleep(30)
                pool.submit(slow_task)
                time.sleep(30)

            threading.Thread(target=background_worker, daemon=True).start()
            assert started.wait(timeout=5.0)
            sys.stdout.write("uvicorn-shutdown-flushed\\n")

        uvicorn.run = fake_uvicorn_run
        main(["serve"], standalone_mode=False)
        """
    )

    started_at = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    elapsed = time.monotonic() - started_at

    assert result.returncode == 0, result.stderr
    assert "uvicorn-shutdown-flushed" in result.stdout
    assert elapsed < 4.0
