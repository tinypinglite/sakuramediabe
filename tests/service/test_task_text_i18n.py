from contextlib import contextmanager

import pytest

from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.model import BackgroundTaskRun, SystemNotification
from src.scheduler.contracts import JobDefinition
from src.service.helpers import emit_progress
from src.service.system.activity import notifications
from src.service.system.activity.task_execution import TaskRunReporter
from src.service.system.activity.task_text import (
    resolve_job_cli_help,
    resolve_job_task_name,
    resolve_task_name,
)


@contextmanager
def _language(locale: str):
    token = set_language_state(LanguageState(header_language=locale))
    try:
        yield
    finally:
        reset_language_state(token)


def _plugin_job() -> JobDefinition:
    return JobDefinition(
        task_key="plugin_sync",
        log_name="plugin_sync",
        cli_name="plugin_sync",
        cli_help="插件同步",
        cli_help_i18n={"en": "Plugin sync", "zh-CN": "插件同步"},
        default_cron="0 0 * * *",
        handler=lambda reporter, params: None,
        plugin_id="demo",
    )


def test_resolve_task_name_handles_host_dynamic_and_unknown_keys():
    with _language("en"):
        assert resolve_task_name("movie_stats_sync") == "Movie stats and heat sync"
        assert (
            resolve_task_name("movie_stats_sync", "影片互动数与热度同步")
            == "Movie stats and heat sync"
        )
        assert resolve_task_name("movie_stats_sync", "动态导入 #42") == "动态导入 #42"
        assert resolve_task_name("unknown_task") == "unknown_task"


@pytest.mark.parametrize(("locale", "expected"), [("en", "Plugin sync"), ("zh-CN", "插件同步")])
def test_plugin_job_text_uses_cli_help_i18n(locale, expected):
    with _language(locale):
        assert resolve_job_task_name(_plugin_job()) == expected
        assert resolve_job_cli_help(_plugin_job()) == expected


@pytest.mark.parametrize(
    ("locale", "failed", "state", "error_message", "result_summary", "title", "content"),
    [
        (
            "en",
            True,
            "failed",
            "内部错误",
            {},
            "Movie stats and heat sync failed",
            "Background task failed",
        ),
        (
            "zh-CN",
            True,
            "failed",
            "内部错误",
            {},
            "影片互动数与热度同步执行失败",
            "内部错误",
        ),
        (
            "en",
            False,
            "completed",
            None,
            {"failed": 1},
            "Movie stats and heat sync completed",
            "Background task completed",
        ),
    ],
)
def test_task_result_notification_follows_language(
    test_db, locale, failed, state, error_message, result_summary, title, content
):
    task_run = BackgroundTaskRun.create(
        task_key="movie_stats_sync",
        task_name="影片互动数与热度同步",
        trigger_type="scheduled",
        state=state,
        error_message=error_message,
        result_text="failed=1" if not failed else None,
        result_summary=result_summary,
    )

    with _language(locale):
        notifications.notify_task_result(task_run, failed=failed)

    notification = SystemNotification.get(
        SystemNotification.dedupe_key == f"task_run_result:{task_run.id}"
    )
    assert notification.title == title
    assert notification.content == content


def test_emit_progress_renders_catalog_key_and_preserves_plugin_free_text(test_db):
    task_run = BackgroundTaskRun.create(
        task_key="library_import",
        task_name="媒体库导入",
        trigger_type="scheduled",
        state="running",
        result_summary={},
    )
    reporter = TaskRunReporter(task_run_id=task_run.id, min_interval_seconds=0)

    with _language("en"):
        emit_progress(
            reporter.progress_callback,
            text_key="tasks.library_import.progress.file_processed",
            text_params={"index": 3, "total": 7},
        )
        assert BackgroundTaskRun.get_by_id(task_run.id).progress_text == "Processed 3/7"

        reporter.emit(text="plugin supplied text")
        assert (
            BackgroundTaskRun.get_by_id(task_run.id).progress_text
            == "plugin supplied text"
        )
