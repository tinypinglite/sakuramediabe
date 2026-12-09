from datetime import timedelta

from pydantic import BaseModel, ConfigDict

from src.common.runtime_time import utc_now_for_db
from src.model import BackgroundTaskRun
from src.scheduler.contracts import JobDefinition
from src.scheduler.registry import JOB_REGISTRY_BY_KEY
from src.service.system.activity import task_runs


def _release_task_run(task_run: BackgroundTaskRun) -> None:
    task_runs.fail_task_run(
        task_run.id,
        error_message="test cleanup",
        notify_result=False,
    )


def test_parameterized_job_trigger_preserves_missing_null_empty_and_nonempty_body(
    client, auth_headers, monkeypatch
):
    class Params(BaseModel):
        model_config = ConfigDict(extra="allow")

    job_def = JobDefinition(
        task_key="demo_http_params",
        log_name="demo-http-params",
        cli_name="demo-http-params",
        cli_help="HTTP params",
        default_cron="0 5 * * *",
        handler=lambda reporter, params: {},
        params_schema=Params,
    ).model_copy(update={"plugin_id": "demo_plugin"})
    monkeypatch.setitem(JOB_REGISTRY_BY_KEY, job_def.task_key, job_def)

    endpoint = f"/system/jobs/{job_def.task_key}/runs"
    results = []
    for kwargs in (
        {"headers": auth_headers},
        {"content": "null", "headers": {**auth_headers, "Content-Type": "application/json"}},
        {"json": {}, "headers": auth_headers},
        {"json": {"value": 7}, "headers": auth_headers},
    ):
        response = client.post(endpoint, **kwargs)
        assert response.status_code == 202
        run = BackgroundTaskRun.get_by_id(response.json()["task_run_id"])
        results.append(run.params)
        _release_task_run(run)

    assert results == [None, None, {}, {"value": 7}]


def test_handler_only_job_rejects_missing_and_null_body(
    client, auth_headers, monkeypatch
):
    class EmptyParams(BaseModel):
        pass

    job_def = JobDefinition(
        task_key="demo_http_handler_only",
        log_name="demo-http-handler-only",
        cli_name="demo-http-handler-only",
        cli_help="HTTP handler only",
        manual_only=True,
        params_schema=EmptyParams,
        handler=lambda reporter, params: {},
    ).model_copy(update={"plugin_id": "demo_plugin"})
    monkeypatch.setitem(JOB_REGISTRY_BY_KEY, job_def.task_key, job_def)
    endpoint = f"/system/jobs/{job_def.task_key}/runs"

    missing = client.post(endpoint, headers=auth_headers)
    explicit_null = client.post(
        endpoint,
        content="null",
        headers={**auth_headers, "Content-Type": "application/json"},
    )

    assert missing.status_code == 422
    assert explicit_null.status_code == 422
    assert missing.json()["error"]["code"] == "invalid_job_params"
    assert explicit_null.json()["error"]["code"] == "invalid_job_params"
    assert BackgroundTaskRun.select().count() == 0


def test_actor_subscription_sync_accepts_mode_param(client, auth_headers):
    endpoint = "/system/jobs/actor_subscription_sync/runs"

    response = client.post(endpoint, json={"mode": "full"}, headers=auth_headers)

    assert response.status_code == 202, response.text
    task_run = BackgroundTaskRun.get_by_id(response.json()["task_run_id"])
    assert task_run.params == {"mode": "full"}
    _release_task_run(task_run)

    invalid = client.post(endpoint, json={"mode": "unknown"}, headers=auth_headers)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_job_params"


def test_movie_similarity_recompute_accepts_optional_force_param(
    client, auth_headers, monkeypatch
):
    from src.config.config import settings

    monkeypatch.setattr(settings.qdrant, "url", "http://127.0.0.1:6333")
    endpoint = "/system/jobs/movie_similarity_recompute/runs"

    empty = client.post(endpoint, headers=auth_headers)
    assert empty.status_code == 202, empty.text
    first_run = BackgroundTaskRun.get_by_id(empty.json()["task_run_id"])
    assert first_run.params is None
    _release_task_run(first_run)

    forced = client.post(endpoint, json={"force": True}, headers=auth_headers)
    assert forced.status_code == 202, forced.text
    second_run = BackgroundTaskRun.get_by_id(forced.json()["task_run_id"])
    assert second_run.params == {"force": True}
    _release_task_run(second_run)

    invalid = client.post(endpoint, json={"unknown": True}, headers=auth_headers)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_job_params"


def test_builtin_job_trigger_and_pending_conflict(client, auth_headers):
    job_def = JOB_REGISTRY_BY_KEY["movie_stats_sync"]
    assert job_def.params_schema is None
    endpoint = "/system/jobs/movie_stats_sync/runs"

    accepted = client.post(endpoint, headers=auth_headers)
    assert accepted.status_code == 202, accepted.text
    task_run_id = accepted.json()["task_run_id"]

    conflict = client.post(endpoint, headers=auth_headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "task_conflict"
    assert conflict.json()["error"]["details"]["blocking_task_run_id"] == task_run_id


def test_job_metadata_uses_latest_run_warning_and_request_language(client, auth_headers):
    now = utc_now_for_db()
    job_key = "movie_stats_sync"
    BackgroundTaskRun.create(
        task_key=job_key,
        task_name=job_key,
        trigger_type="scheduled",
        state="completed",
        created_at=now - timedelta(hours=5),
        started_at=now - timedelta(hours=5),
        finished_at=now - timedelta(hours=5),
        result_summary={"updated_count": 3},
    )
    latest = BackgroundTaskRun.create(
        task_key=job_key,
        task_name=job_key,
        trigger_type="scheduled",
        state="failed",
        created_at=now - timedelta(hours=2),
        started_at=now - timedelta(hours=2),
        finished_at=now - timedelta(hours=2),
        result_summary={"failed_count": 1},
    )

    chinese = client.get(
        "/system/jobs", headers={**auth_headers, "Accept-Language": "zh-CN"}
    )
    english = client.get(
        "/system/jobs", headers={**auth_headers, "Accept-Language": "en"}
    )

    assert chinese.status_code == 200
    assert english.status_code == 200
    chinese_jobs = {job["task_key"]: job for job in chinese.json()}
    english_jobs = {job["task_key"]: job for job in english.json()}
    assert set(chinese_jobs) == set(JOB_REGISTRY_BY_KEY)
    assert chinese_jobs[job_key]["last_task_run"]["id"] == latest.id
    assert chinese_jobs[job_key]["last_task_run"]["has_warning"] is True
    assert chinese_jobs[job_key]["cli_help"] == "影片互动数与热度同步"
    assert english_jobs[job_key]["cli_help"] == "Movie stats and heat sync"
