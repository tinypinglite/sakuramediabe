"""任务队列内核（Wave 1）语义护栏：入队 coalesce / 领取范围 / 租约回收。

这些语义是新执行内核的地基，坏了会以"任务不跑/重复跑"的形式静默出现，
所以按护栏测试维护。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event

import pytest

from src.common.runtime_time import utc_now_for_db
from src.model import BackgroundTaskRun
from src.service.system import task_queue_service
from src.service.system.task_queue_service import (
    TaskQueueConflictError,
)


def _create_expired_running_run(*, task_key: str) -> BackgroundTaskRun:
    queued = task_queue_service.enqueue(task_key=task_key, trigger_type="scheduled")
    claimed = task_queue_service.claim_next(lease_seconds=60)
    assert claimed is not None and claimed.id == queued.id
    BackgroundTaskRun.update(
        lease_expires_at=utc_now_for_db() - timedelta(seconds=1)
    ).where(BackgroundTaskRun.id == queued.id).execute()
    return queued


def test_enqueue_creates_pending_queue_row(test_db):
    task_run = task_queue_service.enqueue(
        task_key="movie_heat_update",
        trigger_type="scheduled",
        params={"force": True},
    )

    assert task_run is not None
    assert task_run.state == "pending"
    assert task_run.mutex_key == "aps:movie_heat_update"
    assert task_run.scheduled_at is not None
    stored = BackgroundTaskRun.get_by_id(task_run.id)
    assert stored.params == {"force": True}


def test_enqueue_scheduled_coalesces_when_same_task_is_queued(test_db):
    first = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")
    second = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")

    assert first is not None
    assert second is None
    assert BackgroundTaskRun.select().count() == 1


def test_enqueue_manual_conflict_raises_with_blocking_run_id(test_db):
    blocking = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")

    with pytest.raises(TaskQueueConflictError) as exc_info:
        task_queue_service.enqueue(
            task_key="movie_heat_update", trigger_type="manual", conflict="raise"
        )

    assert exc_info.value.blocking_task_run_id == blocking.id


def test_enqueue_allowed_again_after_terminal_state_releases_mutex(test_db):
    from src.service.system.activity import task_runs

    first = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")
    task_runs.fail_task_run(first.id, error_message="boom", notify_result=False)

    second = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")

    assert second is not None
    assert second.id != first.id


def test_claim_next_claims_earliest_due_row_and_sets_lease(test_db):
    first = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")
    # 用不同 task_key 绕过 scheduled coalesce，验证按 id 顺序领取两行。
    second = task_queue_service.enqueue(task_key="actor_subscription_sync", trigger_type="scheduled")

    claimed = task_queue_service.claim_next(lease_seconds=120)

    assert claimed is not None
    assert claimed.id == first.id
    assert claimed.state == "running"
    assert claimed.started_at is not None
    assert claimed.lease_expires_at is not None
    # 第二次领取拿到下一行，队列排空后返回 None。
    assert task_queue_service.claim_next().id == second.id
    assert task_queue_service.claim_next() is None


def test_scope_key_queues_same_scope_and_allows_cross_scope_parallelism(test_db):
    from src.service.system.activity import task_runs

    first = task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        scope_key="library_import:1",
        params={"library_id": 1},
    )
    second = task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        scope_key="library_import:1",
        params={"library_id": 1},
    )
    other = task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        scope_key="library_import:2",
        params={"library_id": 2},
    )

    claimed_first = task_queue_service.claim_next()
    assert claimed_first is not None and claimed_first.id == first.id

    # 同 scope 的第二行保持排队；不同 scope 仍可被另一个 worker 领取。
    claimed_other = task_queue_service.claim_next()
    assert claimed_other is not None and claimed_other.id == other.id
    assert task_queue_service.claim_next() is None
    assert BackgroundTaskRun.get_by_id(second.id).state == "pending"

    task_runs.complete_task_run(first.id, notify_result=False)
    claimed_second = task_queue_service.claim_next()
    assert claimed_second is not None and claimed_second.id == second.id


def test_running_scope_key_is_unique_in_database(test_db):
    from peewee import IntegrityError

    from src.service.system.activity import task_runs

    task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        state="running",
        scope_key="library_import:1",
    )
    with pytest.raises(IntegrityError):
        task_runs.create_task_run(
            task_key="library_import",
            trigger_type="manual",
            state="running",
            scope_key="library_import:1",
        )


def test_claim_next_skips_future_schedule(test_db):
    queued = task_queue_service.enqueue(
        task_key="movie_heat_update", trigger_type="scheduled"
    )
    BackgroundTaskRun.update(
        scheduled_at=utc_now_for_db() + timedelta(hours=1)
    ).where(BackgroundTaskRun.id == queued.id).execute()

    assert task_queue_service.claim_next() is None


def test_recover_expired_leases_fails_run_and_releases_mutex(test_db):
    stale = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")
    task_queue_service.claim_next(lease_seconds=60)
    # 直接把租约拨到过去，模拟持有者进程死亡后停止续租。
    BackgroundTaskRun.update(
        lease_expires_at=utc_now_for_db() - timedelta(seconds=1)
    ).where(BackgroundTaskRun.id == stale.id).execute()
    # running 行仍持有 mutex，必须换 task_key 才能再入队一行为"健康对照"。
    healthy = task_queue_service.enqueue(task_key="actor_subscription_sync", trigger_type="scheduled")
    task_queue_service.claim_next(lease_seconds=3600)

    recovered = task_queue_service.recover_expired_leases()

    assert [run.id for run in recovered] == [stale.id]
    stale_row = BackgroundTaskRun.get_by_id(stale.id)
    assert stale_row.state == "failed"
    assert stale_row.mutex_key is None
    assert stale_row.lease_expires_at is None
    # 租约未过期的 running 行不受影响。
    healthy_row = BackgroundTaskRun.get_by_id(healthy.id)
    assert healthy_row.state == "running"
    # mutex 释放后同 task_key 可再次入队。
    assert task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled") is not None


def test_renew_leases_extends_running_rows_only(test_db):
    run = task_queue_service.enqueue(task_key="movie_heat_update", trigger_type="scheduled")
    task_queue_service.claim_next(lease_seconds=60)
    before = BackgroundTaskRun.get_by_id(run.id).lease_expires_at

    renewed_count = task_queue_service.renew_leases([run.id], lease_seconds=3600)

    after = BackgroundTaskRun.get_by_id(run.id).lease_expires_at
    assert renewed_count == 1
    assert after > before
    # pending 行不续租。
    # running 行仍持有 mutex，用另一个 task_key 造 pending 对照行。
    queued = task_queue_service.enqueue(task_key="actor_subscription_sync", trigger_type="scheduled")
    assert task_queue_service.renew_leases([queued.id]) == 0


@pytest.mark.parametrize("terminal_state", ["completed", "failed"])
def test_normal_terminal_transition_clears_queue_lease(test_db, terminal_state):
    from src.service.system.activity import task_runs

    queued = task_queue_service.enqueue(
        task_key=f"terminal-clears-lease-{terminal_state}",
        trigger_type="scheduled",
    )
    task_queue_service.claim_next(lease_seconds=3600)

    if terminal_state == "completed":
        task_runs.complete_task_run(queued.id, notify_result=False)
    else:
        task_runs.fail_task_run(
            queued.id,
            error_message="terminal",
            notify_result=False,
        )

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert stored.state == terminal_state
    assert stored.mutex_key is None
    assert stored.lease_expires_at is None


def test_expired_lease_recovery_skips_row_when_heartbeat_holds_lock(test_db):
    from src.model import SystemNotification

    queued = _create_expired_running_run(task_key="lease-heartbeat-first")
    heartbeat_has_lock = Event()
    release_heartbeat = Event()

    def heartbeat() -> int:
        with test_db.connection_context(), test_db.atomic():
            (
                BackgroundTaskRun.select()
                .where(BackgroundTaskRun.id == queued.id)
                .for_update()
                .get()
            )
            updated = (
                BackgroundTaskRun.update(
                    lease_expires_at=utc_now_for_db() + timedelta(hours=1)
                )
                .where(
                    BackgroundTaskRun.id == queued.id,
                    BackgroundTaskRun.state == "running",
                )
                .execute()
            )
            heartbeat_has_lock.set()
            assert release_heartbeat.wait(5)
            return updated

    with ThreadPoolExecutor(max_workers=1) as pool:
        heartbeat_future = pool.submit(heartbeat)
        assert heartbeat_has_lock.wait(5)
        recovered = task_queue_service.recover_expired_leases()
        release_heartbeat.set()
        assert heartbeat_future.result() == 1

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert recovered == []
    assert stored.state == "running"
    assert stored.lease_expires_at > utc_now_for_db()
    assert SystemNotification.select().where(
        SystemNotification.related_task_run == queued.id
    ).count() == 0


def test_expired_lease_recovery_wins_before_heartbeat_update(
    test_db, monkeypatch
):
    from src.model import SystemNotification
    from src.service.system.activity import task_runs

    queued = _create_expired_running_run(task_key="lease-recovery-first")
    recovery_has_lock = Event()
    release_recovery = Event()
    heartbeat_started = Event()
    original_fail_locked = task_runs.fail_locked_task_run

    def delayed_fail_locked(task_run, **kwargs):
        recovery_has_lock.set()
        assert release_recovery.wait(5)
        return original_fail_locked(task_run, **kwargs)

    monkeypatch.setattr(
        task_runs,
        "fail_locked_task_run",
        delayed_fail_locked,
    )

    def recover():
        with test_db.connection_context():
            return task_queue_service.recover_expired_leases()

    def heartbeat() -> int:
        with test_db.connection_context():
            heartbeat_started.set()
            return task_queue_service.renew_leases([queued.id], lease_seconds=3600)

    with ThreadPoolExecutor(max_workers=2) as pool:
        recovery_future = pool.submit(recover)
        assert recovery_has_lock.wait(5)
        heartbeat_future = pool.submit(heartbeat)
        assert heartbeat_started.wait(5)
        release_recovery.set()
        recovered = recovery_future.result()
        heartbeat_updated = heartbeat_future.result()

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert [run.id for run in recovered] == [queued.id]
    assert heartbeat_updated == 0
    assert stored.state == "failed"
    assert stored.mutex_key is None
    assert stored.lease_expires_at is None
    assert SystemNotification.select().where(
        SystemNotification.related_task_run == queued.id
    ).count() == 1


def test_concurrent_expired_lease_recovery_has_single_winner_and_notification(test_db):
    from src.model import SystemNotification

    queued = _create_expired_running_run(task_key="lease-recovery-race")
    barrier = Barrier(2)

    def recover() -> list[int]:
        with test_db.connection_context():
            barrier.wait()
            return [
                run.id for run in task_queue_service.recover_expired_leases()
            ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(recover)
        second = pool.submit(recover)
        results = [first.result(), second.result()]

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert sorted(results, key=len) == [[], [queued.id]]
    assert stored.state == "failed"
    assert stored.lease_expires_at is None
    assert SystemNotification.select().where(
        SystemNotification.related_task_run == queued.id
    ).count() == 1


def test_claim_next_with_empty_include_task_keys_claims_nothing(test_db):
    task_queue_service.enqueue(
        task_key="any_task",
        task_name="Any Task",
        trigger_type="manual",
    )

    assert task_queue_service.claim_next(include_task_keys=set()) is None


def test_enqueue_prechecks_mutex_without_attempting_conflicting_insert(test_db, monkeypatch):
    from src.service.system.activity import task_runs

    first = task_queue_service.enqueue(task_key="download_task_sync", trigger_type="scheduled")
    assert first is not None

    create_called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal create_called
        create_called = True
        raise AssertionError("should not attempt INSERT when mutex already exists")

    monkeypatch.setattr(task_runs, "create_task_run", fail_if_called)

    assert (
        task_queue_service.enqueue(task_key="download_task_sync", trigger_type="scheduled")
        is None
    )
    with pytest.raises(TaskQueueConflictError) as exc_info:
        task_queue_service.enqueue(
            task_key="download_task_sync", trigger_type="manual", conflict="raise"
        )
    assert exc_info.value.blocking_task_run_id == first.id
    assert create_called is False


def test_task_worker_wakes_immediately_on_enqueue_without_waiting_poll_interval(
    test_db, monkeypatch
):
    import time

    from src.scheduler.contracts import JobDefinition
    from src.scheduler.registry import JOB_REGISTRY_BY_KEY
    from src.scheduler.worker import TaskWorker

    executed = Event()
    monkeypatch.setitem(
        JOB_REGISTRY_BY_KEY,
        "wakeup_demo_job",
        JobDefinition(
            task_key="wakeup_demo_job",
            log_name="wakeup-demo-job",
            cli_name="wakeup-demo-job",
            cli_help="wakeup demo",
            default_cron="0 0 * * *",
            handler=lambda _reporter, _params: executed.set() or {"ok": 1},
        ),
    )
    # 故意设置超长兜底轮询周期，验证入队通过 LaneWakeup 毫秒级唤醒而非等待轮询超时。
    worker = TaskWorker(lanes={"default": 1}, poll_interval=30.0)
    worker.start()
    try:
        time.sleep(0.1)
        started_at = time.monotonic()
        queued = task_queue_service.enqueue(
            task_key="wakeup_demo_job", trigger_type="manual"
        )
        assert queued is not None
        assert executed.wait(timeout=3.0), "worker did not wake up immediately on enqueue"
        assert time.monotonic() - started_at < 3.0
    finally:
        worker.stop()
