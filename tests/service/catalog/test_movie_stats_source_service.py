from datetime import timedelta

import pytest

from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import Movie
from src.plugins.extensions.stats import (
    PluginMovieStatsField,
    PluginMovieStatsSnapshot,
    PluginMovieStatsSource,
    validate_stats_snapshot,
)
from src.service.catalog import movie_stats_sync_service
from src.service.catalog.movie_stats_source_service import MovieStatsSourceService


class _Reporter:
    def __init__(self):
        self.progress = []

    def emit(self, **kwargs):
        self.progress.append(kwargs)


def _install_source(monkeypatch, *, plugin_id: str, result):
    source = PluginMovieStatsSource(
        fields=[
            PluginMovieStatsField(
                key="score",
                value_type="float",
                label_i18n={"zh-CN": "评分", "en": "Score"},
                max=5,
            ),
            PluginMovieStatsField(
                key="watched_count",
                value_type="int",
                label_i18n={"zh-CN": "观看数", "en": "Watched"},
            ),
        ],
        heat_version="test-v1",
        fetch_stats=lambda _movie_number: result,
    )
    monkeypatch.setattr(
        MovieStatsSourceService,
        "sources",
        ((plugin_id, "Stats Plugin", {"en": "Stats Plugin"}, source),),
    )
    monkeypatch.setattr(settings.plugins, "enabled", [plugin_id])
    monkeypatch.setattr(settings.plugins, "stats_source", plugin_id)


def test_stats_snapshot_rejects_unknown_and_invalid_fields():
    source = PluginMovieStatsSource(
        fields=[PluginMovieStatsField(key="score", value_type="float", max=5)],
        heat_version="v1",
        fetch_stats=lambda _number: None,
    )

    with pytest.raises(ValueError, match="未声明"):
        validate_stats_snapshot(
            source, PluginMovieStatsSnapshot(values={"unknown": 1}, heat=1)
        )
    with pytest.raises(ValueError, match="不能大于"):
        validate_stats_snapshot(
            source, PluginMovieStatsSnapshot(values={"score": 6}, heat=1)
        )


def test_stats_sync_selects_eligible_movies_and_writes_snapshot(test_db, monkeypatch):
    now = utc_now_for_db()
    old_release = now.date() - timedelta(days=365)

    fresh_unsynced = Movie.create(movie_number="STATS-001", title="fresh")
    stale_version = Movie.create(
        movie_number="STATS-002",
        title="stale-version",
        release_date=old_release,
        stats_source="stats_plugin",
        stats_updated_at=now,
        heat_version="old-v1",
    )
    old_unsynced = Movie.create(
        movie_number="STATS-003", title="old-unsynced", release_date=old_release
    )
    old_expired = Movie.create(
        movie_number="STATS-004",
        title="old-expired",
        release_date=old_release,
        stats_source="stats_plugin",
        stats_updated_at=now - timedelta(days=31),
        heat_version="test-v1",
    )
    up_to_date = Movie.create(
        movie_number="STATS-005",
        title="up-to-date",
        release_date=old_release,
        stats_source="stats_plugin",
        stats_updated_at=now,
        heat_version="test-v1",
        heat=999,
    )

    _install_source(
        monkeypatch,
        plugin_id="stats_plugin",
        result=PluginMovieStatsSnapshot(
            values={"score": 4.5, "watched_count": 12},
            heat=3456,
        ),
    )
    reporter = _Reporter()

    result = movie_stats_sync_service.run(reporter=reporter)

    assert result["status"] == "ok"
    assert result["candidate_movies"] == 4
    assert result["processed_movies"] == 4
    assert result["succeeded_movies"] == 4
    assert [payload["current"] for payload in reporter.progress] == [
        0,
        1,
        1,
        2,
        2,
        3,
        3,
        4,
    ]
    assert [payload["total"] for payload in reporter.progress] == [4] * 8

    for movie in (fresh_unsynced, stale_version, old_unsynced, old_expired):
        stored = Movie.get_by_id(movie.id)
        assert stored.interaction_stats == {"score": 4.5, "watched_count": 12}
        assert stored.heat == 3456
        assert stored.stats_source == "stats_plugin"
        assert stored.heat_version == "test-v1"
        assert stored.stats_updated_at is not None
    assert Movie.get_by_id(up_to_date.id).heat == 999


def test_stats_sync_skips_when_no_source_bound(test_db, monkeypatch):
    monkeypatch.setattr(settings.plugins, "stats_source", None)

    result = movie_stats_sync_service.run(reporter=_Reporter())

    assert result["status"] == "skipped"
    assert result["reason"] == "stats_source_unavailable"


def test_apply_snapshot_unchanged_only_updates_stats_updated_at(test_db, monkeypatch):
    old_time = utc_now_for_db() - timedelta(days=31)
    movie = Movie.create(
        movie_number="STATS-HOT-001",
        title="hot-update",
        interaction_stats={"score": 4.2},
        heat=123,
        stats_source="stats_plugin",
        stats_updated_at=old_time,
        heat_version="test-v1",
    )
    executed_sql: list[str] = []
    real_execute_sql = test_db.execute_sql

    def spy_execute_sql(sql, *args, **kwargs):
        executed_sql.append(str(sql))
        return real_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(test_db, "execute_sql", spy_execute_sql)

    changed = movie_stats_sync_service.apply_snapshot(
        movie.id,
        plugin_id="stats_plugin",
        snapshot=PluginMovieStatsSnapshot(values={"score": 4.2}, heat=123),
        heat_version="test-v1",
    )

    assert changed is False
    update_sqls = [sql for sql in executed_sql if sql.strip().upper().startswith("UPDATE")]
    assert len(update_sqls) == 1
    assert '"stats_updated_at"' in update_sqls[0]
    assert '"heat"' not in update_sqls[0]
    assert '"interaction_stats"' not in update_sqls[0]
    assert Movie.get_by_id(movie.id).stats_updated_at > old_time
