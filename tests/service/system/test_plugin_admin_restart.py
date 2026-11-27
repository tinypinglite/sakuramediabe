import signal

import pytest

from src.api.exception.errors import ApiError
from src.common.runtime_identity import BOOT_ID
from src.config.config import settings
from src.service.system import plugin_admin_service


def _patch_apply_dependencies(monkeypatch):
    monkeypatch.setattr(
        plugin_admin_service,
        "load_persisted_settings",
        lambda: settings,
    )
    monkeypatch.setattr(
        plugin_admin_service,
        "sync_plugin_dependencies",
        lambda *args, **kwargs: [],
    )
    monkeypatch.setattr(plugin_admin_service, "_RESTART_SCHEDULED", False)


def test_apply_changes_rejects_unmanaged_runtime(monkeypatch):
    _patch_apply_dependencies(monkeypatch)
    monkeypatch.delenv("SAKURAMEDIA_MANAGED_RESTART", raising=False)

    with pytest.raises(ApiError) as exc_info:
        plugin_admin_service.apply_changes()

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "restart_unavailable"


def test_apply_changes_schedules_single_self_sigterm_when_managed(monkeypatch):
    timers = []

    class FakeTimer:
        def __init__(self, interval, function):
            self.interval = interval
            self.function = function
            self.daemon = False
            self.started = False
            timers.append(self)

        def start(self):
            self.started = True

    _patch_apply_dependencies(monkeypatch)
    monkeypatch.setenv("SAKURAMEDIA_MANAGED_RESTART", "1")
    monkeypatch.setattr(plugin_admin_service.threading, "Timer", FakeTimer)

    first = plugin_admin_service.apply_changes()
    second = plugin_admin_service.apply_changes()

    expected = {
        "status": "restarting",
        "processes": ["app"],
        "boot_id": BOOT_ID,
    }
    assert first == expected
    assert second == expected
    # 连点两次不会安排第二个 SIGTERM，避免触发 uvicorn 强制退出。
    assert len(timers) == 1
    timer = timers[0]
    assert timer.interval == plugin_admin_service.RESTART_SIGNAL_DELAY_SECONDS
    assert timer.function is plugin_admin_service._send_self_sigterm
    assert timer.daemon is True
    assert timer.started is True


def test_send_self_sigterm_sends_sigterm_to_current_process(monkeypatch):
    killed = []
    monkeypatch.setattr(plugin_admin_service.os, "getpid", lambda: 4321)
    monkeypatch.setattr(
        plugin_admin_service.os,
        "kill",
        lambda pid, sig: killed.append((pid, sig)),
    )

    plugin_admin_service._send_self_sigterm()

    assert killed == [(4321, signal.SIGTERM)]
