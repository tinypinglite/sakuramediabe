"""排行榜影片热度筛选与排序。"""

from src.model import Movie, RankingItem
from src.service.discovery import ranking_service
from src.service.discovery.ranking_service import (
    RankingBoardDefinition,
    RankingSourceDefinition,
)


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
    movie = Movie.create(movie_number=number, title=number, heat=heat)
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


def test_ranking_items_filter_sort_and_validation(client, auth_headers, monkeypatch):
    _register_board(monkeypatch)
    _create_movie("RANK-HIGH", 1, heat=8000)
    _create_movie("RANK-MIDDLE", 2, heat=3000)
    _create_movie("RANK-LOW", 3, heat=500)
    endpoint = "/ranking-sources/test/boards/all/items"

    filtered = client.get(
        endpoint, headers=auth_headers, params={"heat_min": 3000, "sort": "heat:desc"}
    )
    assert filtered.status_code == 200 and filtered.json()["total"] == 2
    assert _item_numbers(filtered.json()) == ["RANK-HIGH", "RANK-MIDDLE"]

    for sort, expected in (
        ("heat:asc", ["RANK-LOW", "RANK-MIDDLE", "RANK-HIGH"]),
        ("rank:asc", ["RANK-HIGH", "RANK-MIDDLE", "RANK-LOW"]),
        ("rank:desc", ["RANK-LOW", "RANK-MIDDLE", "RANK-HIGH"]),
    ):
        resp = client.get(endpoint, headers=auth_headers, params={"sort": sort})
        assert resp.status_code == 200 and _item_numbers(resp.json()) == expected

    for bad_params in ({"sort": "favorite_count:desc"}, {"heat_min": 9, "heat_max": 8}):
        invalid = client.get(endpoint, headers=auth_headers, params=bad_params)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "invalid_ranking_filter"
