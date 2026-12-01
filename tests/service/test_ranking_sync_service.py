"""排行榜同步与多语言展示测试。"""

from contextlib import contextmanager

import pytest

from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.model import Movie, RankingItem
from src.service.discovery import ranking_service
from src.service.discovery.ranking_service import (
    RANKING_SOURCE_OWNERS,
    RANKING_SOURCES,
    RankingBoardDefinition,
    RankingSourceDefinition,
    register_plugin_ranking_sources,
)
from src.service.helpers import find_movie_by_number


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
