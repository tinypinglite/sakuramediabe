import pytest

from src.model import Media, Movie, MovieTag, Tag, VideoItem


def test_groups_by_jav_movie_across_libraries_without_hash_requirement(
    client, auth_headers, make_library
):
    local = make_library("local", provider_key="local")
    cloud = make_library("cloud", provider_key="cloud115")
    movie = Movie.create(movie_number="MULTI-001", title="Two versions")
    first = Media.create(
        movie=movie,
        library=local,
        file_name="4k.mp4",
        file_hash="a",
        resolution="2160p",
        duration_seconds=7200,
        file_size_bytes=123456,
    )
    second = Media.create(movie=movie, library=cloud, file_name="hd.mp4", file_hash="b")
    third = Media.create(movie=movie, library=local, file_name="missing.mp4", valid=False)
    Media.create(movie=Movie.create(movie_number="SINGLE-001", title="Single"), library=local, file_hash="a")
    Movie.create(movie_number="EMPTY-001", title="Empty")
    video = VideoItem.create(title="Non JAV")
    Media.create(video_item=video, library=local)
    Media.create(video_item=video, library=cloud)

    response = client.get("/media/multi-version-movies", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    group = body["items"][0]
    assert group["movie_number"] == movie.movie_number
    assert group["media_count"] == 3 and group["is_processed"] is False
    assert [item["id"] for item in group["media_items"]] == [first.id, second.id, third.id]
    assert {item["library_name"] for item in group["media_items"]} == {"local", "cloud"}
    assert group["media_items"][0]["resolution"] == "2160p"
    assert group["media_items"][0]["duration_seconds"] == 7200
    assert group["media_items"][0]["file_size_bytes"] == 123456
    assert group["media_items"][0]["title"] == "Two versions"
    assert group["media_items"][2]["valid"] is False


def test_requires_authentication(client):
    assert client.get("/media/multi-version-movies").status_code == 401
    assert (
        client.put("/media/multi-version-movies/MULTI-001/processed", json={"media_ids": [1, 2]}).status_code
        == 401
    )
    assert client.delete("/media/multi-version-movies/MULTI-001/processed").status_code == 401


@pytest.mark.parametrize(
    "params",
    [
        {"page": 0},
        {"page_size": 0},
        {"include_vr": "invalid"},
        {"include_fc2": "invalid"},
        {"include_processed": "invalid"},
    ],
)
def test_rejects_invalid_pagination(client, auth_headers, params):
    response = client.get("/media/multi-version-movies", params=params, headers=auth_headers)
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("include_vr", "include_fc2"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_optional_vr_and_fc2_filters(
    client, auth_headers, make_library, include_vr, include_fc2
):
    library = make_library("local", provider_key="local")
    vr_tag = Tag.create(name="Vr")
    other_tag = Tag.create(name="VR体验")
    fixtures = [
        ("REGULAR-001", False, False),
        ("NUMBER-vr-001", True, False),
        ("TAGGED-001", True, False),
        ("FC2-001", False, True),
        ("fc2-002", True, True),
    ]
    for number, _vr, _fc2 in fixtures:
        movie = Movie.create(movie_number=number, title=number)
        if number in ("TAGGED-001", "fc2-002"):
            MovieTag.create(movie=movie, tag=vr_tag)
        MovieTag.create(movie=movie, tag=other_tag)
        for _ in range(2):
            Media.create(movie=movie, library=library)
    expected = {
        number
        for number, vr, fc2 in fixtures
        if (include_vr or not vr) and (include_fc2 or not fc2)
    }
    actual = set()
    for page in range(1, len(expected) + 1):
        response = client.get(
            "/media/multi-version-movies",
            headers=auth_headers,
            params={"include_vr": include_vr, "include_fc2": include_fc2, "page": page, "page_size": 1},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == len(expected) and len(body["items"]) == 1
        actual.add(body["items"][0]["movie_number"])
    assert actual == expected


def test_processed_lifecycle_and_membership_changes(client, auth_headers, make_library):
    library = make_library("local", provider_key="local")
    movie = Movie.create(movie_number="PROCESSED-001", title="Processed")
    first = Media.create(movie=movie, library=library, file_name="first.mp4")
    second = Media.create(movie=movie, library=library, file_name="second.mp4")
    path = f"/media/multi-version-movies/{movie.movie_number}/processed"

    assert client.put(path, headers=auth_headers, json={"media_ids": [second.id, first.id]}).status_code == 204
    assert client.get("/media/multi-version-movies", headers=auth_headers).json()["total"] == 0
    processed = client.get(
        "/media/multi-version-movies", headers=auth_headers, params={"include_processed": True}
    ).json()
    assert processed["total"] == 1 and processed["items"][0]["is_processed"] is True

    # 成员变更后自动失效。
    third = Media.create(movie=movie, library=library, file_name="third.mp4")
    assert client.get("/media/multi-version-movies", headers=auth_headers).json()["total"] == 1

    assert (
        client.put(path, headers=auth_headers, json={"media_ids": [third.id, first.id, second.id]}).status_code
        == 204
    )
    assert client.delete(path, headers=auth_headers).status_code == 204
    assert client.delete(path, headers=auth_headers).status_code == 204
    assert client.get("/media/multi-version-movies", headers=auth_headers).json()["total"] == 1


def test_processed_filter_applies_before_pagination(client, auth_headers, make_library):
    library = make_library("local", provider_key="local")
    movies = [Movie.create(movie_number=f"PAGE-{i:03d}", title=str(i)) for i in range(3)]
    for movie in movies:
        Media.create(movie=movie, library=library, file_name=f"{movie.id}-a.mp4")
        Media.create(movie=movie, library=library, file_name=f"{movie.id}-b.mp4")
    processed_movie = movies[1]
    processed_ids = [
        media.id
        for media in Media.select(Media.id)
        .where(Media.movie == processed_movie.movie_number)
        .order_by(Media.id)
    ]
    assert (
        client.put(
            f"/media/multi-version-movies/{processed_movie.movie_number}/processed",
            headers=auth_headers,
            json={"media_ids": processed_ids},
        ).status_code
        == 204
    )

    pending = client.get("/media/multi-version-movies", headers=auth_headers, params={"page_size": 1}).json()
    all_groups = client.get(
        "/media/multi-version-movies",
        headers=auth_headers,
        params={"page_size": 1, "include_processed": True},
    ).json()
    assert pending["total"] == 2 and pending["items"][0]["is_processed"] is False
    assert all_groups["total"] == 3 and len(all_groups["items"]) == 1


def test_processed_mark_rejects_stale_invalid_or_single_groups(
    client, auth_headers, make_library
):
    library = make_library("local", provider_key="local")
    movie = Movie.create(movie_number="CONFLICT-001", title="Conflict")
    first = Media.create(movie=movie, library=library)
    second = Media.create(movie=movie, library=library)
    single = Movie.create(movie_number="SINGLE-002", title="Single")
    only = Media.create(movie=single, library=library)

    stale = client.put(
        f"/media/multi-version-movies/{movie.movie_number}/processed",
        headers=auth_headers,
        json={"media_ids": [first.id, second.id + 999]},
    )
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "multi_version_changed"

    for bad_ids in ([first.id, first.id], [first.id]):
        assert (
            client.put(
                f"/media/multi-version-movies/{movie.movie_number}/processed",
                headers=auth_headers,
                json={"media_ids": bad_ids},
            ).status_code
            == 422
        )
    assert (
        client.put(
            f"/media/multi-version-movies/{single.movie_number}/processed",
            headers=auth_headers,
            json={"media_ids": [only.id, only.id + 1]},
        ).status_code
        == 409
    )
    assert (
        client.put(
            "/media/multi-version-movies/MISSING-001/processed",
            headers=auth_headers,
            json={"media_ids": [first.id, second.id]},
        ).status_code
        == 404
    )
