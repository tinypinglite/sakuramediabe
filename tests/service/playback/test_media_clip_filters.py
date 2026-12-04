from pathlib import Path

from src.config.config import settings
from src.model import (
    ClipCollection,
    ClipCollectionItem,
    Image,
    Media,
    MediaClip,
    MediaLibrary,
    Movie,
)
from src.service.playback import media_clip_service


def _create_clip(
    tmp_path: Path,
    index: int,
    *,
    movie_number: str,
    title: str,
) -> MediaClip:
    library = MediaLibrary.get_or_create(
        name="clip-filter-library",
        defaults={"provider_key": "demo", "provider_config": {}},
    )[0]
    movie = Movie.create(
        movie_number=movie_number,
        title=title or movie_number,
    )
    media = Media.create(movie=movie, library=library, file_name=f"clip-{index}.mp4")
    Image.create(origin=f"clip-filter-{index}.webp")
    payload = b"valid clip"
    relative_path = f"{movie_number}/{index}.mp4"
    clip_path = tmp_path / relative_path
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(payload)
    return MediaClip.create(
        media=media,
        movie_number=movie_number,
        start_offset_seconds=index * 10,
        end_offset_seconds=index * 10 + 10,
        title=title,
        file_path=relative_path,
        file_size_bytes=len(payload),
        duration_seconds=10,
    )


def test_keyword_matches_movie_number_and_title(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    first = _create_clip(tmp_path, 1, movie_number="CLIPFILTER-001", title="雨夜天台")
    _create_clip(tmp_path, 2, movie_number="CLIPFILTER-002", title="晴天")

    by_number = media_clip_service.list_media_clips(keyword="clipfilter001")
    by_title = media_clip_service.list_media_clips(keyword="天台")
    no_match = media_clip_service.list_media_clips(keyword="不存在")

    assert [item.clip_id for item in by_number.items] == [first.id]
    assert [item.clip_id for item in by_title.items] == [first.id]
    assert no_match.total == 0


def test_keyword_title_match_is_case_insensitive(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    clip = _create_clip(tmp_path, 1, movie_number="CLIPCASE-001", title="Rainy Night")

    page = media_clip_service.list_media_clips(keyword="rainy")

    assert [item.clip_id for item in page.items] == [clip.id]


def test_exclude_collection_filters_clips(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    first = _create_clip(tmp_path, 1, movie_number="CLIPFILTER-001", title="雨夜天台")
    second = _create_clip(tmp_path, 2, movie_number="CLIPFILTER-002", title="晴天")
    third = _create_clip(tmp_path, 3, movie_number="CLIPFILTER-003", title="早晨")
    collection = ClipCollection.create(name="切片过滤合集", description="")
    ClipCollectionItem.create(collection=collection, clip=first, position=0)

    page = media_clip_service.list_media_clips(exclude_collection_id=collection.id)

    assert {item.clip_id for item in page.items} == {second.id, third.id}
    assert page.total == 2


def test_list_media_clips_does_not_delete_completed_clips_missing_on_disk(
    test_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    clip = MediaClip.create(
        movie_number="CLIPDISK-001",
        start_offset_seconds=0,
        end_offset_seconds=10,
        title="missing-on-disk",
        file_path="CLIPDISK-001/1.mp4",
        file_size_bytes=1234,
        duration_seconds=10,
    )
    placeholder = MediaClip.create(
        movie_number="CLIPDISK-002",
        start_offset_seconds=0,
        end_offset_seconds=10,
        title="placeholder",
        file_path="",
        file_size_bytes=0,
        duration_seconds=0,
    )

    page = media_clip_service.list_media_clips()

    assert [item.clip_id for item in page.items] == [clip.id]
    assert page.total == 1
    assert MediaClip.get_or_none(MediaClip.id == clip.id) is not None
    assert MediaClip.get_or_none(MediaClip.id == placeholder.id) is not None


def test_in_collection_filters_clips_without_duplicates(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    collected = _create_clip(tmp_path, 1, movie_number="CLIPFILTER-101", title="已入合集")
    uncollected = _create_clip(tmp_path, 2, movie_number="CLIPFILTER-102", title="未入合集")
    collection_a = ClipCollection.create(name="切片合集 A", description="")
    collection_b = ClipCollection.create(name="切片合集 B", description="")
    ClipCollectionItem.create(collection=collection_a, clip=collected, position=0)
    ClipCollectionItem.create(collection=collection_b, clip=collected, position=0)

    all_page = media_clip_service.list_media_clips()
    in_page = media_clip_service.list_media_clips(in_collection=True)
    out_page = media_clip_service.list_media_clips(in_collection=False)

    assert {item.clip_id for item in all_page.items} == {collected.id, uncollected.id}
    assert all_page.total == 2
    assert [item.clip_id for item in in_page.items] == [collected.id]
    assert in_page.total == 1
    assert [item.clip_id for item in out_page.items] == [uncollected.id]
    assert out_page.total == 1
