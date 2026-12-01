from src.model import (
    Media,
    Movie,
    VideoCollection,
    VideoCollectionItem,
    VideoItem,
)


def test_media_list_returns_video_collections(client, auth_headers, make_library):
    library = make_library("media-list-collections", provider_key="test")
    movie = Movie.create(movie_number="COLLECTION-JAV-001", title="Collection JAV")
    video = VideoItem.create(title="Collection video")
    alpha = VideoCollection.create(name="alpha collection")
    beta = VideoCollection.create(name="beta collection")
    VideoCollectionItem.create(collection=beta, video_item=video)
    VideoCollectionItem.create(collection=alpha, video_item=video)
    jav_media = Media.create(movie=movie, library=library, file_name="collection-jav.mp4")
    video_media = Media.create(video_item=video, library=library, file_name="collection-video.mp4")

    video_resp = client.get("/media", params={"kind": "video"}, headers=auth_headers)
    assert video_resp.status_code == 200 and video_resp.json()["total"] == 1
    item = video_resp.json()["items"][0]
    assert item["id"] == video_media.id
    assert item["collections"] == [
        {"id": alpha.id, "name": alpha.name},
        {"id": beta.id, "name": beta.name},
    ]

    jav_resp = client.get("/media", params={"kind": "jav"}, headers=auth_headers)
    assert jav_resp.status_code == 200
    jav_item = jav_resp.json()["items"][0]
    assert jav_item["id"] == jav_media.id and jav_item["collections"] == []


def test_media_list_search_is_filename_only_case_insensitive_and_combinable(
    client, auth_headers, make_library
):
    jav_library = make_library("search-jav-library", provider_key="test")
    video_library = make_library("search-video-library", provider_key="test")
    movie = Movie.create(movie_number="FILENAME-ONLY-001", title="Title Needle")
    video = VideoItem.create(title="Title Needle Video")
    jav_media = Media.create(
        movie=movie, library=jav_library, file_name="Search.Mixed.Case-001.MKV"
    )
    video_media = Media.create(
        video_item=video, library=video_library, file_name="search.mixed.case-002.mp4"
    )
    Media.create(movie=movie, library=jav_library, file_name="unrelated.mp4")

    across = client.get(
        "/media",
        params={"search": "  SEARCH.MIXED.CASE  ", "page_size": 1},
        headers=auth_headers,
    )
    assert across.status_code == 200
    assert across.json()["total"] == 2 and len(across.json()["items"]) == 1
    assert across.json()["items"][0]["id"] in {jav_media.id, video_media.id}

    # 仅匹配文件名，不匹配番号或标题。
    assert (
        client.get("/media", params={"search": "FILENAME-ONLY"}, headers=auth_headers).json()["items"]
        == []
    )
    assert [
        item["id"]
        for item in client.get(
            "/media",
            params={"search": "SEARCH.MIXED.CASE", "library_id": jav_library.id},
            headers=auth_headers,
        ).json()["items"]
    ] == [jav_media.id]
    assert [
        item["id"]
        for item in client.get(
            "/media",
            params={"search": "SEARCH.MIXED.CASE", "kind": "video"},
            headers=auth_headers,
        ).json()["items"]
    ] == [video_media.id]
    assert (
        client.get("/media", params={"search": "   "}, headers=auth_headers).json()["total"] == 3
    )


def test_media_list_exposes_and_filters_thumbnail_terminal_state(
    client, auth_headers, make_library
):
    library = make_library("thumbnail-api-library", provider_key="test")
    terminal_movie = Movie.create(movie_number="THAPI-001", title="terminal")
    pending_movie = Movie.create(movie_number="THAPI-002", title="pending")
    terminal_media = Media.create(
        movie=terminal_movie,
        library=library,
        file_name="terminal.mp4",
        thumbnail_generation_state=Media.THUMBNAIL_STATE_TERMINAL,
        thumbnail_last_error_code="video_file_missing",
    )
    Media.create(movie=pending_movie, library=library, file_name="pending.mp4")

    response = client.get(
        "/media",
        params={"thumbnail_generation_state": "terminal"},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == terminal_media.id
    assert body["items"][0]["thumbnail_generation_state"] == "terminal"
    assert body["items"][0]["thumbnail_last_error_code"] == "video_file_missing"
