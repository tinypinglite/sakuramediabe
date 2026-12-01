from src.model import (
    Media,
    Movie,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)


def test_duplicate_media_groups_are_global_across_libraries_and_kind_specific(
    client, auth_headers, make_library
):
    local_library = make_library("duplicate-local", provider_key="local")
    cloud_library = make_library("duplicate-cloud", provider_key="cloud")
    movie = Movie.create(movie_number="DUP-001", title="duplicate jav")
    first_video = VideoItem.create(title="duplicate video one")
    second_video = VideoItem.create(title="duplicate video two")
    alpha = VideoCollection.create(name="duplicate alpha")
    beta = VideoCollection.create(name="duplicate beta")
    VideoCollectionItem.create(collection=beta, video_item=first_video)
    VideoCollectionItem.create(collection=alpha, video_item=first_video)
    shared_hash = "media-file-hash-v1:" + "a" * 40

    first_jav = Media.create(
        movie=movie, library=local_library, file_name="dup-jav-local.mp4", file_hash=shared_hash
    )
    second_jav = Media.create(
        movie=movie, library=cloud_library, file_name="dup-jav-cloud.mp4", file_hash=shared_hash
    )
    first_video_media = Media.create(
        video_item=first_video, library=local_library, file_name="dup-vid-local.mp4", file_hash=shared_hash
    )
    second_video_media = Media.create(
        video_item=second_video, library=cloud_library, file_name="dup-vid-cloud.mp4", file_hash=shared_hash
    )
    Media.create(movie=movie, library=local_library, file_name="missing-hash.mp4")

    jav_resp = client.get("/media/duplicates", params={"kind": "jav"}, headers=auth_headers)
    assert jav_resp.status_code == 200
    jav_body = jav_resp.json()
    assert jav_body["total"] == 1
    assert jav_body["items"][0]["kind"] == "jav" and jav_body["items"][0]["media_count"] == 2
    assert {item["id"] for item in jav_body["items"][0]["media_items"]} == {first_jav.id, second_jav.id}
    assert {item["library_name"] for item in jav_body["items"][0]["media_items"]} == {
        local_library.name,
        cloud_library.name,
    }

    video_resp = client.get("/media/duplicates", params={"kind": "video"}, headers=auth_headers)
    assert video_resp.status_code == 200
    video_body = video_resp.json()
    assert video_body["total"] == 1 and video_body["items"][0]["kind"] == "video"
    assert {item["id"] for item in video_body["items"][0]["media_items"]} == {
        first_video_media.id,
        second_video_media.id,
    }
    collections_by_video_id = {
        item["video_item_id"]: item["collections"]
        for item in video_body["items"][0]["media_items"]
    }
    assert collections_by_video_id[first_video.id] == [
        {"id": alpha.id, "name": alpha.name},
        {"id": beta.id, "name": beta.name},
    ]
    assert collections_by_video_id[second_video.id] == []
