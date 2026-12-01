from types import SimpleNamespace

from src.model import Movie, MovieTag, Tag
from src.service.catalog import tag_service


def _reporter():
    events: list[dict] = []
    return SimpleNamespace(emit=lambda **payload: events.append(payload)), events


def test_normalize_merges_same_target_and_keeps_unknown_tags(test_db):
    first = Movie.create(movie_number="TAG-001", title="first")
    second = Movie.create(movie_number="TAG-002", title="second")
    big_tits = Tag.create(name="Big tits")
    giant = Tag.create(name="巨乳")
    unknown = Tag.create(name="不存在的标签")
    MovieTag.create(movie=first, tag=big_tits)
    MovieTag.create(movie=second, tag=giant)
    MovieTag.create(movie=second, tag=unknown)
    reporter, events = _reporter()

    stats = tag_service.normalize_tags(
        reporter=reporter, language="zh-CN"
    )

    assert stats["merged"] == 1
    assert stats["renamed"] == 0
    assert stats["unchanged"] == 2
    assert set(Tag.select(Tag.name).scalars()) == {"巨乳", "不存在的标签"}
    assert MovieTag.select().where(MovieTag.tag == giant).count() == 2
    assert events[-1]["summary_patch"] == stats


def test_normalize_renames_when_target_does_not_exist_and_is_idempotent(test_db):
    movie = Movie.create(movie_number="TAG-003", title="third")
    tag = Tag.create(name="Big tits")
    MovieTag.create(movie=movie, tag=tag)
    reporter, _ = _reporter()

    first = tag_service.normalize_tags(
        reporter=reporter, language="zh-CN"
    )
    second = tag_service.normalize_tags(
        reporter=reporter, language="zh-CN"
    )

    assert first["renamed"] == 1
    assert Tag.get_by_id(tag.id).name == "巨乳"
    assert second["renamed"] == 0
    assert second["merged"] == 0


def test_resolve_tag_name_maps_known_and_preserves_unknown():
    assert tag_service.resolve_tag_name("顏射", "zh-CN") == "颜射"
    assert tag_service.resolve_tag_name("Big tits", "zh-CN") == "巨乳"
    assert tag_service.resolve_tag_name("4K", "zh-CN") == "4K"
    assert tag_service.resolve_tag_name("巨乳", "en") == "Big Tits"
    assert tag_service.resolve_tag_name("不存在的标签", "zh-CN") == "不存在的标签"
    assert tag_service.resolve_tag_name("颜射", "en") == "颜射"
