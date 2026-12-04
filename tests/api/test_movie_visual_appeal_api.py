"""影片视觉吸引力分（cover_appeal_score / media_appeal_score）列表筛选、排序与智能列表回归。"""

from __future__ import annotations

from src.model import Movie, MovieTag, Tag


def _numbers(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["movie_number"] for item in response.json()["items"]]


def test_movies_visual_appeal_filter_sort_and_serialization(client, auth_headers):
    tag = Tag.create(name="appeal-tag")
    high = Movie.create(
        movie_number="APP-HIGH",
        title="high",
        cover_appeal_score=91.5,
        media_appeal_score=84.2,
    )
    mid = Movie.create(
        movie_number="APP-MID",
        title="mid",
        cover_appeal_score=65.0,
        media_appeal_score=93.8,
    )
    low = Movie.create(
        movie_number="APP-LOW",
        title="low",
        cover_appeal_score=22.4,
        media_appeal_score=None,
    )
    unscored = Movie.create(
        movie_number="APP-NONE",
        title="none",
        cover_appeal_score=None,
        media_appeal_score=None,
    )
    MovieTag.create(movie=high, tag=tag)
    MovieTag.create(movie=mid, tag=tag)
    MovieTag.create(movie=low, tag=tag)
    MovieTag.create(movie=unscored, tag=tag)

    # 降序与升序均保持 NULLS LAST，且卡片正确序列化两个浮点字段。
    desc_resp = client.get(
        "/movies", headers=auth_headers, params={"sort": "cover_appeal_score:desc"}
    )
    assert _numbers(desc_resp) == ["APP-HIGH", "APP-MID", "APP-LOW", "APP-NONE"]
    items_by_num = {item["movie_number"]: item for item in desc_resp.json()["items"]}
    assert items_by_num["APP-HIGH"]["cover_appeal_score"] == 91.5
    assert items_by_num["APP-HIGH"]["media_appeal_score"] == 84.2
    assert items_by_num["APP-NONE"]["cover_appeal_score"] is None
    assert items_by_num["APP-NONE"]["media_appeal_score"] is None

    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"sort": "cover_appeal_score:asc"})
    ) == ["APP-LOW", "APP-MID", "APP-HIGH", "APP-NONE"]
    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"sort": "media_appeal_score:desc"})
    ) == ["APP-MID", "APP-HIGH", "APP-NONE", "APP-LOW"]

    # 区间筛选自然排除 NULL。
    assert _numbers(
        client.get(
            "/movies",
            headers=auth_headers,
            params={
                "cover_appeal_min": 60,
                "cover_appeal_max": 95,
                "sort": "cover_appeal_score:desc",
            },
        )
    ) == ["APP-HIGH", "APP-MID"]
    assert _numbers(
        client.get(
            "/movies",
            headers=auth_headers,
            params={"media_appeal_min": 90, "sort": "media_appeal_score:desc"},
        )
    ) == ["APP-MID"]

    # 标签影片列表同样支持两个区间筛选与排序。
    assert _numbers(
        client.get(
            f"/tags/{tag.id}/movies",
            headers=auth_headers,
            params={"cover_appeal_min": 60, "sort": "media_appeal_score:desc"},
        )
    ) == ["APP-MID", "APP-HIGH"]

    # min > max 返回 422。
    bad = client.get(
        "/movies",
        headers=auth_headers,
        params={"cover_appeal_min": 80, "cover_appeal_max": 50},
    )
    assert bad.status_code == 422


def test_smart_playlist_supports_visual_appeal_filters_and_sort(client, auth_headers):
    Movie.create(
        movie_number="SP-001",
        title="sp1",
        cover_appeal_score=88.0,
        media_appeal_score=72.5,
    )
    Movie.create(
        movie_number="SP-002",
        title="sp2",
        cover_appeal_score=81.0,
        media_appeal_score=95.0,
    )
    Movie.create(
        movie_number="SP-003",
        title="sp3",
        cover_appeal_score=40.0,
        media_appeal_score=99.0,
    )

    create_resp = client.post(
        "/playlists",
        headers=auth_headers,
        json={
            "name": "高颜值正片精选",
            "kind": "smart",
            "filter": {
                "cover_appeal_min": 80.0,
                "media_appeal_min": 70.0,
                "sort": "media_appeal_score:desc",
            },
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    playlist_id = create_resp.json()["id"]
    assert create_resp.json()["movie_count"] == 2

    movies_resp = client.get(f"/playlists/{playlist_id}/movies", headers=auth_headers)
    assert _numbers(movies_resp) == ["SP-002", "SP-001"]
