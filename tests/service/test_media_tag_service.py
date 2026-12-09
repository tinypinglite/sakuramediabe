from types import SimpleNamespace

import pytest

from src.model import (
    Media,
    MediaLibrary,
    MediaMediaTag,
    MediaTag,
    Movie,
    VideoItem,
)
from src.schema.playback.media_tags import MediaTagUpsertRequest
from src.service.playback import media_tag_service
from src.service.playback.media_tag_service import MediaTagRule


def test_media_tag_matching_uses_nfkc_casefold_and_substring():
    rules = (
        MediaTagRule(
            tag_id=1, name="subtitle", include_terms=("中文字幕",), exclude_terms=()
        ),
    )
    matches = media_tag_service.match_rules(rules, file_name="ABC-001_中文字幕.mp4")
    assert [(m.tag_id, m.matched_term) for m in matches] == [(1, "中文字幕")]

    full_width = (
        MediaTagRule(tag_id=2, name="4K", include_terms=("４Ｋ",), exclude_terms=()),
    )
    assert [
        m.tag_id
        for m in media_tag_service.match_rules(full_width, release_title="MOVIE 4k HDR")
    ] == [2]


def test_media_tag_matching_prefers_any_exclusion_and_allows_multiple_tags():
    rules = (
        MediaTagRule(
            tag_id=1, name="hd", include_terms=("1080p",), exclude_terms=("sample",)
        ),
        MediaTagRule(
            tag_id=2, name="archive", include_terms=("classic",), exclude_terms=()
        ),
        MediaTagRule(
            tag_id=3,
            name="watermark",
            include_terms=("1080p",),
            exclude_terms=("watermark",),
        ),
    )

    matches = media_tag_service.match_rules(
        rules,
        file_name="MOVIE-1080p.mkv",
        release_title="Classic release",
        release_description="No watermark",
    )
    assert [m.tag_id for m in matches] == [1, 2]
    assert [
        m.tag_id
        for m in media_tag_service.match_rules(
            rules, file_name="MOVIE-1080p-SAMPLE.mkv"
        )
    ] == [3]


def test_media_tag_terms_are_trimmed_and_casefold_deduplicated(test_db):
    tag = media_tag_service.create_tag(
        MediaTagUpsertRequest(
            name="dedupe",
            include_terms=["4K", " 4k ", "４Ｋ"],
            exclude_terms=[" Sample ", "sample"],
            enabled=True,
        )
    )
    assert tag.include_terms == ["4K"]
    assert tag.exclude_terms == ["Sample"]


def test_load_active_rules_excludes_disabled_tags(test_db):
    MediaTag.create(name="enabled", include_terms=["keep"], exclude_terms=[], enabled=True)
    MediaTag.create(
        name="disabled", include_terms=["keep"], exclude_terms=[], enabled=False
    )

    assert [rule.name for rule in media_tag_service.load_active_rules()] == ["enabled"]


def test_manual_assignment_accepts_disabled_tags_and_resets_to_auto(test_db):
    library = MediaLibrary.create(
        name="manual-assignment", provider_key="test", provider_config={}
    )
    movie = Movie.create(movie_number="MANUAL-001", title="manual")
    media = Media.create(movie=movie, library=library, file_name="MANUAL-001.4k.mp4")
    manual_tag = MediaTag.create(
        name="manual-disabled",
        include_terms=["never-auto"],
        exclude_terms=[],
        enabled=False,
    )
    auto_tag = MediaTag.create(
        name="auto-match", include_terms=["MANUAL-001"], exclude_terms=[], enabled=True
    )

    assignment = media_tag_service.set_manual_assignment(media.id, [manual_tag.id])
    assert assignment.is_media_tags_manually_managed is True
    assert [tag.id for tag in assignment.tags] == [manual_tag.id]
    assert set(
        MediaMediaTag.select(MediaMediaTag.tag)
        .where(MediaMediaTag.media == media.id)
        .tuples()
    ) == {(manual_tag.id,)}

    reset = media_tag_service.reset_media_assignment_to_auto(media.id)
    assert reset.is_media_tags_manually_managed is False
    assert [tag.id for tag in reset.tags] == [auto_tag.id]


def test_media_tag_media_count_only_counts_valid_jav_media(test_db):
    library = MediaLibrary.create(
        name="media-tag-count", provider_key="test", provider_config={}
    )
    movie = Movie.create(movie_number="COUNT-001", title="count")
    video = VideoItem.create(title="video")
    tag = MediaTag.create(
        name="counted", include_terms=["counted"], exclude_terms=[], enabled=True
    )
    MediaTag.create(name="empty", include_terms=["empty"], exclude_terms=[], enabled=True)
    invalid_only_tag = MediaTag.create(
        name="invalid-only",
        include_terms=["invalid-only"],
        exclude_terms=[],
        enabled=True,
    )
    valid_media = Media.create(movie=movie, library=library, file_name="valid.mp4")
    invalid_media = Media.create(
        movie=movie, library=library, file_name="invalid.mp4", valid=False
    )
    video_media = Media.create(video_item=video, library=library, file_name="video.mp4")
    for media in (valid_media, invalid_media, video_media):
        MediaMediaTag.create(media=media, tag=tag)
    MediaMediaTag.create(media=invalid_media, tag=invalid_only_tag)

    listed = media_tag_service.list_tags()
    updated = media_tag_service.update_tag(
        tag.id,
        MediaTagUpsertRequest(
            name="counted", include_terms=["counted"], exclude_terms=[], enabled=True
        ),
    )

    assert {item.name: item.media_count for item in listed} == {
        "counted": 1,
        "empty": 0,
        "invalid-only": 0,
    }
    assert updated.media_count == 1


@pytest.mark.parametrize("terms", [[], [" "], ["x" * 101]])
def test_media_tag_create_rejects_invalid_include_terms(terms):
    with pytest.raises(ValueError):
        MediaTagUpsertRequest(
            name="invalid", include_terms=terms, exclude_terms=[], enabled=True
        )


def test_media_tag_retag_is_idempotent_uses_snapshot_and_clears_disabled_tags(test_db):
    library = MediaLibrary.create(
        name="retag-library", provider_key="test", provider_config={}
    )
    movie = Movie.create(movie_number="RETAG-001", title="retag")
    media = Media.create(
        movie=movie,
        library=library,
        file_name="RETAG-001.mp4",
        release_title="4K release",
        release_description="中文字幕",
    )
    filename_tag = MediaTag.create(
        name="by-file", include_terms=["RETAG-001"], exclude_terms=[], enabled=True
    )
    snapshot_tag = MediaTag.create(
        name="by-snapshot", include_terms=["中文字幕"], exclude_terms=[], enabled=True
    )
    disabled_tag = MediaTag.create(
        name="disabled-old", include_terms=["RETAG-001"], exclude_terms=[], enabled=False
    )
    MediaMediaTag.create(media=media, tag=disabled_tag)
    events = []
    reporter = SimpleNamespace(emit=lambda **payload: events.append(payload))

    first = media_tag_service.retag_all_jav_media(reporter=reporter)
    assert first == {
        "total_media": 1,
        "tagged_media": 1,
        "updated_media": 1,
        "cleared_media": 0,
        "manual_skipped": 0,
        "failed_media": 0,
    }
    assert set(
        MediaMediaTag.select(MediaMediaTag.tag)
        .where(MediaMediaTag.media == media.id)
        .tuples()
    ) == {(filename_tag.id,), (snapshot_tag.id,)}
    assert events[-1]["current"] == events[-1]["total"] == 1

    second = media_tag_service.retag_all_jav_media(reporter=reporter)
    assert second["updated_media"] == 0 and second["tagged_media"] == 1

    MediaTag.update(enabled=False).execute()
    cleared = media_tag_service.retag_all_jav_media(reporter=reporter)
    assert cleared == {
        "total_media": 1,
        "tagged_media": 0,
        "updated_media": 1,
        "cleared_media": 1,
        "manual_skipped": 0,
        "failed_media": 0,
    }
    assert not MediaMediaTag.select().exists()


def test_media_tag_retag_skips_video_and_manually_managed_media(test_db):
    library = MediaLibrary.create(
        name="retag-skip-library", provider_key="test", provider_config={}
    )
    Media.create(
        video_item=VideoItem.create(title="video"),
        library=library,
        file_name="video.mp4",
    )
    events = []
    empty_stats = media_tag_service.retag_all_jav_media(
        reporter=SimpleNamespace(emit=lambda **payload: events.append(payload))
    )
    assert empty_stats["total_media"] == 0
    assert len(events) == 1
    assert events[0]["current"] == events[0]["total"] == 0
    assert events[0]["summary_patch"] == empty_stats

    movie = Movie.create(movie_number="RETAG-MANUAL-001", title="manual")
    media = Media.create(
        movie=movie, library=library, file_name="RETAG-MANUAL-001.mp4"
    )
    manual_tag = MediaTag.create(
        name="manual", include_terms=["not-auto"], exclude_terms=[], enabled=True
    )
    MediaTag.create(
        name="auto", include_terms=["RETAG-MANUAL-001"], exclude_terms=[], enabled=True
    )
    media_tag_service.set_manual_assignment(media.id, [manual_tag.id])

    stats = media_tag_service.retag_all_jav_media(
        reporter=SimpleNamespace(emit=lambda **payload: None)
    )
    assert stats == {
        "total_media": 1,
        "tagged_media": 0,
        "updated_media": 0,
        "cleared_media": 0,
        "manual_skipped": 1,
        "failed_media": 0,
    }
    assert set(
        MediaMediaTag.select(MediaMediaTag.tag)
        .where(MediaMediaTag.media == media.id)
        .tuples()
    ) == {(manual_tag.id,)}


def test_attach_matching_tags_replace_skips_writes_when_unchanged(test_db, monkeypatch):
    movie = Movie.create(movie_number="RETAG-NOOP-001", title="noop")
    library = MediaLibrary.create(name="lib-noop", provider_key="demo", provider_config={})
    media = Media.create(movie=movie, library=library, file_name="RETAG-NOOP-001-4K.mp4")
    tag = MediaTag.create(name="4K", include_terms=["4K"], exclude_terms=[], enabled=True)
    rules = media_tag_service.load_active_rules()

    first = media_tag_service.attach_matching_tags(media, rules, replace=True)
    assert first == {tag.id}

    def forbid_write(*_args, **_kwargs):
        raise AssertionError("标签集合未变化时不应执行写库操作")

    monkeypatch.setattr(MediaMediaTag, "delete", forbid_write)
    monkeypatch.setattr(MediaMediaTag, "insert_many", forbid_write)
    second = media_tag_service.attach_matching_tags(media, rules, replace=True)
    assert second == {tag.id}
