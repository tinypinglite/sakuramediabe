from types import SimpleNamespace

from src.config.config import settings
from src.model import (
    Image,
    Media,
    MediaThumbnail,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY


def test_video_list_dimensions_and_uncollected_filter(client, auth_headers, make_library):
    library = make_library("video-list-library", provider_key="pornbox")
    collected = VideoItem.create(title="portrait video")
    Media.create(
        video_item=collected, library=library, file_name="portrait.mp4", resolution=" 720X1280 "
    )
    uncollected = VideoItem.create(title="未归类视频")
    collection = VideoCollection.create(name="视频列表合集", description="")
    VideoCollectionItem.create(collection=collection, video_item=collected, position=0)

    default_list = client.get("/videos", headers=auth_headers)
    assert default_list.status_code == 200
    assert default_list.json()["total"] == 2
    portrait = next(i for i in default_list.json()["items"] if i["id"] == collected.id)
    assert (portrait["cover_width"], portrait["cover_height"]) == (720, 1280)

    filtered = client.get("/videos", params={"uncollected": True}, headers=auth_headers)
    assert filtered.status_code == 200
    assert [item["id"] for item in filtered.json()["items"]] == [uncollected.id]


def test_video_detail_deliveries_and_media_validity(
    client, auth_headers, make_library, monkeypatch
):
    library = make_library("video-validity-library", provider_key="pornbox")
    mixed = VideoItem.create(title="mixed validity")
    invalid_media = Media.create(
        video_item=mixed,
        library=library,
        file_name="invalid.mp4",
        duration_seconds=999,
        valid=False,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_TERMINAL,
    )
    valid_media = Media.create(
        video_item=mixed,
        library=library,
        file_name="valid.mp4",
        duration_seconds=60,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_RETRY_WAIT,
    )
    all_invalid = VideoItem.create(title="all invalid")
    only_invalid = Media.create(
        video_item=all_invalid, library=library, file_name="bad.mp4", duration_seconds=999, valid=False
    )
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "require",
        lambda _provider_key: SimpleNamespace(playback_deliveries=("proxy", "redirect")),
    )

    mixed_body = client.get(f"/videos/{mixed.id}", headers=auth_headers).json()
    assert mixed_body["can_play"] is True
    # 时长取第一条有效媒体，而不是 id 更小的失效副本。
    assert mixed_body["duration_seconds"] == 60
    media_by_id = {item["media_id"]: item for item in mixed_body["media_items"]}
    assert media_by_id[invalid_media.id]["valid"] is False
    assert media_by_id[invalid_media.id]["play_url"] == ""
    assert media_by_id[invalid_media.id]["thumbnail_generation_state"] == Media.THUMBNAIL_STATE_TERMINAL
    assert media_by_id[valid_media.id]["play_url"] != ""
    assert media_by_id[valid_media.id]["playback_deliveries"] == ["proxy", "redirect"]
    assert media_by_id[valid_media.id]["thumbnail_generation_state"] == Media.THUMBNAIL_STATE_RETRY_WAIT

    invalid_body = client.get(f"/videos/{all_invalid.id}", headers=auth_headers).json()
    assert invalid_body["can_play"] is False
    assert invalid_body["duration_seconds"] == 0
    assert invalid_body["media_items"][0]["media_id"] == only_invalid.id
    assert invalid_body["media_items"][0]["play_url"] == ""
    assert invalid_body["media_items"][0]["thumbnail_generation_state"] == Media.THUMBNAIL_STATE_PENDING


def test_video_update_cover_and_rejects_foreign_thumbnail(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "require",
        lambda _provider_key: SimpleNamespace(playback_deliveries=("proxy",)),
    )
    library = make_library("video-cover-library", provider_key="pornbox")
    old_image = Image.create(origin="videos/auto-cover.webp")
    video = VideoItem.create(title="cover video", cover_image=old_image)
    media = Media.create(video_item=video, library=library, file_name="cover.mp4")
    (tmp_path / "cover-thumbnail.webp").write_bytes(b"thumbnail-bytes")
    thumb_image = Image.create(origin="cover-thumbnail.webp")
    thumbnail = MediaThumbnail.create(media=media, image=thumb_image, offset=20)

    updated = client.patch(
        f"/videos/{video.id}", json={"cover_thumbnail_id": thumbnail.id}, headers=auth_headers
    )
    assert updated.status_code == 200
    cover_image = VideoItem.get_by_id(video.id).cover_image
    assert cover_image.id != thumb_image.id
    assert updated.json()["cover_image"]["origin"].startswith(f"/files/images/{cover_image.origin}?")
    assert Image.get_or_none(id=old_image.id) is None

    other = VideoItem.create(title="other video")
    other_media = Media.create(video_item=other, library=library, file_name="other.mp4")
    foreign_thumb = MediaThumbnail.create(
        media=other_media, image=Image.create(origin="videos/other.webp"), offset=10
    )
    rejected = client.patch(
        f"/videos/{video.id}", json={"cover_thumbnail_id": foreign_thumb.id}, headers=auth_headers
    )
    assert rejected.status_code == 404
    assert rejected.json()["error"]["code"] == "video_cover_thumbnail_not_found"
