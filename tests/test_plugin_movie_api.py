"""插件契约回归测试：MovieSnapshot / context.movies / import_movie_by_number。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime

import pytest
from playhouse.test_utils import count_queries

from src.model import Actor, Movie, MovieActor, MovieTag, Tag
from src.plugins import (
    MOVIE_SNAPSHOT_FIELDS,
    MoviePage,
    MovieQueryFilters,
    MovieSnapshot,
)
from src.plugins.context import MovieApi, PluginContext
from src.service.catalog.plugin_sources import MetadataSourceService


def _create_movie(test_db, **overrides) -> Movie:
    fields = {
        "movie_number": "ABP-001",
        "title": "旧标题",
        "summary": "旧简介",
    }
    fields.update(overrides)
    return Movie.create(**fields)


def test_movies_get_returns_immutable_public_snapshot_or_none(test_db):
    movie = _create_movie(
        test_db,
        heat=999,
        interaction_stats={"score": 4.5, "watched_count": 12},
    )
    api = MovieApi("demo_plugin")

    assert api.get(999999) is None
    snapshot = api.get(movie.id)
    assert isinstance(snapshot, MovieSnapshot)
    assert set(snapshot.values) == set(MOVIE_SNAPSHOT_FIELDS)
    assert "extra" not in snapshot.values and "field_owners" not in snapshot.values
    assert snapshot.values["movie_number"] == "ABP-001"
    assert snapshot.values["title"] == "旧标题"
    assert snapshot.values["heat"] == 999
    assert snapshot.movie_id == movie.id
    assert snapshot.revision == 0
    assert snapshot.owners == {}

    with pytest.raises(FrozenInstanceError):
        snapshot.movie_id = 99
    with pytest.raises(TypeError):
        snapshot.values["title"] = "被插件改坏"
    with pytest.raises(TypeError):
        snapshot.owners["title"] = "plugin:other"
    with pytest.raises(TypeError):
        snapshot.values["interaction_stats"]["score"] = 5
    assert Movie.get_by_id(movie.id).title == "旧标题"


def test_movies_find_by_numbers_preserves_numeric_separator(test_db):
    _create_movie(test_db, movie_number="ABP-001")
    _create_movie(test_db, movie_number="072625_001")
    api = MovieApi("demo_plugin")

    # 大小写不敏感 + 下划线/连字符候选，与人工输入点查同语义。
    assert [s.values["movie_number"] for s in api.find_by_numbers(["abp-001"])] == ["ABP-001"]
    assert api.find_by_numbers(["072625-001"]) == []
    _create_movie(test_db, movie_number="072625-001")
    assert [
        s.values["movie_number"] for s in api.find_by_numbers(["072625-001", "072625_001"])
    ] == ["072625-001", "072625_001"]
    assert api.find_by_numbers(["abp_001"])[0].values["movie_number"] == "ABP-001"

    # 找不到的番号跳过；重复番号按输入顺序去重。
    assert [
        s.values["movie_number"]
        for s in api.find_by_numbers(["abp-001", "ZZZ-999", "ABP-001"])
    ] == ["ABP-001"]


def test_movies_query_filters_by_single_year(test_db):
    _create_movie(test_db, release_date=datetime(2024, 5, 1))
    _create_movie(test_db, movie_number="ABP-002", release_date=datetime(2023, 5, 1))

    page = MovieApi("demo_plugin").query(filters=MovieQueryFilters(year=2024))

    assert [item.values["movie_number"] for item in page.items] == ["ABP-001"]


def test_movies_list_page_walks_full_library_by_id_cursor(test_db):
    first = _create_movie(test_db, movie_number="ABP-001")
    second = _create_movie(test_db, movie_number="ABP-002")
    third = _create_movie(test_db, movie_number="ABP-003")
    api = MovieApi("demo_plugin")

    first_page = api.list_page(limit=2)
    assert isinstance(first_page, MoviePage)
    assert [item.movie_id for item in first_page.items] == [first.id, second.id]
    assert first_page.next_cursor == second.id

    second_page = api.list_page(after_id=first_page.next_cursor, limit=2)
    assert [item.movie_id for item in second_page.items] == [third.id]
    assert second_page.next_cursor is None


def test_movies_patch_goes_through_gateway(test_db):
    movie = _create_movie(test_db)
    api = MovieApi("demo_plugin")

    assert api.patch(movie.id, {"title": "插件标题"}, expected_revision=0) is True
    assert api.patch(movie.id, {"is_collection": True}, expected_revision=1) is True
    snapshot = api.get(movie.id)
    assert snapshot.values["title"] == "插件标题"
    assert snapshot.values["is_collection"] is True
    assert snapshot.owners == {
        "title": "plugin:demo_plugin",
        "is_collection": "plugin:demo_plugin",
    }
    assert snapshot.revision == 2

    # 陈旧 revision：返回 False 且零修改。
    assert api.patch(movie.id, {"title": "再次写入"}, expected_revision=0) is False
    assert api.get(movie.id).values["title"] == "插件标题"

    # 非法字段（不在白名单）直接抛错，不静默。
    with pytest.raises(ValueError, match="非受保护字段"):
        api.patch(movie.id, {"heat": 999}, expected_revision=1)


def test_movie_page_batches_relations_without_cross_movie_leaks(test_db):
    actor = Actor.create(name="演员", height_cm=168)
    tag = Tag.create(name="标签")
    movies = [
        _create_movie(
            test_db, movie_number=f"ABP-{i}", series_name="系列", is_blacklisted=True
        )
        for i in range(5)
    ]
    for movie in movies[1:]:
        MovieActor.create(movie=movie, actor=actor)
        MovieTag.create(movie=movie, tag=tag)

    with count_queries(only_select=True) as queries:
        page = MovieApi("demo_plugin").list_page(limit=4)

    assert queries.count <= 4  # 防止逐部查询关联；允许后续减少查询。
    assert page.next_cursor == movies[3].id
    assert page.items[0].actors == ()
    assert page.items[0].tags == ()
    for snapshot in page.items[1:]:
        assert snapshot.values["is_blacklisted"] is True
        assert snapshot.values["series_name"] == "系列"
        assert [item.actor_id for item in snapshot.actors] == [actor.id]
        assert snapshot.actors[0].values["height_cm"] == 168
        assert [item.tag_id for item in snapshot.tags] == [tag.id]


def test_import_movie_by_number_returns_snapshot(test_db, monkeypatch):
    movie = Movie.create(movie_number="ABP-001", title="导入标题", summary="导入简介")
    actor = Actor.create(name="导入演员")
    tag = Tag.create(name="导入标签")
    MovieActor.create(movie=movie, actor=actor)
    MovieTag.create(movie=movie, tag=tag)

    monkeypatch.setattr(
        MetadataSourceService,
        "import_by_number",
        lambda movie_number, importer, force_subscribed=False: (movie, True),
    )

    context = PluginContext(plugin_id="demo_plugin", settings={}, data_dir="")
    snapshot = context.import_movie_by_number("ABP-001")

    assert isinstance(snapshot, MovieSnapshot)
    assert snapshot.movie_id == movie.id
    assert snapshot.values["title"] == "导入标题"
    assert snapshot.values["movie_number"] == "ABP-001"
    assert snapshot.revision == 0
    assert snapshot.owners == {}
    assert not hasattr(snapshot, "save")
    assert snapshot.actors[0].actor_id == actor.id
    assert snapshot.tags[0].tag_id == tag.id
