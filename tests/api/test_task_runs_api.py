"""任务运行列表接口的 HTTP 契约测试。"""

from datetime import datetime, timedelta
from threading import Event, Thread

from src.common.runtime_time import utc_now_for_db
from src.model import BackgroundTaskRun, SystemNotification
from src.scheduler.contracts import JobDefinition
from src.scheduler.registry import JOB_REGISTRY_BY_KEY
from src.service.system.activity import task_execution, task_runs

_UNSET = object()


def _create_run(
    *,
    task_key: str,
    state: str,
    trigger_type: str = "manual",
    created_at: datetime | None = None,
    finished_at: datetime | None = _UNSET,
    result_summary: dict | None = None,
) -> BackgroundTaskRun:
    created = created_at or utc_now_for_db()
    return BackgroundTaskRun.create(
        task_key=task_key,
        task_name=task_key,
        trigger_type=trigger_type,
        state=state,
        created_at=created,
        started_at=created,
        finished_at=created if finished_at is _UNSET else finished_at,
        result_summary=result_summary or {},
    )


def test_list_active_and_get_task_run_detail(client, auth_headers):
    now = utc_now_for_db()
    active = BackgroundTaskRun.create(
        task_key="long_running_task",
        task_name="长时间任务",
        trigger_type="manual",
        state="running",
        progress_current=7,
        progress_total=100,
        started_at=now - timedelta(minutes=5),
    )
    warned = _create_run(
        task_key="library_import",
        state="completed",
        created_at=now - timedelta(minutes=2),
        result_summary={"succeeded_count": 3, "failed_count": 1},
    )
    _create_run(
        task_key="clean_run",
        state="completed",
        created_at=now - timedelta(minutes=1),
        result_summary={"succeeded_count": 2},
    )

    active_resp = client.get("/system/task-runs/active", headers=auth_headers)
    assert active_resp.status_code == 200
    assert [item["id"] for item in active_resp.json()] == [active.id]
    assert active_resp.json()[0]["progress_current"] == 7

    detail = client.get(f"/system/task-runs/{warned.id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["id"] == warned.id
    assert detail.json()["state"] == "completed"
    assert detail.json()["has_warning"] is True
    assert detail.json()["result_summary"] == {"succeeded_count": 3, "failed_count": 1}

    missing = client.get("/system/task-runs/999999", headers=auth_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "task_run_not_found"


def test_task_runs_scope_and_activity_bootstrap_contract(client, auth_headers):
    now = utc_now_for_db()
    _create_run(
        task_key="scheduled_clean",
        state="completed",
        trigger_type="scheduled",
        created_at=now - timedelta(hours=2),
    )
    manual = _create_run(
        task_key="manual_completed",
        state="completed",
        created_at=now - timedelta(hours=1),
    )

    all_runs = client.get("/system/task-runs", params={"scope": "all"}, headers=auth_headers)
    assert all_runs.status_code == 200 and all_runs.json()["total"] == 2

    ops_runs = client.get(
        "/system/task-runs", params={"scope": "operations"}, headers=auth_headers
    )
    assert ops_runs.status_code == 200
    assert [item["id"] for item in ops_runs.json()["items"]] == [manual.id]

    invalid_scope = client.get(
        "/system/task-runs", params={"scope": "ops"}, headers=auth_headers
    )
    assert invalid_scope.status_code == 422
    assert invalid_scope.json()["error"]["code"] == "invalid_activity_filter"

    bootstrap = client.get(
        "/system/activity/bootstrap",
        params={"task_scope": "operations"},
        headers=auth_headers,
    )
    assert bootstrap.status_code == 200
    assert [item["id"] for item in bootstrap.json()["task_runs"]["items"]] == [manual.id]
    assert (
        client.get(
            "/system/activity/bootstrap",
            params={"task_scope": "ops"},
            headers=auth_headers,
        ).status_code
        == 422
    )


def test_attention_endpoint_contract_and_limit_validation(client, auth_headers):
    now = utc_now_for_db()
    failed = _create_run(
        task_key="attention_failed",
        state="failed",
        trigger_type="scheduled",
        created_at=now - timedelta(hours=3),
        finished_at=now - timedelta(hours=2),
    )
    warned = _create_run(
        task_key="attention_warned",
        state="completed",
        created_at=now - timedelta(hours=2),
        finished_at=now - timedelta(hours=1),
        result_summary={"failed_items": 2, "succeeded_count": 1},
    )
    _create_run(
        task_key="attention_routine",
        state="completed",
        trigger_type="scheduled",
        created_at=now - timedelta(minutes=30),
    )

    response = client.get("/system/task-runs/attention", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert [item["task_key"] for item in body] == ["attention_warned", "attention_failed"]
    assert set(body[0]) == {
        "task_key",
        "task_name",
        "latest_run",
        "failed_count_7d",
        "last_issue_at",
    }
    assert body[0]["latest_run"]["id"] == warned.id
    assert body[0]["latest_run"]["has_warning"] is True
    assert body[1]["latest_run"]["id"] == failed.id

    limited = client.get(
        "/system/task-runs/attention", params={"limit": 1}, headers=auth_headers
    )
    assert limited.status_code == 200 and len(limited.json()) == 1
    assert (
        client.get("/system/task-runs/attention", params={"limit": 0}, headers=auth_headers).status_code
        == 422
    )
    assert (
        client.get("/system/task-runs/attention", params={"limit": 101}, headers=auth_headers).status_code
        == 422
    )


def test_cancel_pending_running_and_attention_preservation(
    client, auth_headers, monkeypatch
):
    now = utc_now_for_db()
    # 1. pending 排队任务可直接取消并释放 mutex_key。
    pending = BackgroundTaskRun.create(
        task_key="movie_stats_sync",
        task_name="movie_stats_sync",
        trigger_type="manual",
        mutex_key="aps:movie_stats_sync",
        state="pending",
        created_at=now,
    )
    resp = client.post(f"/system/task-runs/{pending.id}/cancel", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "cancelled"
    assert resp.json()["cancellable"] is False
    reloaded_pending = BackgroundTaskRun.get_by_id(pending.id)
    assert reloaded_pending.mutex_key is None
    assert reloaded_pending.finished_at is not None

    # 2. running 不可取消任务返回 409。
    non_cancel_run = _create_run(
        task_key="movie_stats_sync",
        state="running",
        finished_at=None,
    )
    rejected = client.post(
        f"/system/task-runs/{non_cancel_run.id}/cancel", headers=auth_headers
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "task_run_not_cancellable"

    # 3. 终态任务不可取消，不存在返回 404。
    assert (
        client.post(f"/system/task-runs/{pending.id}/cancel", headers=auth_headers).status_code
        == 409
    )
    assert (
        client.post("/system/task-runs/999999/cancel", headers=auth_headers).status_code
        == 404
    )

    # 4. running 可取消任务走协作式取消并收口为 cancelled，不发通知。
    job_def = JobDefinition(
        task_key="demo_cancellable_job",
        log_name="demo-cancellable-job",
        cli_name="demo-cancellable-job",
        cli_help="Demo cancellable job",
        manual_only=True,
        cancellable=True,
        handler=lambda reporter, params: {},
    )
    monkeypatch.setitem(JOB_REGISTRY_BY_KEY, job_def.task_key, job_def)
    started = Event()
    running = BackgroundTaskRun.create(
        task_key=job_def.task_key,
        task_name="demo",
        trigger_type="manual",
        mutex_key=f"aps:{job_def.task_key}",
        state="pending",
        created_at=now,
    )

    def worker_func(reporter):
        started.set()
        for _ in range(100):
            reporter.raise_if_cancelled()
            Event().wait(0.02)
        return {"ok": True}

    thread = Thread(
        target=task_execution.run_task,
        kwargs={"func": worker_func, "task_run_id": running.id, "notify_result": True},
    )
    thread.start()
    assert started.wait(timeout=2)

    cancel_resp = client.post(
        f"/system/task-runs/{running.id}/cancel", headers=auth_headers
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["state"] == "running"
    assert cancel_resp.json()["cancellable"] is True
    assert cancel_resp.json()["cancel_requested"] is True
    thread.join(timeout=5)
    assert not thread.is_alive()

    cancelled_row = BackgroundTaskRun.get_by_id(running.id)
    assert cancelled_row.state == "cancelled"
    assert cancelled_row.mutex_key is None
    assert running.id not in task_runs._CANCEL_EVENTS
    assert (
        SystemNotification.select()
        .where(SystemNotification.related_task_run == cancelled_row.id)
        .count()
        == 0
    )

    # 已通过 complete_task_run_transition 收口的任务必须同步清理取消事件。
    completed_run = _create_run(
        task_key="demo_cancellable_job",
        state="running",
        finished_at=None,
    )
    task_runs.request_cancel_event(completed_run.id)
    task_runs.complete_task_run_transition(completed_run.id, notify_result=False)
    assert completed_run.id not in task_runs._CANCEL_EVENTS
    assert (
        client.post(f"/system/task-runs/{completed_run.id}/cancel", headers=auth_headers).status_code
        == 409
    )

    # 5. 前次 failed 后重试被 cancelled，不掩盖待关注与 unhealthy 状态。
    _create_run(
        task_key="retry_cancel_check",
        state="failed",
        created_at=now - timedelta(minutes=10),
        finished_at=now - timedelta(minutes=9),
    )
    _create_run(
        task_key="retry_cancel_check",
        state="cancelled",
        created_at=now - timedelta(minutes=5),
        finished_at=now - timedelta(minutes=4),
    )
    assert task_runs.is_latest_terminal_run_unhealthy("retry_cancel_check") is True
    attention = client.get("/system/task-runs/attention", headers=auth_headers)
    assert "retry_cancel_check" in {item["task_key"] for item in attention.json()}
