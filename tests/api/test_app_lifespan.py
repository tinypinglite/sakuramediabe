from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config.config import settings


def _run_lifespan_with_embedded_scheduler(monkeypatch, *, enabled: bool):
    calls: list[object] = []

    class FakeScheduler:
        def __init__(self, **kwargs):
            calls.append("scheduler.init")

        def add_job(self, *args, **kwargs):
            return None

        def start(self):
            calls.append("scheduler.start")

        def shutdown(self, *, wait: bool = True):
            calls.append(("scheduler.shutdown", wait))

    class FakeWorker:
        def __init__(self):
            calls.append("worker.init")

        def start(self):
            calls.append("worker.start")

        def stop(self):
            calls.append("worker.stop")

    monkeypatch.setattr(settings.scheduler, "enabled", enabled)
    monkeypatch.setattr(
        "src.api.app.ensure_runtime_config", lambda: calls.append("runtime_config")
    )
    monkeypatch.setattr(
        "src.api.app.ensure_database_ready", lambda: calls.append("database_ready")
    )
    monkeypatch.setattr(
        "src.api.app.bootstrap_plugins", lambda: calls.append("bootstrap_plugins")
    )
    monkeypatch.setattr("src.scheduler.runtime.BackgroundScheduler", FakeScheduler)
    monkeypatch.setattr("src.scheduler.runtime.TaskWorker", FakeWorker)
    monkeypatch.setattr(
        "src.scheduler.runtime._bootstrap_gfriends_filetree_refresh",
        lambda scheduler: None,
    )
    monkeypatch.setattr(
        "src.scheduler.runtime._bootstrap_movie_similarity_index",
        lambda scheduler: None,
    )

    with TestClient(create_app()):
        pass
    return calls


def test_lifespan_starts_and_stops_embedded_scheduler(monkeypatch):
    calls = _run_lifespan_with_embedded_scheduler(monkeypatch, enabled=True)

    assert calls[:3] == ["runtime_config", "database_ready", "bootstrap_plugins"]
    assert calls.count("database_ready") == 1
    assert calls.count("bootstrap_plugins") == 1
    assert calls.index("worker.start") < calls.index("scheduler.start")
    assert "worker.stop" in calls
    assert ("scheduler.shutdown", False) in calls


def test_lifespan_skips_embedded_scheduler_when_disabled(monkeypatch):
    calls = _run_lifespan_with_embedded_scheduler(monkeypatch, enabled=False)

    assert calls == ["runtime_config", "database_ready", "bootstrap_plugins"]
