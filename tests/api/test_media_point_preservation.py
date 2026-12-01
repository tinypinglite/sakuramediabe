from types import SimpleNamespace

import pytest
from PIL import Image as PILImage

from src.config.config import settings
from src.model import (
    ClipCollection,
    ClipCollectionItem,
    Image,
    Media,
    MediaClip,
    MediaPoint,
    MediaThumbnail,
    MomentCollection,
    MomentCollectionItem,
    Movie,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
from src.service.discovery import moment_recommendation_service
from src.service.playback import media_service


@pytest.mark.parametrize(("kind", "delete_video"), [("jav", False), ("video", False), ("video", True)])
def test_deleted_source_preserves_points_images_collections_and_clips(
    client, auth_headers, make_library, monkeypatch, tmp_path, kind, delete_video,
):
    image_root = tmp_path / "images"
    image_root.mkdir()
    clip_root = tmp_path / "clips"
    clip_root.mkdir()
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr("src.service.playback.media_clip_service.media_clip_root_path", lambda: clip_root)
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "storage_for",
        lambda _: SimpleNamespace(delete_media=lambda **kwargs: None),
    )
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "require",
        lambda _: SimpleNamespace(playback_deliveries=("proxy",)),
    )
    monkeypatch.setattr(
        media_service, "get_qdrant_thumbnail_store",
        lambda: SimpleNamespace(delete_by_media_id=lambda _: None),
    )
    library = make_library("preservation")
    owner = (
        {"movie": Movie.create(movie_number="KEEP-001", title="JAV")}
        if kind == "jav" else {"video_item": VideoItem.create(title="Video")}
    )
    media = Media.create(library=library, file_name="source.mp4", **owner)
    # JAV 同影片仍有另一版本时时刻改挂到保留版本；非 JAV 条目删除会连其余媒体一并清理。
    other_media = Media.create(library=library, file_name="other.mp4", **owner)
    sibling_video = sibling_media = video_collection = None
    if kind == "video":
        sibling_video = VideoItem.create(title="duplicate copy")
        sibling_media = Media.create(video_item=sibling_video, library=library, file_name="sibling.mp4")
        video_collection = VideoCollection.create(name="sync collection")
        VideoCollectionItem.create(collection=video_collection, video_item=owner["video_item"], position=0)
        VideoCollectionItem.create(collection=video_collection, video_item=sibling_video, position=1)
    thumbnails = []
    for offset in (10, 20, 30):
        path = image_root / f"{offset}.webp"
        PILImage.new("RGB", (20, 20), "blue").save(path)
        image = Image.create(origin=path.name)
        thumbnails.append(MediaThumbnail.create(media=media, image=image, offset=offset))
    point_ids = []
    for thumbnail in thumbnails[:2]:
        response = client.post("/media-points", headers=auth_headers, json={"media_id": media.id, "thumbnail_id": thumbnail.id})
        assert response.status_code == 201, response.text
        point_ids.append(response.json()["point_id"])
    repeated = client.post("/media-points", headers=auth_headers, json={"media_id": media.id, "thumbnail_id": thumbnails[0].id})
    assert repeated.status_code == 200 and repeated.json()["point_id"] == point_ids[0]
    detail_path = f"/movies/{media.movie_number}" if kind == "jav" else f"/videos/{media.video_item_id}"
    detail = client.get(detail_path, headers=auth_headers)
    assert detail.status_code == 200, detail.text
    source_detail = next(item for item in detail.json()["media_items"] if item["media_id"] == media.id)
    assert [point["point_id"] for point in source_detail["points"]] == point_ids
    assert client.get(source_detail["points"][0]["image"]["origin"]).status_code == 200
    original = MediaPoint.get_by_id(point_ids[0])
    assert original.movie_number == media.movie_number
    assert original.video_item_id == media.video_item_id
    collection = MomentCollection.create(name="saved")
    for position, point_id in enumerate(reversed(point_ids)):
        MomentCollectionItem.create(collection=collection, point=point_id, position=position)
    if kind == "video":
        video = owner["video_item"]
        video.cover_image = thumbnails[0].image_id
        video.save()
    clip_path = clip_root / "clip.mp4"
    clip_path.write_bytes(b"test video bytes")
    clip = MediaClip.create(
        media=media, movie_number=media.movie_number, start_offset_seconds=10, end_offset_seconds=20,
        file_path="clip.mp4", file_size_bytes=clip_path.stat().st_size, duration_seconds=10,
    )
    clip_collection = ClipCollection.create(name="clips")
    ClipCollectionItem.create(collection=clip_collection, clip=clip, position=0)

    response = client.delete(
        f"/videos/{media.video_item_id}" if delete_video else f"/media/{media.id}", headers=auth_headers,
    )
    assert response.status_code == 204, response.text
    assert Media.get_or_none(Media.id == media.id) is None
    assert bool(Media.get_or_none(Media.id == other_media.id)) is (kind == "jav")
    if kind == "video":
        # 同步清理合集关联，但不连带删除其它独立视频。
        assert not VideoCollectionItem.select().where(VideoCollectionItem.video_item == owner["video_item"]).exists()
        assert client.get(f"/videos/{owner['video_item'].id}", headers=auth_headers).status_code == 404
        assert Media.get_or_none(Media.id == sibling_media.id) is not None
        members = client.get(f"/video-collections/{video_collection.id}/videos", headers=auth_headers)
        assert [item["video"]["id"] for item in members.json()["items"]] == [sibling_video.id]
    expected_media_id = other_media.id if kind == "jav" else None
    for point_id in point_ids:
        point = MediaPoint.get_by_id(point_id)
        assert point.media_id == expected_media_id and point.thumbnail_id is None
    assert MediaPoint.get_by_id(point_ids[0]).created_at == original.created_at
    point_image_paths = [
        image_root / MediaPoint.get_by_id(point_id).image.origin
        for point_id in point_ids
    ]
    assert all(
        MediaPoint.get_by_id(point_id).image.origin.startswith("media_points/")
        for point_id in point_ids
    )
    assert all(path.is_file() for path in point_image_paths)
    assert not (image_root / "10.webp").exists()
    assert not (image_root / "20.webp").exists()
    assert not (image_root / "30.webp").exists()
    assert moment_recommendation_service._load_seeds() == []
    if kind == "jav":
        refreshed = client.get(detail_path, headers=auth_headers).json()
        target_detail = next(
            item for item in refreshed["media_items"]
            if item["media_id"] == other_media.id
        )
        assert [point["point_id"] for point in target_detail["points"]] == point_ids

    for filter_kind, total in [(kind, 2), ("all", 2), ("video" if kind == "jav" else "jav", 0)]:
        response = client.get("/media-points", params={"kind": filter_kind, "page_size": 1}, headers=auth_headers)
        assert response.status_code == 200, response.text
        assert response.json()["total"] == total
        assert len(response.json()["items"]) == min(total, 1)
    item = client.get("/media-points", params={"kind": kind}, headers=auth_headers).json()["items"][0]
    assert item["media_id"] == expected_media_id and item["thumbnail_id"] is None
    assert item["movie_number"] == media.movie_number and item["video_item_id"] == media.video_item_id
    assert client.get(item["image"]["origin"]).status_code == 200
    listing = client.get("/media", params={"kind": kind}, headers=auth_headers)
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 1
    summary = client.get(f"/moment-collections/{collection.id}", headers=auth_headers)
    assert summary.status_code == 200, summary.text
    assert summary.json()["point_count"] == 2 and summary.json()["cover_image"] is not None
    members = client.get(f"/moment-collections/{collection.id}/points", headers=auth_headers)
    assert members.status_code == 200, members.text
    assert [item["point_id"] for item in members.json()["items"]] == list(reversed(point_ids))
    clip_listing = client.get("/media-clips", headers=auth_headers)
    assert clip_listing.status_code == 200, clip_listing.text
    saved_clip = clip_listing.json()["items"][0]
    assert saved_clip["media_id"] is None and saved_clip["cover_image"] is None
    assert client.get(saved_clip["stream_url"]).content == clip_path.read_bytes()
    assert ClipCollectionItem.select().where(ClipCollectionItem.clip == clip).exists()

    assert client.delete(f"/media-points/{point_ids[1]}").status_code == 401
    assert MediaPoint.get_or_none(MediaPoint.id == point_ids[1]) is not None
    for point_id in point_ids:
        assert client.delete(f"/media-points/{point_id}", headers=auth_headers).status_code == 204
    assert not MomentCollectionItem.select().where(MomentCollectionItem.collection == collection).exists()
    assert all(not path.exists() for path in point_image_paths)
    if kind == "video":
        assert VideoItem.get_or_none(VideoItem.id == media.video_item_id) is None
    assert client.delete(f"/media-points/{point_ids[0]}", headers=auth_headers).status_code == 404
    assert clip_path.is_file()


def test_replacing_video_cover_keeps_image_referenced_by_orphan_point(
    client, auth_headers, make_library, monkeypatch, tmp_path,
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "require",
        lambda _: SimpleNamespace(playback_deliveries=("proxy",)),
    )
    old_path = tmp_path / "old.webp"
    PILImage.new("RGB", (20, 20), "blue").save(old_path)
    old_image = Image.create(origin=old_path.name)
    video = VideoItem.create(title="video", cover_image=old_image)
    point = MediaPoint.create(image=old_image, video_item_id=video.id, offset_seconds=10)
    library = make_library("covers")
    media = Media.create(video_item=video, library=library, file_name="other.mp4")
    thumbnail_path = tmp_path / "thumb.webp"
    PILImage.new("RGB", (20, 20), "red").save(thumbnail_path)
    new_image = Image.create(origin="thumb.webp")
    thumbnail = MediaThumbnail.create(media=media, image=new_image, offset=20)

    response = client.patch(
        f"/videos/{video.id}", headers=auth_headers, json={"cover_thumbnail_id": thumbnail.id}
    )

    assert response.status_code == 200, response.text
    cover_image = VideoItem.get_by_id(video.id).cover_image
    assert cover_image.id != new_image.id
    assert cover_image.origin.startswith(f"videos/{video.id}/cover/")
    assert (tmp_path / cover_image.origin).read_bytes() == thumbnail_path.read_bytes()
    assert Image.get_or_none(Image.id == new_image.id) is not None
    assert old_path.is_file() and Image.get_or_none(Image.id == old_image.id) is not None
    assert client.delete(f"/media-points/{point.id}", headers=auth_headers).status_code == 204
    assert not old_path.exists()
    assert Image.get_or_none(Image.id == new_image.id) is not None
