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
    VideoItem,
)


def _create_point(media: Media, index: int) -> MediaPoint:
    image = Image.create(origin=f"point-filter-api-{index}.webp")
    thumbnail = MediaThumbnail.create(media=media, image=image, offset=index * 10)
    return MediaPoint.create(
        media=media,
        thumbnail=thumbnail,
        image=image,
        movie_number=media.movie_number,
        video_item_id=media.video_item_id,
        offset_seconds=index * 10,
    )


def test_media_points_filter_and_validation(client, auth_headers, make_library):
    library = make_library("point-filter-api-library")
    movie_a = Movie.create(movie_number="APIFILTER-001", title="Point A")
    movie_b = Movie.create(movie_number="APIFILTER-002", title="Point B")
    video = VideoItem.create(title="海边日落")
    member = _create_point(Media.create(movie=movie_a, library=library, file_name="a.mp4"), 1)
    outsider = _create_point(Media.create(movie=movie_b, library=library, file_name="b.mp4"), 2)
    video_point = _create_point(Media.create(video_item=video, library=library, file_name="v.mp4"), 3)
    collection = MomentCollection.create(name="API 过滤合集", description="")
    MomentCollectionItem.create(collection=collection, point=member, position=0)

    by_keyword = client.get(
        "/media-points", params={"kind": "all", "keyword": "日落"}, headers=auth_headers
    )
    assert by_keyword.status_code == 200
    assert [item["point_id"] for item in by_keyword.json()["items"]] == [video_point.id]

    excluded = client.get(
        "/media-points",
        params={"kind": "jav", "exclude_collection_id": collection.id},
        headers=auth_headers,
    )
    assert excluded.status_code == 200
    assert [item["point_id"] for item in excluded.json()["items"]] == [outsider.id]

    collected = client.get(
        "/media-points",
        params={"kind": "jav", "in_collection": "true"},
        headers=auth_headers,
    )
    assert collected.status_code == 200
    assert [item["point_id"] for item in collected.json()["items"]] == [member.id]

    uncollected = client.get(
        "/media-points",
        params={"kind": "jav", "in_collection": "false"},
        headers=auth_headers,
    )
    assert uncollected.status_code == 200
    assert [item["point_id"] for item in uncollected.json()["items"]] == [outsider.id]

    invalid_in_collection = client.get(
        "/media-points",
        params={"in_collection": "invalid"},
        headers=auth_headers,
    )
    assert invalid_in_collection.status_code == 422

    for params in ({"keyword": "x" * 200}, {"page_size": 101}):
        invalid = client.get("/media-points", params=params, headers=auth_headers)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "invalid_media_point_filter"


def test_media_clips_filter_and_validation(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    library = make_library("clip-filter-api-library")

    def _clip(index: int, movie_number: str, title: str) -> MediaClip:
        movie = Movie.create(movie_number=movie_number, title=title)
        media = Media.create(movie=movie, library=library, file_name=f"clip-{index}.mp4")
        relative_path = f"{movie_number}/{index}.mp4"
        clip_path = tmp_path / relative_path
        clip_path.parent.mkdir(parents=True, exist_ok=True)
        clip_path.write_bytes(b"valid clip")
        return MediaClip.create(
            media=media,
            movie_number=movie_number,
            start_offset_seconds=index * 10,
            end_offset_seconds=index * 10 + 10,
            title=title,
            file_path=relative_path,
            file_size_bytes=10,
            duration_seconds=10,
        )

    member = _clip(1, "APICLIPFILTER-001", "雨夜天台")
    outsider = _clip(2, "APICLIPFILTER-002", "晴天")
    collection = ClipCollection.create(name="API 切片过滤合集", description="")
    ClipCollectionItem.create(collection=collection, clip=member, position=0)

    by_title = client.get("/media-clips", params={"keyword": "天台"}, headers=auth_headers)
    assert by_title.status_code == 200
    assert [item["clip_id"] for item in by_title.json()["items"]] == [member.id]

    excluded = client.get(
        "/media-clips",
        params={"exclude_collection_id": collection.id},
        headers=auth_headers,
    )
    assert excluded.status_code == 200
    assert [item["clip_id"] for item in excluded.json()["items"]] == [outsider.id]

    collected = client.get(
        "/media-clips",
        params={"in_collection": "true"},
        headers=auth_headers,
    )
    assert collected.status_code == 200
    assert [item["clip_id"] for item in collected.json()["items"]] == [member.id]

    uncollected = client.get(
        "/media-clips",
        params={"in_collection": "false"},
        headers=auth_headers,
    )
    assert uncollected.status_code == 200
    assert [item["clip_id"] for item in uncollected.json()["items"]] == [outsider.id]

    invalid_in_collection = client.get(
        "/media-clips",
        params={"in_collection": "invalid"},
        headers=auth_headers,
    )
    assert invalid_in_collection.status_code == 422

    invalid = client.get("/media-clips", params={"page_size": 101}, headers=auth_headers)
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_media_clip_filter"
