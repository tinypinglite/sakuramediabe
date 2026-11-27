"""排行榜影片热度筛选与排序。"""

from src.model import Movie, RankingItem
from src.service.discovery import ranking_service
from src.service.discovery.ranking_service import (
    RankingBoardDefinition,
    RankingSourceDefinition,
)


def _login(client, username: str) -> dict[str, str]:
    response = client.post(
        "/auth/tokens",
        json={"username": username, "password": "password123"},
    )
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _register_board(monkeypatch) -> None:
    monkeypatch.setitem(
        ranking_service.RANKING_SOURCES,
        "test",
        RankingSourceDefinition(
            key="test",
            name="Test",
            boards=(RankingBoardDefinition(key="all", name="总榜"),),
        ),
    )


def _create_movie(number: str, rank: int, *, heat: int) -> Movie:
    movie = Movie.create(
        movie_number=number,
        title=number,
        heat=heat,
    )
    RankingItem.create(
        source_key="test",
        board_key="all",
        period="",
        rank=rank,
        movie=movie,
        movie_number=movie.movie_number,
    )
    return movie


def _item_numbers(body: dict) -> list[str]:
    return [item["movie_number"] for item in body["items"]]


def test_ranking_items_filter_and_sort_by_heat(client, account_user, monkeypatch):
    headers = _login(client, account_user.username)
    _register_board(monkeypatch)
    _create_movie("RANK-HIGH", 1, heat=8000)
    _create_movie("RANK-MIDDLE", 2, heat=3000)
    _create_movie("RANK-LOW", 3, heat=500)

    filtered = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"heat_min": 3000, "sort": "heat:desc"},
    )

    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2
    assert _item_numbers(filtered.json()) == ["RANK-HIGH", "RANK-MIDDLE"]

    sorted_by_heat = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"sort": "heat:asc"},
    )
    assert _item_numbers(sorted_by_heat.json()) == [
        "RANK-LOW",
        "RANK-MIDDLE",
        "RANK-HIGH",
    ]


def test_ranking_items_reject_invalid_heat_sort_and_range(
    client, account_user, monkeypatch
):
    headers = _login(client, account_user.username)
    _register_board(monkeypatch)

    invalid_sort = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"sort": "favorite_count:desc"},
    )
    assert invalid_sort.status_code == 422
    assert invalid_sort.json()["error"]["code"] == "invalid_ranking_filter"

    invalid_range = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"heat_min": 9, "heat_max": 8},
    )
    assert invalid_range.status_code == 422
    assert invalid_range.json()["error"]["code"] == "invalid_ranking_filter"


def test_ranking_items_sort_by_rank_asc_and_desc(client, account_user, monkeypatch):
    headers = _login(client, account_user.username)
    _register_board(monkeypatch)
    _create_movie("RANK-1", 1, heat=100)
    _create_movie("RANK-2", 2, heat=200)
    _create_movie("RANK-3", 3, heat=300)

    asc = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"sort": "rank:asc"},
    )
    desc = client.get(
        "/ranking-sources/test/boards/all/items",
        headers=headers,
        params={"sort": "rank:desc"},
    )

    assert asc.status_code == 200
    assert desc.status_code == 200
    assert _item_numbers(asc.json()) == ["RANK-1", "RANK-2", "RANK-3"]
    assert _item_numbers(desc.json()) == ["RANK-3", "RANK-2", "RANK-1"]
