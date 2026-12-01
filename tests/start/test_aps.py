from zoneinfo import ZoneInfo

import click
import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from click.testing import CliRunner
from pydantic import BaseModel

from src.model import BackgroundTaskRun
from src.scheduler.contracts import JobDefinition
from src.scheduler.registry import (
    JOB_REGISTRY,
    JOB_REGISTRY_BY_KEY,
    QUEUE_TASK_REGISTRY,
    lane_task_keys,
    non_default_lane_task_keys,
)
from src.scheduler.runtime import (
    _bootstrap_gfriends_filetree_refresh,
    _bootstrap_movie_similarity_index,
    _schedule_bootstrap_job,
    build_scheduler,
)
from src.scheduler.worker import TaskWorker
from src.service.system import (
    TaskRunConflictError,
    task_queue_service,
    telemetry_service,
)
from src.service.system.activity import task_runs
from src.service.system.job_service import (
    enqueue_scheduled_job,
    submit_manual_job,
)
from src.start import commands as commands_module
from src.start.commands import main


@pytest.fixture(autouse=True)
def _patch_command_database_prepare(monkeypatch):
    # aps 子命令测试只验证命令编排，不触发真实建表流程。
    monkeypatch.setattr("src.start.commands._ensure_database_ready", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_task_log_dir(monkeypatch, tmp_path):
    # 本地开发机没有容器里的 /data/logs，统一把任务日志写到 pytest 临时目录。
    monkeypatch.setattr(
        "src.common.logging.settings.scheduler.log_dir",
        str(tmp_path / "logs"),
    )


def _patch_bootstrap_similarity_handler(monkeypatch) -> list[str]:
    calls: list[str] = []
    task_key = "movie_similarity_recompute"
    job_def = JOB_REGISTRY_BY_KEY[task_key]
    monkeypatch.setitem(
        JOB_REGISTRY_BY_KEY,
        task_key,
        job_def.model_copy(
            update={"handler": lambda _reporter, _params: calls.append("handler") or {}}
        ),
    )
    monkeypatch.setattr("src.scheduler.runtime.ensure_database_ready", lambda: None)
    return calls


# ---------------------------------------------------------------------------
# CLI 命令测试
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cli_name", ["sync-movie-stats", "backfill-media-video-info"])
def test_aps_cli_commands_run_job(monkeypatch, cli_name):
    called = {"job": 0}

    def fake_run_job(job_def, *, trigger_type="scheduled", params=None):
        called["job"] += 1
        assert trigger_type == "manual"
        return type("TaskRun", (), {"id": 7, "state": "pending"})()

    monkeypatch.setattr("src.service.system.job_service.run_job", fake_run_job)

    result = CliRunner().invoke(main, ["aps", cli_name])

    assert result.exit_code == 0, result.output
    assert called["job"] == 1
    assert "task_run_id=7 state=pending" in result.output


def test_dynamic_aps_cli_validates_parameterized_handler(monkeypatch):
    class EmptyParams(BaseModel):
        pass

    job_def = JobDefinition(
        task_key="demo_cli_mixed",
        log_name="demo-cli-mixed",
        cli_name="demo-cli-mixed",
        cli_help="CLI mixed",
        default_cron="0 5 * * *",
        params_schema=EmptyParams,
        handler=lambda reporter, params: {},
    ).model_copy(update={"plugin_id": "demo_plugin"})
    group = click.Group()
    captured = []
    monkeypatch.setattr(
        commands_module,
        "_run_cli_job",
        lambda received_job, params=None: captured.append((received_job, params)),
    )
    commands_module._register_aps_command(job_def, group)
    runner = CliRunner()

    omitted = runner.invoke(group, [job_def.cli_name])
    explicit_null = runner.invoke(group, [job_def.cli_name, "--params-json", "null"])
    explicit_empty = runner.invoke(group, [job_def.cli_name, "--params-json", "{}"])

    assert omitted.exit_code == 0, omitted.output
    assert explicit_null.exit_code == 0, explicit_null.output
    assert explicit_empty.exit_code == 0, explicit_empty.output
    assert captured == [(job_def, None), (job_def, None), (job_def, {})]
    assert job_def.cli_name in group.commands


def test_dynamic_aps_cli_manual_handler_requires_params(monkeypatch):
    class EmptyParams(BaseModel):
        pass

    job_def = JobDefinition(
        task_key="demo_cli_handler_only",
        log_name="demo-cli-handler-only",
        cli_name="demo-cli-handler-only",
        cli_help="CLI handler only",
        manual_only=True,
        params_schema=EmptyParams,
        handler=lambda reporter, params: {},
    ).model_copy(update={"plugin_id": "demo_plugin"})
    group = click.Group()
    captured = []
    monkeypatch.setattr(
        commands_module,
        "_run_cli_job",
        lambda received_job, params=None: captured.append((received_job, params)),
    )
    commands_module._register_aps_command(job_def, group)

    result = CliRunner().invoke(group, [job_def.cli_name])
    explicit_null = CliRunner().invoke(group, [job_def.cli_name, "--params-json", "null"])

    assert result.exit_code != 0
    assert "Missing option '--params-json'" in result.output
    assert explicit_null.exit_code != 0
    assert "参数不能为 JSON null" in explicit_null.output
    assert captured == []
    assert job_def.cli_name in group.commands


def test_aps_subcommand_prepares_database_before_running_job(monkeypatch):
    events = []

    def fake_run_job(job_def, *, trigger_type="scheduled", params=None):
        events.append(("job", trigger_type))
        return type("TaskRun", (), {"id": 7, "state": "pending"})()

    monkeypatch.setattr(
        "src.start.commands._ensure_database_ready",
        lambda: events.append("db.ready"),
    )
    monkeypatch.setattr("src.service.system.job_service.run_job", fake_run_job)

    result = CliRunner().invoke(main, ["aps", "sync-movie-stats"])

    assert result.exit_code == 0
    assert events == ["db.ready", ("job", "manual")]


def test_aps_manual_subcommand_exits_with_click_error_when_task_conflicts(monkeypatch):
    blocking_task_run = type(
        "TaskRun",
        (),
        {
            "id": 9,
            "task_key": "movie_stats_sync",
            "task_name": "影片互动数与热度同步",
            "trigger_type": "scheduled",
            "started_at": None,
        },
    )()
    monkeypatch.setattr(
        "src.service.system.job_service.run_job",
        lambda *args, **kwargs: (_ for _ in ()).throw(TaskRunConflictError(blocking_task_run)),
    )

    result = CliRunner().invoke(main, ["aps", "sync-movie-stats"])

    assert result.exit_code != 0
    assert "任务“影片互动数与热度同步”已在运行中" in result.output


# ---------------------------------------------------------------------------
# build_scheduler 测试
# ---------------------------------------------------------------------------


def test_build_scheduler_registers_scheduled_jobs_timezone_and_overrides(monkeypatch):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    monkeypatch.setattr("src.scheduler.runtime.get_runtime_timezone", lambda: ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr("src.scheduler.runtime.get_runtime_timezone_name", lambda: "Asia/Shanghai")
    monkeypatch.setattr("src.scheduler.runtime.settings.scheduler.movie_stats_sync_cron", "15 5 * * *")
    monkeypatch.setattr("src.scheduler.runtime.settings.scheduler.download_task_sync_cron", "*/15 * * * *")

    scheduler = build_scheduler()
    jobs = scheduler.get_jobs()
    telemetry_job = scheduler.get_job("telemetry_heartbeat")

    # 定时任务一律指向入队函数；手动任务只暴露给任务中心，不注册到 APS。
    expected_scheduled = {
        job_def.task_key for job_def in JOB_REGISTRY if not job_def.manual_only
    }
    assert {job.id for job in jobs} == expected_scheduled | {"telemetry_heartbeat"}
    assert all(job.func is enqueue_scheduled_job for job in jobs if job is not telemetry_job)
    assert telemetry_job.func is telemetry_service.report
    assert telemetry_job.trigger.interval.total_seconds() == 3600
    assert telemetry_job.misfire_grace_time is None
    assert scheduler.timezone.key == "Asia/Shanghai"
    assert (
        str(scheduler.get_job("movie_stats_sync").trigger)
        == "cron[month='*', day='*', day_of_week='*', hour='5', minute='15']"
    )
    assert (
        str(scheduler.get_job("download_task_sync").trigger)
        == "cron[month='*', day='*', day_of_week='*', hour='*', minute='*/15']"
    )


def test_build_scheduler_respects_scheduler_cls_and_telemetry_disable(monkeypatch):
    monkeypatch.setenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, "false")

    scheduler = build_scheduler(scheduler_cls=BackgroundScheduler)

    assert isinstance(scheduler, BackgroundScheduler)
    assert scheduler.get_job("telemetry_heartbeat") is None


# ---------------------------------------------------------------------------
# Bootstrap 启动自愈与守护测试
# ---------------------------------------------------------------------------


def test_bootstrap_movie_similarity_index_schedules_missing_alias(monkeypatch):
    scheduler = build_scheduler()
    probed = []
    monkeypatch.setattr(
        "src.service.discovery.qdrant_movie_similarity_store."
        "get_qdrant_movie_similarity_store",
        lambda: type(
            "Store", (), {"is_ready": lambda self: probed.append(1) or False}
        )(),
    )

    _bootstrap_movie_similarity_index(scheduler)

    # 注册阶段不应同步探测 Qdrant，避免在 FastAPI lifespan 启动阶段阻塞 8000 端口绑定。
    assert probed == []
    job = scheduler.get_job("bootstrap_movie_similarity_index")
    assert job is not None
    assert job.trigger.run_date is not None


def test_build_scheduler_skips_invalid_cron_without_crashing_api_startup(monkeypatch):
    monkeypatch.setattr(
        "src.scheduler.runtime.settings.scheduler.movie_stats_sync_cron",
        "invalid cron expr",
    )

    scheduler = build_scheduler(scheduler_cls=BackgroundScheduler)

    assert scheduler.get_job("movie_stats_sync") is None
    assert scheduler.get_job("download_task_sync") is not None


def test_similarity_bootstrap_enqueues_startup_run_and_worker_executes_handler(
    test_db, monkeypatch
):
    calls = _patch_bootstrap_similarity_handler(monkeypatch)
    scheduler = build_scheduler()
    _schedule_bootstrap_job(
        scheduler,
        "movie_similarity_recompute",
        job_id="test_bootstrap_movie_similarity",
    )

    bootstrap_job = scheduler.get_job("test_bootstrap_movie_similarity")
    bootstrap_job.func()
    bootstrap_job.func()

    queued_runs = list(
        BackgroundTaskRun.select().where(
            BackgroundTaskRun.task_key == "movie_similarity_recompute"
        )
    )
    assert calls == []
    assert len(queued_runs) == 1
    queued = queued_runs[0]
    assert queued.state == "pending"
    assert queued.trigger_type == "startup"
    assert queued.params is None
    assert queued.scheduled_at is not None
    assert queued.mutex_key == "aps:movie_similarity_recompute"

    TaskWorker()._execute(task_queue_service.claim_next())

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert calls == ["handler"]
    assert stored.state == "completed"
    assert stored.mutex_key is None


def test_gfriends_bootstrap_explicit_params_preserve_force_false_and_cron_null_handler(
    test_db, monkeypatch, tmp_path
):
    calls = []

    def fake_refresh_gfriends_filetree(*, force):
        calls.append(force)
        return {"entries": 1}

    monkeypatch.setattr("src.scheduler.runtime.ensure_database_ready", lambda: None)
    monkeypatch.setattr(
        "src.scheduler.runtime.settings.metadata.gfriends_filetree_cache_path",
        str(tmp_path / "missing-gfriends-filetree.json"),
    )
    monkeypatch.setattr(
        "src.metadata.gfriends.refresh_gfriends_filetree",
        fake_refresh_gfriends_filetree,
    )
    scheduler = build_scheduler()
    _bootstrap_gfriends_filetree_refresh(scheduler)

    scheduler.get_job("bootstrap_gfriends_filetree_refresh").func()

    startup = BackgroundTaskRun.get(
        BackgroundTaskRun.task_key == "gfriends_filetree_refresh"
    )
    assert calls == []
    assert startup.trigger_type == "startup"
    assert startup.state == "pending"
    assert startup.params == {"force": False}
    assert startup.scheduled_at is not None

    TaskWorker()._execute(task_queue_service.claim_next())
    assert calls == [False]
    assert BackgroundTaskRun.get_by_id(startup.id).mutex_key is None

    scheduled = enqueue_scheduled_job(JOB_REGISTRY_BY_KEY["gfriends_filetree_refresh"])
    assert scheduled is not None and scheduled.params is None
    TaskWorker()._execute(task_queue_service.claim_next())

    assert calls == [False, True]
    assert BackgroundTaskRun.get_by_id(scheduled.id).state == "completed"
    assert BackgroundTaskRun.get_by_id(scheduled.id).mutex_key is None


# ---------------------------------------------------------------------------
# 队列入队、Worker 执行与并发道分发测试
# ---------------------------------------------------------------------------


def test_submit_manual_job_enqueues_pending_run_without_inline_execution(test_db):
    job_def = JOB_REGISTRY_BY_KEY["movie_stats_sync"]

    task_run = submit_manual_job(job_def)

    stored = BackgroundTaskRun.get_by_id(task_run.id)
    assert stored.state == "pending"
    assert stored.trigger_type == "manual"
    # scheduled_at 非空 = 队列托管行，等待 worker 领取，Web 进程不再起线程执行。
    assert stored.scheduled_at is not None
    assert stored.mutex_key == f"aps:{job_def.task_key}"

    with pytest.raises(TaskRunConflictError):
        submit_manual_job(job_def)


def test_submit_manual_job_uses_cli_help_when_task_name_not_registered(test_db):
    job_def = JobDefinition(
        task_key="demo_plugin_sync",
        log_name="demo-plugin-sync",
        cli_name="demo-plugin-sync",
        cli_help="同步插件数据",
        default_cron="0 1 * * *",
        handler=lambda _reporter, _params: None,
    )

    task_run = submit_manual_job(job_def)

    assert BackgroundTaskRun.get_by_id(task_run.id).task_name == "同步插件数据"


def test_task_worker_executes_claimed_runs_across_param_modes(test_db, monkeypatch):
    class OptionalParams(BaseModel):
        movie_number: str | None = None

    calls = []
    job_def = JobDefinition(
        task_key="demo_unified_worker",
        log_name="demo-unified-worker",
        cli_name="demo-unified-worker",
        cli_help="unified worker",
        default_cron="0 5 * * *",
        params_schema=OptionalParams,
        handler=lambda _reporter, params: calls.append(params.copy()) or {"ok": 1},
    ).model_copy(update={"plugin_id": "demo_plugin"})
    monkeypatch.setitem(JOB_REGISTRY_BY_KEY, job_def.task_key, job_def)

    for trigger_type, params in (
        ("scheduled", None),
        ("manual", {}),
        ("manual", {"movie_number": "ABC-123"}),
    ):
        run = task_queue_service.enqueue(
            task_key=job_def.task_key, trigger_type=trigger_type, params=params
        )
        TaskWorker()._execute(task_queue_service.claim_next())
        stored = BackgroundTaskRun.get_by_id(run.id)
        assert stored.state == "completed"
        assert stored.mutex_key is None

    assert calls == [{}, {}, {"movie_number": "ABC-123"}]


def test_task_worker_fails_run_with_unregistered_task_key(test_db):
    queued = task_queue_service.enqueue(task_key="ghost_task", trigger_type="scheduled")
    TaskWorker()._execute(task_queue_service.claim_next())

    stored = BackgroundTaskRun.get_by_id(queued.id)
    assert stored.state == "failed"
    assert stored.mutex_key is None


def test_default_lane_never_claims_import_lane_tasks(test_db):
    queued = task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        params={
            "media_kind": "jav",
            "library_id": 1,
            "source_ref": {"source": "test"},
        },
    )

    # default 道排除专属道任务；import 道能领到。
    assert (
        task_queue_service.claim_next(exclude_task_keys=non_default_lane_task_keys()) is None
    )
    claimed = task_queue_service.claim_next(include_task_keys=lane_task_keys("import"))
    assert claimed is not None and claimed.id == queued.id


def test_task_worker_dispatches_queue_task_handler_with_params(test_db, monkeypatch):
    calls = []
    monkeypatch.setitem(
        QUEUE_TASK_REGISTRY,
        "library_import",
        JobDefinition(
            task_key="library_import",
            log_name="library-import",
            cli_name="library-import",
            cli_help="library import",
            manual_only=True,
            handler=lambda reporter, params: calls.append(params) or {"ok": 1},
            lane="import",
        ),
    )
    queued = task_runs.create_task_run(
        task_key="library_import",
        trigger_type="manual",
        params={
            "media_kind": "jav",
            "library_id": 1,
            "source_ref": {"source": "test"},
        },
    )
    TaskWorker()._execute(task_queue_service.claim_next())

    assert calls == [
        {
            "media_kind": "jav",
            "library_id": 1,
            "source_ref": {"source": "test"},
        }
    ]
    assert BackgroundTaskRun.get_by_id(queued.id).state == "completed"
