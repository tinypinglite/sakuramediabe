"""内置合集判定规则服务、迁移、入库判定与 API 测试。"""

from __future__ import annotations

from datetime import datetime
from importlib import import_module

import pytest
import toml
from PIL import Image as PILImage

from src.config.config import Settings, settings
from src.model import (
    BackgroundTaskRun,
    Movie,
    MovieCollectionRuleSettings,
    MovieTag,
    Tag,
    get_database,
)
from src.plugins.extensions.metadata import PluginMovieMetadata
from src.schema.catalog.movies import MovieCollectionRuleSettingsUpdateRequest
from src.service.catalog import movie_collection_rule_service as svc
from src.service.catalog.movie_metadata_service import CatalogImportService
from src.service.catalog.ownership_gateway import (
    COLLECTION_RULE_FIELD_OWNER,
    LEGACY_COLLECTION_PLUGIN_ID,
    LEGACY_COLLECTION_PLUGIN_OWNER,
    MANUAL_MOVIE_FIELD_OWNER,
)
from src.service.system.activity.task_execution import TaskCancelledError


def _movie(
    num: str,
    *,
    duration: int = 120,
    is_col: bool = False,
    owner: str | None = None,
    tags: tuple[str, ...] = (),
) -> Movie:
    movie = Movie.create(
        movie_number=num,
        title=num,
        release_date=datetime(2025, 5, 1),
        duration_minutes=duration,
        is_collection=is_col,
        field_owners={"is_collection": owner} if owner else {},
    )
    for name in tags:
        tag, _ = Tag.get_or_create(name=name)
        MovieTag.get_or_create(movie=movie, tag=tag)
    return movie


def test_prefix_suffix_boundaries_and_quick_add(test_db):
    assert svc.matches_number_prefix("OFJE-456", "OFJE") is True
    assert svc.matches_number_prefix("OFJE456", "OFJE-") is True
    assert svc.matches_number_prefix("OFJEX-456", "OFJE") is False
    assert svc.matches_number_prefix("IDOL-001", "ID") is False
    assert svc.matches_number_prefix("T28-123", "T28") is True
    assert svc.matches_number_prefix("T280-123", "T28") is False
    assert svc.matches_number_prefix("S1-001", "S1") is True
    assert svc.matches_number_prefix("S101-001", "S1") is False
    assert svc.matches_number_prefix("T28-123", "T2") is False

    # 纯数字无码番号保留下划线后缀语义，不与连字符互相混淆。
    svc.update_settings(
        MovieCollectionRuleSettingsUpdateRequest(
            duration_threshold_minutes=None,
            number_prefixes=[],
            number_suffixes=["_001", "-V"],
            tag_names=[],
        )
    )
    m_numeric_underscore = _movie("072625_001")
    m_numeric_hyphen = _movie("072625-001")
    m_std_suffix = _movie("STAR-600-V")
    assert svc.evaluate_and_apply_for_movie(m_numeric_underscore) is True
    assert svc.evaluate_and_apply_for_movie(m_numeric_hyphen) is False
    assert svc.evaluate_and_apply_for_movie(m_std_suffix) is True

    m1, m2 = _movie("MIZD-001"), _movie("mizd_002")
    m_legacy = _movie("MIZD-003", is_col=True, owner=LEGACY_COLLECTION_PLUGIN_OWNER)
    m_manual = _movie("MIZD-004", is_col=False, owner=MANUAL_MOVIE_FIELD_OWNER)
    m_plugin = _movie("MIZD-005", is_col=False, owner="plugin:other")
    m_other = _movie("MIZDX-001")

    preview = svc.preview_prefix("mizd-")
    assert (
        preview.prefix,
        preview.already_exists,
        preview.matched_total,
        preview.will_mark_count,
        preview.already_collection_count,
        preview.skipped_owned_count,
    ) == ("MIZD", False, 5, 2, 1, 2)

    added = svc.add_prefix("mizd-")
    assert (added.prefix, added.updated_count) == ("MIZD", 2)
    assert set(added.updated_movie_numbers) == {"MIZD-001", "mizd_002"}
    assert Movie.get_by_id(m1.id).is_collection is True
    assert Movie.get_by_id(m2.id).is_collection is True
    assert (
        Movie.get_by_id(m_legacy.id).field_owners["is_collection"]
        == COLLECTION_RULE_FIELD_OWNER
    )
    assert Movie.get_by_id(m_manual.id).is_collection is False
    assert Movie.get_by_id(m_plugin.id).is_collection is False
    assert Movie.get_by_id(m_other.id).is_collection is False
    assert svc.add_prefix("MIZD").updated_count == 0


def test_get_row_safe_inside_outer_transaction_when_empty(test_db):
    MovieCollectionRuleSettings.delete().execute()
    with get_database().atomic():
        movie = _movie("OFJE-001")
        assert svc.evaluate_and_apply_for_movie(movie) is True
    assert Movie.get_by_id(movie.id).is_collection is True
    assert MovieCollectionRuleSettings.select().count() == 1


def test_bidirectional_recalculate_and_settings_enqueue(test_db):
    res = svc.update_settings(
        MovieCollectionRuleSettingsUpdateRequest(
            duration_threshold_minutes=300,
            number_prefixes=["OFJE"],
            number_suffixes=["-V"],
            tag_names=["VR"],
        )
    )
    assert res.recalculation_queued is True
    assert (
        BackgroundTaskRun.select()
        .where(BackgroundTaskRun.task_key == svc.MOVIE_COLLECTION_RECALCULATE_TASK_KEY)
        .count()
        == 1
    )
    assert (
        svc.update_settings(
            MovieCollectionRuleSettingsUpdateRequest(number_prefixes=["OFJE"])
        ).recalculation_queued
        is False
    )

    matched_movies = [
        _movie("SSIS-001", duration=320),
        _movie("OFJE-100"),
        _movie("STAR-600-V"),
        _movie("ABP-001", tags=("vr",)),
    ]
    m_manual_single = _movie(
        "OFJE-999", duration=400, is_col=False, owner=MANUAL_MOVIE_FIELD_OWNER
    )
    m_manual_col = _movie("IPX-001", is_col=True, owner=MANUAL_MOVIE_FIELD_OWNER)
    m_legacy = _movie("DVAJ-001", is_col=True, owner=LEGACY_COLLECTION_PLUGIN_OWNER)

    stats = svc.recalculate_all_movies()
    assert (
        stats["marked_collection"],
        stats["restored_single"],
        stats["skipped_owned"],
    ) == (4, 1, 2)
    assert all(Movie.get_by_id(m.id).is_collection for m in matched_movies)
    assert Movie.get_by_id(m_legacy.id).is_collection is False
    assert "is_collection" not in (Movie.get_by_id(m_legacy.id).field_owners or {})
    assert Movie.get_by_id(m_manual_single.id).is_collection is False
    assert Movie.get_by_id(m_manual_col.id).is_collection is True

    svc.update_settings(
        MovieCollectionRuleSettingsUpdateRequest(
            duration_threshold_minutes=None,
            number_prefixes=[],
            number_suffixes=[],
            tag_names=[],
        )
    )
    assert svc.recalculate_all_movies()["restored_single"] == 4
    assert all(not Movie.get_by_id(m.id).is_collection for m in matched_movies)
    assert Movie.get_by_id(m_manual_col.id).is_collection is True


def test_recalculate_reruns_when_rules_change_mid_scan_and_reports_progress(test_db):
    svc.update_settings(
        MovieCollectionRuleSettingsUpdateRequest(
            duration_threshold_minutes=None,
            number_prefixes=["OFJE"],
            number_suffixes=[],
            tag_names=[],
        )
    )
    m_ofje = _movie("OFJE-001")
    m_mizd = _movie("MIZD-001")

    progress_events: list[dict] = []
    mutated = False

    class _StubReporter:
        def raise_if_cancelled(self) -> None:
            return None

        def progress_callback(self, payload: dict) -> None:
            nonlocal mutated
            progress_events.append(payload)
            if not mutated:
                mutated = True
                # 模拟重算扫描期间用户又改了规则（把 OFJE 换成 MIZD）。
                MovieCollectionRuleSettings.update(
                    number_prefixes=["MIZD"]
                ).where(MovieCollectionRuleSettings.id == 1).execute()

    svc.recalculate_all_movies(reporter=_StubReporter())
    assert Movie.get_by_id(m_ofje.id).is_collection is False
    assert Movie.get_by_id(m_mizd.id).is_collection is True
    assert progress_events[-1]["force"] is True
    assert "summary_patch" in progress_events[-1]

    class _CancelReporter:
        def raise_if_cancelled(self) -> None:
            raise TaskCancelledError("cancelled")

        def progress_callback(self, payload: dict) -> None:
            return None

    with pytest.raises(TaskCancelledError):
        svc.recalculate_all_movies(reporter=_CancelReporter())


def test_import_evaluates_immediately(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))
    cover = tmp_path / "cover.jpg"
    PILImage.new("RGB", (800, 538), color=(120, 40, 40)).save(cover, format="JPEG")
    svc.update_settings(
        MovieCollectionRuleSettingsUpdateRequest(
            number_prefixes=["OFJE"], tag_names=["精选"]
        )
    )

    with CatalogImportService() as importer:
        m_col, _ = importer.import_movie(
            PluginMovieMetadata(
                movie_number="OFJE-888",
                title="A",
                release_date="2025-05-01",
                cover_image_path=str(cover),
                duration_minutes=120,
            ),
            {"plugin_id": "t"},
        )
        m_single, _ = importer.import_movie(
            PluginMovieMetadata(
                movie_number="SSIS-888",
                title="B",
                release_date="2025-05-01",
                cover_image_path=str(cover),
                duration_minutes=120,
            ),
            {"plugin_id": "t"},
        )
        m_tag, _ = importer.import_movie(
            PluginMovieMetadata(
                movie_number="IPX-888",
                title="C",
                release_date="2025-05-01",
                cover_image_path=str(cover),
                duration_minutes=120,
                tags=("精选",),
            ),
            {"plugin_id": "t"},
        )
    assert m_col.is_collection is True
    assert m_tag.is_collection is True
    assert m_single.is_collection is False


def test_legacy_plugin_migration_and_api(client, account_user, test_db, tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        toml.dumps(
            {
                "plugins": {
                    "enabled": [LEGACY_COLLECTION_PLUGIN_ID],
                    "settings": {
                        LEGACY_COLLECTION_PLUGIN_ID: {
                            "duration_threshold_minutes": 260,
                            "number_features": ["OFJE", "MIZD"],
                            "suffix_number_features": ["-V"],
                            "tag_names": ["VR"],
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    import_module(
        "src.start.migrations.versions.20261228_01_add_movie_collection_rule_settings"
    ).migrate(test_db)

    row = MovieCollectionRuleSettings.get_by_id(1)
    assert (
        row.duration_threshold_minutes,
        row.number_prefixes,
        row.number_suffixes,
        row.tag_names,
    ) == (260, ["MIZD", "OFJE"], ["-V"], ["VR"])
    assert (
        LEGACY_COLLECTION_PLUGIN_ID
        not in toml.loads(cfg.read_text(encoding="utf-8"))["plugins"]["enabled"]
    )

    token = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "password123"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    _movie("BEST-101")

    get_body = client.get("/movies/collection-rules", headers=headers).json()
    assert get_body["duration_threshold_minutes"] == 260
    assert "recalculation_queued" not in get_body

    assert (
        client.post(
            "/movies/collection-rules/prefixes/preview",
            headers=headers,
            json={"prefix": "BEST"},
        ).json()["will_mark_count"]
        == 1
    )
    assert client.post(
        "/movies/collection-rules/prefixes",
        headers=headers,
        json={"prefix": "BEST"},
    ).json()["updated_movie_numbers"] == ["BEST-101"]
    assert (
        client.put(
            "/movies/collection-rules",
            headers=headers,
            json={"duration_threshold_minutes": None, "number_prefixes": ["OFJE"]},
        ).json()["recalculation_queued"]
        is True
    )
    assert (
        client.put(
            "/movies/collection-rules",
            headers=headers,
            json={"number_prefixes": None},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/movies/collection-rules/prefixes/preview",
            headers=headers,
            json={"prefix": "  "},
        ).status_code
        == 422
    )
