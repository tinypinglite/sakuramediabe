from datetime import timedelta

import toml
from apscheduler.schedulers.background import BackgroundScheduler
from pydantic import BaseModel, ConfigDict

from src.common.runtime_time import utc_now_for_db
from src.config.config import Settings, settings
from src.model import BackgroundTaskRun
from src.scheduler import runtime as scheduler_runtime
from src.scheduler.contracts import JobDefinition
from src.scheduler.registry import JOB_REGISTRY_BY_KEY
from src.service.system import job_service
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


def test_update_job_schedule_hot_reloads_and_preserves_unrestarted_config(
    client, auth_headers, tmp_path, monkeypatch
):
    config_path = tmp_path / "config.toml"
    monkeypatch.setitem(Settings.model_config, "toml_file", config_path)
    monkeypatch.setattr(settings, "scheduler", settings.scheduler.model_copy(deep=True))
    monkeypatch.setattr(settings, "plugins", settings.plugins.model_copy(deep=True))

    # 先通过 /config 写一个未重启字段，确保单任务调度修改不会提前激活它或把它覆盖掉。
    old_concurrency = settings.scheduler.worker_default_concurrency
    patch_cfg = client.patch(
        "/config",
        headers=auth_headers,
        json={"scheduler": {"worker_default_concurrency": old_concurrency + 2}},
    )
    assert patch_cfg.status_code == 200

    scheduler = BackgroundScheduler()
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_runtime, "_ACTIVE_SCHEDULER", scheduler)
    try:
        updated = client.patch(
            "/system/jobs/movie_stats_sync/schedule",
            headers=auth_headers,
            json={"cron_expr": "15 6 * * *", "schedule_enabled": True},
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["cron_expr"] == "15 6 * * *"
        assert body["is_schedulable"] is True
        assert body["schedule_enabled"] is True
        assert body["next_run_at"] is not None
        assert scheduler.get_job("movie_stats_sync") is not None
        assert settings.scheduler.worker_default_concurrency == old_concurrency

        disabled = client.patch(
            "/system/jobs/movie_stats_sync/schedule",
            headers=auth_headers,
            json={"schedule_enabled": False},
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["schedule_enabled"] is False
        assert disabled.json()["next_run_at"] is None
        assert scheduler.get_job("movie_stats_sync") is None

        # 关闭自动调度后，定时与流水线触发应跳过，但手动触发仍可用。
        job_def = JOB_REGISTRY_BY_KEY["movie_stats_sync"]
        assert job_service.enqueue_scheduled_job(job_def) is None
        assert job_service.trigger_pipeline_job(job_def) is None
        manual = client.post("/system/jobs/movie_stats_sync/runs", headers=auth_headers)
        assert manual.status_code == 202
        _release_task_run(BackgroundTaskRun.get_by_id(manual.json()["task_run_id"]))

        # 插件任务也支持更新 cron，写入 plugins.job_crons。
        plugin_job = JobDefinition(
            task_key="demo_plugin_scheduled",
            log_name="demo-plugin-scheduled",
            cli_name="demo-plugin-scheduled",
            cli_help="Demo plugin job",
            default_cron="0 4 * * *",
            handler=lambda reporter, params: {},
        ).model_copy(update={"plugin_id": "demo_plugin"})
        monkeypatch.setitem(JOB_REGISTRY_BY_KEY, plugin_job.task_key, plugin_job)
        plugin_updated = client.patch(
            f"/system/jobs/{plugin_job.task_key}/schedule",
            headers=auth_headers,
            json={"cron_expr": "30 7 * * *"},
        )
        assert plugin_updated.status_code == 200, plugin_updated.text
        assert plugin_updated.json()["cron_expr"] == "30 7 * * *"

        persisted = toml.load(config_path)
        assert persisted["scheduler"]["worker_default_concurrency"] == old_concurrency + 2
        assert persisted["scheduler"]["movie_stats_sync_cron"] == "15 6 * * *"
        assert "movie_stats_sync" in persisted["scheduler"]["disabled_jobs"]
        assert (
            persisted["plugins"]["job_crons"]["demo_plugin"]["demo_plugin_scheduled"]
            == "30 7 * * *"
        )
    finally:
        scheduler.shutdown(wait=False)


def test_update_job_schedule_validation(client, auth_headers, tmp_path, monkeypatch):
    from src.config import config as config_module

    config_path = tmp_path / "config.toml"
    monkeypatch.setitem(Settings.model_config, "toml_file", config_path)
    monkeypatch.setattr(settings, "scheduler", settings.scheduler.model_copy(deep=True))
    monkeypatch.setattr(settings.image_search, "enabled", False)

    assert (
        client.patch(
            "/system/jobs/nonexistent_job/schedule",
            headers=auth_headers,
            json={"schedule_enabled": False},
        ).status_code
        == 404
    )
    manual_only = client.patch(
        "/system/jobs/media_tag_retag/schedule",
        headers=auth_headers,
        json={"schedule_enabled": False},
    )
    assert manual_only.status_code == 422
    assert manual_only.json()["error"]["code"] == "job_not_schedulable"

    invalid_cron = client.patch(
        "/system/jobs/movie_stats_sync/schedule",
        headers=auth_headers,
        json={"cron_expr": "not a cron"},
    )
    assert invalid_cron.status_code == 422
    assert invalid_cron.json()["error"]["code"] == "invalid_cron_expr"

    empty = client.patch(
        "/system/jobs/movie_stats_sync/schedule",
        headers=auth_headers,
        json={},
    )
    assert empty.status_code == 422

    # 被前置服务禁用的任务应拒绝修改调度。
    feature_disabled = client.patch(
        "/system/jobs/image_search_index/schedule",
        headers=auth_headers,
        json={"schedule_enabled": False},
    )
    assert feature_disabled.status_code == 409
    assert feature_disabled.json()["error"]["code"] == "feature_disabled"

    # 落盘失败时不应提前修改内存中的 settings。
    original_cron = settings.scheduler.movie_stats_sync_cron

    def _boom(_new_settings):
        raise OSError("disk full")

    monkeypatch.setattr(config_module, "persist_settings", _boom)
    try:
        config_module.update_job_schedule(
            task_key="movie_stats_sync",
            cron_setting="movie_stats_sync_cron",
            cron_expr="0 9 * * *",
            schedule_enabled=False,
        )
    except OSError:
        pass
    assert settings.scheduler.movie_stats_sync_cron == original_cron
    assert "movie_stats_sync" not in settings.scheduler.disabled_jobs
