"""排行榜同步与多语言展示测试。"""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.model import BackgroundTaskRun, Movie, RankingItem
from src.plugins.context import PluginContext
from src.service.discovery import ranking_service
from src.service.discovery.ranking_service import (
    RANKING_SOURCE_OWNERS,
    RANKING_SOURCES,
    RankingBoardDefinition,
    RankingSourceDefinition,
    register_plugin_ranking_sources,
)
from src.service.helpers import find_movie_by_number
from src.service.system.activity import task_execution, task_runs


@pytest.fixture
def ranking_registry():
    """排名来源注册表是进程级全局；测试结束后恢复原状。"""
    sources = dict(RANKING_SOURCES)
    owners = dict(RANKING_SOURCE_OWNERS)
    try:
        yield
    finally:
        RANKING_SOURCES.clear()
        RANKING_SOURCES.update(sources)
        RANKING_SOURCE_OWNERS.clear()
        RANKING_SOURCE_OWNERS.update(owners)


def _register_probe_source(source_number: str) -> None:
    register_plugin_ranking_sources(
        [
            RankingSourceDefinition(
                key="probe_source",
                name="Probe",
                boards=(
                    RankingBoardDefinition(
                        key="probe_board",
                        name="Probe",
                        supported_periods=("daily",),
                        fetch_numbers=lambda _period: [source_number],
                    ),
                ),
            )
        ],
        {"probe_source": "probe_plugin"},
    )


@pytest.mark.parametrize(
    ("stored_number", "source_number"),
    [
        ("FC2-PPV-5003943", "FC2-5003943"),
        ("FC2-5003943", "FC2-PPV-5003943"),
    ],
)
def test_sync_board_period_matches_equivalent_fc2_number(
    test_db, monkeypatch, ranking_registry, stored_number, source_number
):
    movie = Movie.create(movie_number=stored_number, title="fc2")
    _register_probe_source(source_number)

    def fail_fetch(movie_number):
        raise AssertionError(f"unexpected metadata fetch: {movie_number}")

    monkeypatch.setattr(ranking_service.MetadataSourceService, "fetch", fail_fetch)

    result = ranking_service.sync_board_period(
        "probe_source",
        "probe_board",
        "daily",
    )

    assert result["fetched_numbers"] == 1
    assert result["local_hit_movies"] == 1
    assert result["imported_movies"] == 0
    assert result["skipped_movies"] == 0
    assert result["stored_items"] == 1
    item = RankingItem.get()
    assert item.movie_id == movie.id
    assert item.movie_number == stored_number
    assert item.rank == 1


def test_find_movie_by_number_matches_fc2_alias(test_db):
    movie = Movie.create(movie_number="FC2-PPV-5003943", title="fc2")

    assert find_movie_by_number("FC2-5003943").id == movie.id
    assert find_movie_by_number("FC2-PPV-5003943").id == movie.id


@contextmanager
def _language(locale: str):
    token = set_language_state(LanguageState(header_language=locale))
    try:
        yield
    finally:
        reset_language_state(token)


def test_list_sources_and_boards_resolve_i18n_names(ranking_registry):
    register_plugin_ranking_sources(
        [
            RankingSourceDefinition(
                key="i18n_source",
                name="中文来源",
                name_i18n={"en": "English Source"},
                boards=(
                    RankingBoardDefinition(
                        key="i18n_board",
                        name="中文榜单",
                        name_i18n={"en": "English Board"},
                        supported_periods=("daily",),
                        default_period="daily",
                    ),
                ),
            )
        ],
        {"i18n_source": "probe_plugin"},
    )

    with _language("zh-CN"):
        assert ranking_service.list_sources()[0].name == "中文来源"
        assert ranking_service.list_boards("i18n_source")[0].name == "中文榜单"
    with _language("en"):
        assert ranking_service.list_sources()[0].name == "English Source"
        assert ranking_service.list_boards("i18n_source")[0].name == "English Board"


def test_sync_all_rankings_reports_target_and_in_board_movie_progress(
    test_db, monkeypatch, ranking_registry
):
    Movie.create(movie_number="HIT-001", title="hit")
    register_plugin_ranking_sources(
        [
            RankingSourceDefinition(
                key="javdb",
                name="JavDB",
                boards=(
                    RankingBoardDefinition(
                        key="playback_all",
                        name="热播",
                        supported_periods=("daily",),
                        fetch_numbers=lambda _period: (_ for _ in ()).throw(
                            RuntimeError("JavDB 需要登录")
                        ),
                    ),
                    RankingBoardDefinition(
                        key="top250",
                        name="TOP250",
                        supported_periods=("2025",),
                        fetch_numbers=lambda _period: [
                            "HIT-001",
                            "IMP-002",
                            "SKIP-003",
                        ],
                    ),
                ),
            )
        ],
        {"javdb": "javdb_plugin"},
    )

    now = [100.0]

    @contextmanager
    def fake_fetch(movie_number: str):
        now[0] += 3.0
        if movie_number == "SKIP-003":
            raise RuntimeError("metadata missing")
        yield SimpleNamespace(detail=SimpleNamespace(movie_number=movie_number), source="mock")

    class FakeImportService:
        def import_movie(self, detail, _source):
            movie = Movie.create(movie_number=detail.movie_number, title="imported")
            return movie, True

        def close(self) -> None:
            return None

    monkeypatch.setattr(task_execution.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ranking_service.MetadataSourceService, "fetch", fake_fetch)
    monkeypatch.setattr(ranking_service, "CatalogImportService", FakeImportService)

    run = task_runs.create_task_run(
        task_key="sakuramedia_javdb_ranking_sync",
        task_name="同步 JavDB 排行榜",
        trigger_type="manual",
        state="running",
    )
    persisted: list[dict] = []
    real_update = task_runs.update_task_run_progress

    def spy_update(task_run_id, **kwargs):
        updated = real_update(task_run_id, **kwargs)
        persisted.append(
            {
                "current": updated.progress_current,
                "total": updated.progress_total,
                "text": updated.progress_text,
                "summary": dict(updated.result_summary or {}),
            }
        )
        return updated

    monkeypatch.setattr(task_runs, "update_task_run_progress", spy_update)

    reporter = task_execution.TaskRunReporter(
        task_run_id=run.id, min_interval_seconds=2.0
    )
    with _language("zh-CN"):
        # 复现插件入口先发无数值提示后紧接宿主同步的场景。
        reporter.emit(text="开始同步 JavDB 排行榜")
        now[0] += 0.01
        stats = ranking_service.sync_all_rankings(
            progress_callback=reporter.progress_callback,
            source_keys=("javdb",),
        )

    assert stats == {
        "total_targets": 2,
        "success_targets": 1,
        "failed_targets": 1,
        "fetched_numbers": 3,
        "imported_movies": 1,
        "local_hit_movies": 1,
        "skipped_movies": 1,
        "stored_items": 2,
    }
    # 首个目标拉榜前立即落库（不被入口提示的 2 秒节流吞掉）。
    assert persisted[1]["current"] == 0
    assert persisted[1]["total"] == 2
    assert persisted[1]["text"] == "JavDB · 热播 (daily) · 正在获取榜单（成功 0 · 失败 0）"

    # 目标 1 失败后进入目标 2 拉榜时立即反映失败计数和当前榜。
    fetching_top250 = next(
        item for item in persisted if "TOP250 (2025) · 正在获取榜单" in (item["text"] or "")
    )
    assert fetching_top250["current"] == 1
    assert fetching_top250["total"] == 2
    assert "失败 1" in fetching_top250["text"]
    assert fetching_top250["summary"]["failed_targets"] == 1

    # 单榜内逐部处理影片时持续上报影片级进度和累计摘要，且目标级 current/total 保持单调。
    movie_updates = [
        item for item in persisted if "TOP250 (2025) · 同步影片" in (item["text"] or "")
    ]
    assert any("同步影片 2/3（新导入 1 · 成功 0 · 失败 1）" in item["text"] for item in movie_updates)
    assert any("同步影片 3/3（新导入 1 · 成功 0 · 失败 1）" in item["text"] for item in movie_updates)
    assert all(item["current"] == 1 and item["total"] == 2 for item in movie_updates)
    assert movie_updates[-1]["summary"]["imported_movies"] == 1
    assert movie_updates[-1]["summary"]["local_hit_movies"] == 1
    assert movie_updates[-1]["summary"]["skipped_movies"] == 1

    final_run = BackgroundTaskRun.get_by_id(run.id)
    assert final_run.progress_current == 2
    assert final_run.progress_total == 2
    assert final_run.progress_text == "已同步 JavDB · TOP250 (2025)（写入 2 · 成功 1 · 失败 1）"
    assert final_run.result_summary["stored_items"] == 2


def test_sync_board_period_reports_movie_level_progress_via_plugin_context(
    test_db, monkeypatch, ranking_registry, tmp_path
):
    Movie.create(movie_number="HIT-001", title="hit")
    register_plugin_ranking_sources(
        [
            RankingSourceDefinition(
                key="probe_source",
                name="Probe",
                boards=(
                    RankingBoardDefinition(
                        key="probe_board",
                        name="Probe",
                        supported_periods=("daily",),
                        fetch_numbers=lambda _period: ["HIT-001", "MISS-002"],
                    ),
                ),
            )
        ],
        {"probe_source": "probe_plugin"},
    )

    now = [300.0]

    @contextmanager
    def fail_fetch(_movie_number: str):
        now[0] += 3.0
        raise RuntimeError("not found")
        yield

    monkeypatch.setattr(task_execution.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ranking_service.MetadataSourceService, "fetch", fail_fetch)

    run = task_runs.create_task_run(
        task_key="probe_sync_board",
        task_name="单榜同步",
        trigger_type="manual",
        state="running",
    )
    persisted: list[tuple[int | None, int | None, str | None]] = []
    real_update = task_runs.update_task_run_progress

    def spy_update(task_run_id, **kwargs):
        updated = real_update(task_run_id, **kwargs)
        persisted.append(
            (updated.progress_current, updated.progress_total, updated.progress_text)
        )
        return updated

    monkeypatch.setattr(task_runs, "update_task_run_progress", spy_update)

    reporter = task_execution.TaskRunReporter(
        task_run_id=run.id, min_interval_seconds=2.0
    )
    context = PluginContext("probe_plugin", {}, tmp_path)
    with _language("en"):
        reporter.emit(text="Start board")
        now[0] += 0.01
        result = context.sync_ranking_board(
            source_key="probe_source",
            board_key="probe_board",
            period="daily",
            progress_callback=reporter.progress_callback,
        )

    assert result["stored_items"] == 1
    assert result["local_hit_movies"] == 1
    assert result["skipped_movies"] == 1
    assert (0, 0, "Probe · Probe (daily) · Fetching board") in persisted
    assert any(
        current == 0 and total == 2 and "Syncing movies 0/2" in (text or "")
        for current, total, text in persisted
    )
    assert any(
        current == 2
        and total == 2
        and text == "Probe · Probe (daily) · Syncing movies 2/2 (hit 1 · imported 0 · skipped 1)"
        for current, total, text in persisted
    )
    assert persisted[-1] == (
        2,
        2,
        "Synced Probe · Probe (daily) (stored 1 · hit 1 · imported 0 · skipped 1)",
    )


def test_sync_all_rankings_empty_targets_emits_zero_progress(
    test_db, ranking_registry
):
    register_plugin_ranking_sources(
        [
            RankingSourceDefinition(
                key="empty_source",
                name="Empty",
                boards=(
                    RankingBoardDefinition(
                        key="empty_board",
                        name="Empty",
                        supported_periods=("daily",),
                        should_fetch=lambda _period, _has_items: False,
                        fetch_numbers=lambda _period: [],
                    ),
                ),
            )
        ],
        {"empty_source": "empty_plugin"},
    )
    events: list[dict] = []

    with _language("zh-CN"):
        stats = ranking_service.sync_all_rankings(
            progress_callback=events.append,
            source_keys=("empty_source",),
        )

    assert stats["total_targets"] == 0
    assert len(events) == 1
    assert events[0]["current"] == 0
    assert events[0]["total"] == 0
    assert events[0]["text"] == "开始同步排行榜"
