import os
import subprocess
import time
from pathlib import Path

import pytest


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


_DEFAULT_SERVER_BODY = (
    'printf "setpriv:%s\\n" "$*" >> "$LOG_PATH"\n'
    'printf "home:%s\\n" "${HOME:-}" >> "$LOG_PATH"\n'
    'printf "managed_restart:%s\\n" "${SAKURAMEDIA_MANAGED_RESTART:-}" >> "$LOG_PATH"\n'
    'echo "stdout-from-server"\n'
    'echo "stderr-from-server" >&2\n'
    'kill -TERM "$PPID" 2>/dev/null || true\n'
    'exit 0\n'
)


def _make_setpriv_stub(server_body: str = _DEFAULT_SERVER_BODY) -> str:
    # setpriv 既用于拉起 log-rotator，也用于拉起 uvicorn；按参数分流模拟，
    # log-rotator 支路直接透传给测试桩，保证真实 FIFO 管道和日志落盘都能被验到。
    return (
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *"log-rotator"* ]]; then\n'
        '  printf "rotator_setpriv:%s\\n" "$*" >> "$LOG_PATH"\n'
        "  shift 3\n"
        '  exec "$@"\n'
        "fi\n"
        f"{server_body}"
    )


def _build_fake_bin(
    bin_dir: Path,
    *,
    server_body: str = _DEFAULT_SERVER_BODY,
    fake_sleep: bool = True,
) -> None:
    for name, code in (
        ("id", 0),
        ("getent", 1),
        ("usermod", 0),
        ("groupmod", 0),
        ("useradd", 0),
    ):
        _write_executable(bin_dir / name, f"#!/usr/bin/env bash\nexit {code}\n")
    # entrypoint 用 GNU stat -c 语法查目录属主，macOS 上 BSD stat 参数不同，必须桩掉；
    # 固定回 0 让属主检查始终视为不匹配，从而触发下方 chown 桩记录调用。
    _write_executable(
        bin_dir / "stat",
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "-c" ] && { [ "$2" = "%u" ] || [ "$2" = "%g" ]; }; then\n'
        "  echo 0\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
    )
    _write_executable(
        bin_dir / "chown",
        "#!/usr/bin/env bash\n"
        'if [ -n "${CHOWN_LOG_PATH:-}" ]; then\n'
        '  printf \'chown:%s\\n\' "$*" >> "$CHOWN_LOG_PATH"\n'
        "fi\n"
        "exit 0\n",
    )
    if fake_sleep:
        _write_executable(
            bin_dir / "sleep",
            "#!/usr/bin/env bash\n"
            'printf \'sleep:%s\\n\' "$*" >> "$LOG_PATH"\n'
            "exit 0\n",
        )
    _write_executable(
        bin_dir / "su",
        "#!/usr/bin/env bash\n"
        'printf \'su:%s\\n\' "$*" >> "$LOG_PATH"\n'
        'case "$*" in\n'
        '  *"-m src.start.commands wait-db"*) [ "${FAIL_WAIT_DB:-0}" = "1" ] && exit 1 ;;\n'
        '  *"-m src.start.commands migrate"*) [ "${FAIL_MIGRATE:-0}" = "1" ] && exit 1 ;;\n'
        "esac\n"
        "exit 0\n",
    )
    _write_executable(
        bin_dir / "log-rotator",
        "#!/usr/bin/env bash\n"
        "trap '' TERM INT\n"
        'exec tee -a "$1"\n',
    )
    _write_executable(bin_dir / "setpriv", _make_setpriv_stub(server_body))


def _prepare_entrypoint_env(
    tmp_path: Path,
    *,
    fail_migrate: bool = False,
    fail_wait_db: bool = False,
    create_config: bool = True,
    chown_log: bool = False,
    server_body: str = _DEFAULT_SERVER_BODY,
    fake_sleep: bool = True,
) -> tuple[Path, Path, dict[str, str]]:
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "docker" / "backend" / "docker-entrypoint.sh"
    data_root = tmp_path / "data"
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "entrypoint.log"
    app_root = tmp_path / "app"

    (data_root / "config").mkdir(parents=True, exist_ok=True)
    if create_config:
        (data_root / "config" / "config.toml").write_text("", encoding="utf-8")
    bin_dir.mkdir(parents=True, exist_ok=True)
    app_root.mkdir(parents=True, exist_ok=True)
    _build_fake_bin(bin_dir, server_body=server_body, fake_sleep=fake_sleep)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "LOG_PATH": str(log_path),
            "FAIL_MIGRATE": "1" if fail_migrate else "0",
            "FAIL_WAIT_DB": "1" if fail_wait_db else "0",
            "PUID": "1000",
            "PGID": "1000",
            "SAKURAMEDIA_DATA_ROOT": str(data_root),
            "SAKURAMEDIA_APP_ROOT": str(app_root),
            "SAKURAMEDIA_SETPRIV_BIN": str(bin_dir / "setpriv"),
            "SAKURAMEDIA_LOG_ROTATOR_BIN": str(bin_dir / "log-rotator"),
            "SAKURAMEDIA_PYTHON_BIN": "python",
        }
    )
    if chown_log:
        env["CHOWN_LOG_PATH"] = str(tmp_path / "chown.log")
    return script_path, log_path, env


def _run_entrypoint(tmp_path: Path, *, args: list[str] | None = None, **kwargs):
    script_path, log_path, env = _prepare_entrypoint_env(tmp_path, **kwargs)
    command = ["bash", str(script_path), *(args or ["start"])]
    result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    lines = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return result, lines


def test_docker_entrypoint_runs_migrations_and_pipes_logs_to_app_log(tmp_path):
    result, lines = _run_entrypoint(tmp_path)

    assert result.returncode == 0, result.stderr
    for message in (
        "Waiting for database to become ready...",
        "Running database migrations...",
        "Bootstrapping default account and system playlists...",
        "Syncing plugin dependencies...",
        "Starting server...",
    ):
        assert message in result.stdout
    su_lines = [line for line in lines if line.startswith("su:")]
    assert [
        step
        for step in (
            "-m src.start.commands wait-db",
            "-m src.start.commands migrate",
            "-m src.start.commands initdb",
            "-m src.start.commands plugins install-bundled",
            "-m src.start.commands plugins sync-dependencies",
            "-m src.start.commands plugins validate-installation",
        )
        if any(step in line for line in su_lines)
    ]
    assert len(su_lines) == 6
    assert "-m src.start.commands wait-db" in su_lines[0]
    assert "-m src.start.commands migrate" in su_lines[1]
    assert "-m src.start.commands initdb" in su_lines[2]
    assert "-m src.start.commands plugins install-bundled" in su_lines[3]
    assert "-m src.start.commands plugins sync-dependencies" in su_lines[4]
    assert "-m src.start.commands plugins validate-installation" in su_lines[5]
    app_root = tmp_path / "app"
    assert (
        f"setpriv:--reuid=1000 --regid=1000 --clear-groups python -m src.start.commands serve "
        "--host 0.0.0.0 --port 8000 "
        "--timeout-graceful-shutdown 5 "
        f"--log-config {app_root}/src/api/uvicorn_config.json"
    ) in lines
    assert "home:/home/app" in lines
    assert "managed_restart:1" in lines
    app_log = (tmp_path / "data" / "logs" / "app.log").read_text(encoding="utf-8")
    assert "stdout-from-server" in app_log and "stderr-from-server" in app_log
    assert "stdout-from-server" in result.stdout and "stderr-from-server" in result.stdout


def test_docker_entrypoint_waits_for_server_graceful_exit_on_sigterm(tmp_path):
    ready_file = tmp_path / "server.ready"
    done_file = tmp_path / "server.done"
    server_body = (
        f"trap 'sleep 0.2; echo final-shutdown-line >&2; touch \"{done_file}\"; exit 0' TERM\n"
        f"touch \"{ready_file}\"\n"
        "while true; do sleep 0.05; done\n"
    )
    script_path, _log_path, env = _prepare_entrypoint_env(
        tmp_path, server_body=server_body, fake_sleep=False
    )
    proc = subprocess.Popen(["bash", str(script_path), "start"], env=env)
    deadline = time.monotonic() + 5.0
    while not ready_file.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    proc.terminate()
    returncode = proc.wait(timeout=5.0)

    assert returncode == 0
    assert done_file.exists()
    app_log = (tmp_path / "data" / "logs" / "app.log").read_text(encoding="utf-8")
    assert "final-shutdown-line" in app_log


@pytest.mark.parametrize(
    ("first_exit", "expected_sleeps", "expected_log"),
    [
        (0, [], "boot-2"),
        (1, ["sleep:1"], "Server exited with status 1, restarting in 1s..."),
    ],
)
def test_docker_entrypoint_restart_policy(tmp_path, first_exit, expected_sleeps, expected_log):
    counter = tmp_path / "server.calls"
    server_body = (
        "count=0\n"
        f'[ -f "{counter}" ] && count=$(cat "{counter}")\n'
        "count=$((count + 1))\n"
        f'echo "$count" > "{counter}"\n'
        'printf "server:%s\\n" "$count" >> "$LOG_PATH"\n'
        'echo "boot-$count"\n'
        f'if [ "$count" -eq 1 ]; then exit {first_exit}; fi\n'
        'kill -TERM "$PPID" 2>/dev/null || true\n'
    )

    result, lines = _run_entrypoint(tmp_path, server_body=server_body)

    assert result.returncode == 0, result.stderr
    assert [line for line in lines if line.startswith("server:")] == ["server:1", "server:2"]
    assert [line for line in lines if line.startswith("sleep:")] == expected_sleeps
    app_log = (tmp_path / "data" / "logs" / "app.log").read_text(encoding="utf-8")
    assert "boot-1" in app_log and expected_log in app_log


@pytest.mark.parametrize(
    ("fail_kwargs", "expected_stdout"),
    [
        ({"fail_wait_db": True}, "Waiting for database to become ready..."),
        ({"fail_migrate": True}, "Running database migrations..."),
    ],
)
def test_docker_entrypoint_stops_on_bootstrap_failure(tmp_path, fail_kwargs, expected_stdout):
    result, lines = _run_entrypoint(tmp_path, **fail_kwargs)

    assert result.returncode != 0
    assert expected_stdout in result.stdout
    assert "Starting server..." not in result.stdout
    assert not [line for line in lines if line.startswith("setpriv:")]


def test_docker_entrypoint_starts_without_config_and_passthrough_works(tmp_path):
    result, lines = _run_entrypoint(tmp_path / "no-cfg", create_config=False)
    assert result.returncode == 0, result.stderr
    assert "Starting server..." in result.stdout
    assert len([line for line in lines if line.startswith("su:")]) == 6
    assert any(line.startswith("setpriv:") for line in lines)

    passthrough, pt_lines = _run_entrypoint(tmp_path / "pt", args=["echo", "hello"])
    assert passthrough.returncode == 0
    assert passthrough.stdout.strip() == "hello"
    assert pt_lines == []


def test_docker_entrypoint_chowns_managed_dirs_only(tmp_path):
    # 用户可能在 /data 下放无关目录（备份、其它项目共享数据等），入口脚本必须一根汗毛不动。
    data_root = tmp_path / "data"
    (data_root / "user-stuff").mkdir(parents=True, exist_ok=True)
    (data_root / "backup").mkdir(parents=True, exist_ok=True)

    result, _ = _run_entrypoint(tmp_path, chown_log=True)
    assert result.returncode == 0, result.stderr

    chown_log = (tmp_path / "chown.log").read_text(encoding="utf-8").splitlines()
    chown_targets = {line.split()[-1] for line in chown_log if line.startswith("chown:")}
    expected = {
        str(data_root / sub)
        for sub in (
            "config",
            "cache",
            "cache/assets",
            "cache/gfriends",
            "media-clips",
            "plugins",
            "logs",
        )
    }
    assert chown_targets == expected, chown_targets
    assert str(data_root) not in chown_targets
    assert str(data_root / "user-stuff") not in chown_targets
    assert str(data_root / "backup") not in chown_targets


def test_docker_entrypoint_rejects_invalid_log_max_bytes(tmp_path):
    script_path, _log_path, env = _prepare_entrypoint_env(tmp_path)
    env["SAKURAMEDIA_LOG_MAX_BYTES"] = "50MB"
    result = subprocess.run(
        ["bash", str(script_path), "start"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 2
    assert "Invalid SAKURAMEDIA_LOG_MAX_BYTES" in result.stderr
