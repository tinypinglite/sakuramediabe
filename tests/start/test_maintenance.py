"""启动期表维护（autovacuum 调参 + 删列后 compaction）回归。"""

from __future__ import annotations

import pytest

from src.model import SchemaMigration
from src.start.maintenance import (
    compact_dropped_column_tables,
    ensure_autovacuum_settings,
    run_startup_maintenance,
)
from src.start.migrations.runner import (
    DROP_IMAGE_DERIVED_SIZES_MIGRATION_NAME,
    DROP_MOVIE_EXTRA_MIGRATION_NAME,
)

_MOVIE_COMPACTION_MARKER = f"{DROP_MOVIE_EXTRA_MIGRATION_NAME}:compacted"
_IMAGE_COMPACTION_MARKER = f"{DROP_IMAGE_DERIVED_SIZES_MIGRATION_NAME}:compacted"


def _reloptions(database, table_name: str) -> dict[str, str]:
    row = database.execute_sql(
        "SELECT reloptions FROM pg_class WHERE oid = %s::regclass", (table_name,)
    ).fetchone()
    if not row or not row[0]:
        return {}
    return dict(item.partition("=")[0::2] for item in row[0])


def _ledger_entries(database) -> set[str]:
    with database.bind_ctx([SchemaMigration], bind_refs=False, bind_backrefs=False):
        return {item.name for item in SchemaMigration.select(SchemaMigration.name)}


def _record_migration(database, name: str) -> None:
    with database.bind_ctx([SchemaMigration], bind_refs=False, bind_backrefs=False):
        SchemaMigration.create(name=name)


def _spy_vacuum(monkeypatch, database) -> list[str]:
    calls: list[str] = []
    original_execute_sql = database.execute_sql

    def spy_execute_sql(sql, *args, **kwargs):
        if "VACUUM" in sql:
            calls.append(sql)
        return original_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(database, "execute_sql", spy_execute_sql)
    return calls


def test_ensure_autovacuum_settings_applies_and_is_idempotent(test_db):
    for table in ("movie", "media_thumbnail"):
        test_db.execute_sql(
            f'ALTER TABLE "{table}" RESET ('
            "autovacuum_vacuum_scale_factor, "
            "autovacuum_analyze_scale_factor, "
            "autovacuum_vacuum_threshold)"
        )

    ensure_autovacuum_settings(test_db)

    movie_options = _reloptions(test_db, "movie")
    assert movie_options["autovacuum_vacuum_scale_factor"] == "0.02"
    assert movie_options["autovacuum_analyze_scale_factor"] == "0.01"
    assert movie_options["autovacuum_vacuum_threshold"] == "500"
    assert (
        _reloptions(test_db, "media_thumbnail")["autovacuum_vacuum_scale_factor"]
        == "0.02"
    )

    # 再跑一次结果不变（幂等，已一致时不产生写入）。
    ensure_autovacuum_settings(test_db)
    assert _reloptions(test_db, "movie") == movie_options


def test_compact_table_requires_drop_migration_record(test_db, monkeypatch):
    vacuum_calls = _spy_vacuum(monkeypatch, test_db)
    compact_dropped_column_tables(test_db)

    # 新装库或尚未执行删列迁移的库不重写。
    assert vacuum_calls == []
    assert _MOVIE_COMPACTION_MARKER not in _ledger_entries(test_db)
    assert _IMAGE_COMPACTION_MARKER not in _ledger_entries(test_db)


@pytest.mark.parametrize(
    ("migration_name", "marker"),
    [
        (DROP_MOVIE_EXTRA_MIGRATION_NAME, _MOVIE_COMPACTION_MARKER),
        (DROP_IMAGE_DERIVED_SIZES_MIGRATION_NAME, _IMAGE_COMPACTION_MARKER),
    ],
)
def test_compact_dropped_column_table_runs_once_and_records_marker(
    test_db, monkeypatch, migration_name, marker
):
    _record_migration(test_db, migration_name)
    vacuum_calls = _spy_vacuum(monkeypatch, test_db)

    compact_dropped_column_tables(test_db)
    compact_dropped_column_tables(test_db)

    assert len(vacuum_calls) == 1
    assert marker in _ledger_entries(test_db)


def test_run_startup_maintenance_retries_compaction_after_failure(test_db, monkeypatch):
    _record_migration(test_db, DROP_MOVIE_EXTRA_MIGRATION_NAME)
    original_execute_sql = test_db.execute_sql
    fail_state = {"fail": True}

    def flaky_execute_sql(sql, *args, **kwargs):
        if "VACUUM" in sql and fail_state["fail"]:
            raise RuntimeError("disk full")
        return original_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(test_db, "execute_sql", flaky_execute_sql)

    # 首次重写失败：只告警不阻断，也不落完成标记。
    run_startup_maintenance(test_db)
    assert _MOVIE_COMPACTION_MARKER not in _ledger_entries(test_db)
    assert _reloptions(test_db, "movie")["autovacuum_vacuum_scale_factor"] == "0.02"

    # 下次启动自动重试并成功。
    fail_state["fail"] = False
    run_startup_maintenance(test_db)
    assert _MOVIE_COMPACTION_MARKER in _ledger_entries(test_db)
