"""任务运行列表接口的 HTTP 契约测试。"""

from datetime import datetime, timedelta

from src.common.runtime_time import utc_now_for_db
from src.model import BackgroundTaskRun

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
