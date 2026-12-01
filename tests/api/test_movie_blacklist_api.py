from src.model import Movie
from src.plugins.context import MovieApi

BLACKLIST_PATH = "/movies/blacklist"


def _create_movie(movie_number: str, *, is_subscribed: bool = False) -> Movie:
    return Movie.create(
        movie_number=movie_number,
        title=f"title-{movie_number}",
        is_subscribed=is_subscribed,
    )


def test_plugin_blacklist_hides_movie_and_manual_unblock_wins(client, auth_headers):
    movie = _create_movie("FILTER-001")
    api = MovieApi("filter_plugin")
    assert api.patch(movie.id, {"is_blacklisted": True}, expected_revision=0)
    assert client.get("/movies", headers=auth_headers).json()["items"] == []

    response = client.request(
        "DELETE", BLACKLIST_PATH, headers=auth_headers, json={"movie_numbers": [movie.movie_number]}
    )
    assert response.status_code == 204
    snapshot = api.get(movie.id)
    assert snapshot.owners["is_blacklisted"] == "host:manual"
    assert not api.patch(movie.id, {"is_blacklisted": True}, snapshot.revision)
    assert [
        item["movie_number"] for item in client.get("/movies", headers=auth_headers).json()["items"]
    ] == [movie.movie_number]


def test_batch_blacklist_hides_reverses_and_validates(client, auth_headers):
    first = _create_movie("BL-001")
    second = _create_movie("BL-002")
    subscribed = _create_movie("BL-003", is_subscribed=True)

    # 含已订阅影片时原子拒绝，不做部分更新。
    conflict = client.put(
        BLACKLIST_PATH,
        headers=auth_headers,
        json={"movie_numbers": [first.movie_number, subscribed.movie_number]},
    )
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "movie_is_subscribed"
    assert Movie.get_by_id(first.id).is_blacklisted is False and Movie.get_by_id(first.id).mutation_revision == 0

    assert (
        client.put(
            BLACKLIST_PATH,
            headers=auth_headers,
            json={"movie_numbers": [first.movie_number, second.movie_number]},
        ).status_code
        == 204
    )
    assert Movie.get_by_id(first.id).is_blacklisted is True
    assert Movie.get_by_id(first.id).field_owners == {"is_blacklisted": "host:manual"}
    assert Movie.get_by_id(first.id).mutation_revision == 1
    assert {
        item["movie_number"]
        for item in client.get("/movies?blacklisted=true", headers=auth_headers).json()["items"]
    } == {"BL-001", "BL-002"}

    assert (
        client.request(
            "DELETE",
            BLACKLIST_PATH,
            headers=auth_headers,
            json={"movie_numbers": [first.movie_number, second.movie_number]},
        ).status_code
        == 204
    )
    assert Movie.get_by_id(first.id).is_blacklisted is False
    assert Movie.get_by_id(first.id).mutation_revision == 2

    # 超过 1000 条拒绝。
    too_many = client.put(
        BLACKLIST_PATH,
        headers=auth_headers,
        json={"movie_numbers": [f"BL-{index}" for index in range(1001)]},
    )
    assert too_many.status_code == 422


def test_subscribing_and_search_include_blacklisted(client, auth_headers):
    normal = _create_movie("SRCH-001")
    blacklisted = Movie.create(movie_number="SRCH-002", title="SRCH-002", is_blacklisted=True)

    assert [
        item["movie_number"]
        for item in client.get("/movies?query=SRCH", headers=auth_headers).json()["items"]
    ] == [normal.movie_number]

    included = {
        item["movie_number"]: item["is_blacklisted"]
        for item in client.get(
            "/movies?query=SRCH&include_blacklisted=true", headers=auth_headers
        ).json()["items"]
    }
    assert included == {normal.movie_number: False, blacklisted.movie_number: True}

    only_bl = client.get(
        "/movies?query=SRCH&blacklisted=true&include_blacklisted=true", headers=auth_headers
    )
    assert [item["movie_number"] for item in only_bl.json()["items"]] == [blacklisted.movie_number]

    # 单条订阅黑名单影片自动解除拉黑。
    assert (
        client.put(f"/movies/{blacklisted.movie_number}/subscription", headers=auth_headers).status_code
        == 204
    )
    fresh = Movie.get_by_id(blacklisted.id)
    assert fresh.is_subscribed is True and fresh.is_blacklisted is False
    assert fresh.field_owners == {"is_blacklisted": "host:manual"}
