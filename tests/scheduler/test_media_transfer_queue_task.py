from types import SimpleNamespace

from src.scheduler.registry import (
    LANE_CONCURRENCY,
    LANE_DEFAULT,
    LANE_TRANSFER,
    QUEUE_TASK_REGISTRY,
    lane_task_keys,
    non_default_lane_task_keys,
)
from src.scheduler.worker import TaskWorker
from src.service.transfers import media_transfer_service


def test_media_transfer_uses_dedicated_single_worker_lane():
    assert LANE_CONCURRENCY[LANE_TRANSFER] == 1
    assert lane_task_keys(LANE_TRANSFER) == {media_transfer_service.MEDIA_TRANSFER_TASK_KEY}
    assert media_transfer_service.MEDIA_TRANSFER_TASK_KEY in non_default_lane_task_keys()
    assert QUEUE_TASK_REGISTRY[media_transfer_service.MEDIA_TRANSFER_TASK_KEY].business_recovery is not None
    assert QUEUE_TASK_REGISTRY["library_import"].business_recovery is not None


def test_lane_routing_includes_job_registry_entries(monkeypatch):
    from src.scheduler.contracts import JobDefinition
    from src.scheduler.registry import JOB_REGISTRY_BY_KEY

    plugin_import_job = JobDefinition(
        task_key="plugin_custom_import_lane",
        log_name="plugin-custom-import-lane",
        cli_name="plugin-custom-import-lane",
        cli_help="plugin custom lane",
        default_cron="0 4 * * *",
        handler=lambda _reporter, _params: {},
        lane="import",
    )
    monkeypatch.setitem(JOB_REGISTRY_BY_KEY, plugin_import_job.task_key, plugin_import_job)

    assert plugin_import_job.task_key in lane_task_keys("import")
    assert plugin_import_job.task_key in non_default_lane_task_keys()


def test_worker_reads_default_lane_concurrency_from_scheduler_config(monkeypatch):
    monkeypatch.setattr("src.scheduler.worker.settings.scheduler.worker_default_concurrency", 6)

    worker = TaskWorker()

    assert worker._lanes[LANE_DEFAULT] == 6
    assert worker._lanes[LANE_TRANSFER] == 1


def test_worker_runs_business_recovery_immediately_after_task_failure(monkeypatch):
    recovered: list[set[str]] = []

    def fail_task(**_kwargs):
        raise RuntimeError("transfer_failed")

    monkeypatch.setattr("src.scheduler.worker.task_execution.run_task", fail_task)
    worker = TaskWorker()
    monkeypatch.setattr(
        worker,
        "_run_business_recovery",
        lambda task_keys: recovered.append(task_keys),
    )

    worker._execute(
        SimpleNamespace(
            id=123,
            task_key=media_transfer_service.MEDIA_TRANSFER_TASK_KEY,
            params={"media_ids": [1], "target_library_id": 2},
        )
    )

    assert recovered == [{media_transfer_service.MEDIA_TRANSFER_TASK_KEY}]


def test_worker_start_reconciles_interrupted_transfer_state_before_claiming(monkeypatch, test_db):
    recovered: list[set[str]] = []
    started_threads: list[str] = []

    class FakeThread:
        def __init__(self, *, name, **_kwargs):
            self.name = name

        def start(self):
            started_threads.append(self.name)

    monkeypatch.setattr("src.scheduler.worker.threading.Thread", FakeThread)
    worker = TaskWorker(lanes={LANE_TRANSFER: 0})
    monkeypatch.setattr(
        worker,
        "_run_business_recovery",
        lambda task_keys: recovered.append(task_keys),
    )

    worker.start()

    assert media_transfer_service.MEDIA_TRANSFER_TASK_KEY in recovered[0]
    assert started_threads == ["task-worker-housekeeper"]
