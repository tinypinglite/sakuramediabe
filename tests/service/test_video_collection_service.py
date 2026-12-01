from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from src.model import (
    Image,
    Media,
    MediaLibrary,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)
from src.plugins.provider_protocol import ProviderUnavailableError
from src.service.videos import video_collection_service


def test_collection_keeps_members_when_one_provider_is_missing(test_db, monkeypatch):
    missing_lib = MediaLibrary.create(
        name="missing-lib", provider_key="missing", provider_config={}
    )
    local_lib = MediaLibrary.create(
        name="local-lib", provider_key="local", provider_config={}
    )
    unavailable_video = VideoItem.create(title="video-1")
    playable_video = VideoItem.create(title="video-2")
    empty_video = VideoItem.create(title="video-3")
    missing_media = Media.create(
        video_item=unavailable_video, library=missing_lib, file_name="missing.mp4"
    )
    local_media = Media.create(
        video_item=playable_video, library=local_lib, file_name="local.mp4"
    )
    collection = VideoCollection.create(name="mixed-providers")
    for pos, video in enumerate((unavailable_video, playable_video, empty_video)):
        VideoCollectionItem.create(collection=collection, video_item=video, position=pos)

    def require(provider_key):
        if provider_key == "missing":
            raise ProviderUnavailableError(provider_key)
        assert provider_key == "local"
        return SimpleNamespace(playback_deliveries=("proxy",))

    monkeypatch.setattr(
        video_collection_service,
        "MEDIA_PROVIDER_REGISTRY",
        SimpleNamespace(require=require),
    )

    result = video_collection_service.list_collection_items(
        collection.id, include_play_url=True
    )

    assert result.total == 3
    assert [item.video.title for item in result.items] == ["video-1", "video-2", "video-3"]
    unavailable, playable, empty = result.items
    assert unavailable.play_url is None
    assert unavailable.video.can_play is False
    assert unavailable.first_media_id == missing_media.id
    assert unavailable.play_provider_key == "missing"

    assert playable.video.can_play is True
    assert playable.play_provider_key == "local"
    url = urlsplit(playable.play_url)
    assert url.path == f"/media/{local_media.id}/play/"
    assert parse_qs(url.query)["delivery"] == ["proxy"]

    assert empty.play_url is None
    assert empty.video.can_play is False
    assert empty.play_provider_key is None


def test_collection_items_prefer_first_valid_media_for_play_url(test_db, monkeypatch):
    library = MediaLibrary.create(
        name="collection-validity", provider_key="demo", provider_config={}
    )
    mixed_video = VideoItem.create(title="mixed")
    invalid_first = Media.create(
        video_item=mixed_video, library=library, file_name="bad.mp4", valid=False
    )
    valid_second = Media.create(
        video_item=mixed_video, library=library, file_name="good.mp4"
    )
    empty_video = VideoItem.create(title="empty")
    Media.create(
        video_item=empty_video, library=library, file_name="bad-only.mp4", valid=False
    )
    collection = VideoCollection.create(name="validity")
    VideoCollectionItem.create(collection=collection, video_item=mixed_video, position=0)
    VideoCollectionItem.create(collection=collection, video_item=empty_video, position=1)
    monkeypatch.setattr(
        video_collection_service,
        "MEDIA_PROVIDER_REGISTRY",
        SimpleNamespace(
            require=lambda _key: SimpleNamespace(playback_deliveries=("proxy",))
        ),
    )

    result = video_collection_service.list_collection_items(
        collection.id, include_play_url=True
    )

    assert invalid_first.id < valid_second.id
    mixed_item, empty_item = result.items
    assert mixed_item.first_media_id == valid_second.id
    assert mixed_item.play_provider_key == "demo"
    assert f"/media/{valid_second.id}/play/" in (mixed_item.play_url or "")
    assert mixed_item.video.can_play is True

    assert empty_item.first_media_id is None
    assert empty_item.play_url is None
    assert empty_item.play_provider_key is None
    assert empty_item.video.can_play is False


def test_list_and_get_collection_cover_follow_first_position_member(test_db):
    first_cover = Image.create(origin="collection-cover-first.jpg")
    later_cover = Image.create(origin="collection-cover-later.jpg")
    VideoCollection.create(name="空合集", description="")

    ordered = VideoCollection.create(name="系列 A", description="")
    v_first = VideoItem.create(title="第一集", cover_image=first_cover)
    v_later = VideoItem.create(title="第二集", cover_image=later_cover)
    # position 0 排在前面，封面取它而非 id 更小或后续带封面的成员。
    VideoCollectionItem.create(collection=ordered, video_item=v_later, position=0)
    VideoCollectionItem.create(collection=ordered, video_item=v_first, position=1)

    late_only = VideoCollection.create(name="封面在第二集", description="")
    VideoCollectionItem.create(
        collection=late_only, video_item=VideoItem.create(title="无封面"), position=0
    )
    VideoCollectionItem.create(
        collection=late_only,
        video_item=VideoItem.create(title="后置封面", cover_image=first_cover),
        position=1,
    )

    by_name = {r.name: r for r in video_collection_service.list_collections()}
    assert by_name["空合集"].item_count == 0
    assert by_name["空合集"].cover_image is None

    assert by_name["系列 A"].item_count == 2
    assert "collection-cover-later.jpg" in by_name["系列 A"].cover_image.origin
    assert (
        "collection-cover-later.jpg"
        in video_collection_service.get_collection(ordered.id).cover_image.origin
    )

    assert by_name["封面在第二集"].item_count == 2
    assert by_name["封面在第二集"].cover_image is None
    assert video_collection_service.get_collection(late_only.id).cover_image is None
