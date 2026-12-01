from src.model import Media, Movie, MovieRating, MovieTag, RatingDimension, Tag


def _create_movie(movie_number: str, **fields) -> Movie:
    return Movie.create(movie_number=movie_number, title=f"title-{movie_number}", **fields)


def _create_dimension(
    client, headers, name: str, *, weight: float = 1.0, max_value: int | None = None
) -> dict:
    payload = {"name": name, "weight": weight}
    if max_value is not None:
        payload["max_value"] = max_value
    response = client.post("/movie-rating-dimensions", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _save_rating(client, headers, movie_number: str, values: dict[int, int]):
    return client.put(
        f"/movies/{movie_number}/rating", headers=headers, json={"values": values}
    )


def test_rating_dimension_crud_and_scale_lock(client, auth_headers):
    looks = _create_dimension(client, auth_headers, "颜值")
    ten = _create_dimension(client, auth_headers, "十分制", max_value=10)
    assert (looks["min_value"], looks["max_value"], looks["weight"], looks["has_scores"]) == (
        1, 5, 1.0, False
    )
    assert (ten["min_value"], ten["max_value"]) == (1, 10)
    assert [item["name"] for item in client.get("/movie-rating-dimensions", headers=auth_headers).json()] == [
        "颜值", "十分制"
    ]

    duplicate = client.post("/movie-rating-dimensions", headers=auth_headers, json={"name": "颜值"})
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "rating_dimension_exists"
    assert client.post("/movie-rating-dimensions", headers=auth_headers, json={"name": "   "}).status_code == 422
    assert (
        client.post(
            "/movie-rating-dimensions", headers=auth_headers, json={"name": "非法", "max_value": 7}
        ).status_code
        == 422
    )

    _create_movie("RT-LOCK")
    assert _save_rating(client, auth_headers, "RT-LOCK", {ten["id"]: 10}).status_code == 200
    assert (
        _save_rating(client, auth_headers, "RT-LOCK", {ten["id"]: 11}).json()["error"]["code"]
        == "rating_value_out_of_range"
    )
    assert client.get("/movie-rating-dimensions", headers=auth_headers).json()[1]["has_scores"] is True

    locked = client.put(
        f"/movie-rating-dimensions/{ten['id']}",
        headers=auth_headers,
        json={"name": "十分制", "max_value": 100},
    )
    assert locked.status_code == 409 and locked.json()["error"]["code"] == "rating_dimension_scale_locked"

    renamed = client.put(
        f"/movie-rating-dimensions/{ten['id']}",
        headers=auth_headers,
        json={"name": "改名后", "max_value": 10},
    )
    assert renamed.status_code == 200 and renamed.json()["has_scores"] is True

    # 清除该维度最后一条评分后解锁满分变更。
    assert client.delete("/movies/RT-LOCK/rating", headers=auth_headers).status_code == 204
    unlocked = client.put(
        f"/movie-rating-dimensions/{ten['id']}",
        headers=auth_headers,
        json={"name": "改名后", "max_value": 100},
    )
    assert unlocked.status_code == 200
    assert unlocked.json()["max_value"] == 100 and unlocked.json()["has_scores"] is False

    assert client.delete(f"/movie-rating-dimensions/{looks['id']}", headers=auth_headers).status_code == 204
    assert len(client.get("/movie-rating-dimensions", headers=auth_headers).json()) == 1


def test_movie_rating_scoring_partial_mixed_scale_and_half_up(client, auth_headers):
    _create_movie("RT-001")
    five = _create_dimension(client, auth_headers, "五分")
    ten = _create_dimension(client, auth_headers, "十分", max_value=10)
    hundred = _create_dimension(client, auth_headers, "百分", max_value=100)

    mixed = _save_rating(
        client, auth_headers, "RT-001", {five["id"]: 5, ten["id"]: 5, hundred["id"]: 100}
    )
    assert mixed.status_code == 200
    assert mixed.json()["rated"] is True and mixed.json()["total_score"] == 4.3
    assert [item["dimension_id"] for item in mixed.json()["values"]] == [
        five["id"], ten["id"], hundred["id"]
    ]

    # 部分维度打分 + half-up 四舍五入验证。
    partial = _save_rating(client, auth_headers, "RT-001", {five["id"]: 4})
    assert partial.status_code == 200 and partial.json()["total_score"] == 4.0
    assert _save_rating(client, auth_headers, "RT-404", {five["id"]: 3}).status_code == 404

    _create_movie("RT-ROUND")
    dims = [_create_dimension(client, auth_headers, f"维度{i}") for i in range(4)]
    rounded = _save_rating(
        client,
        auth_headers,
        "RT-ROUND",
        {dim["id"]: val for dim, val in zip(dims, (4, 3, 3, 3))},
    )
    # (4+3+3+3)/4 = 3.25，取 3.3。
    assert rounded.status_code == 200 and rounded.json()["total_score"] == 3.3

    assert client.delete("/movies/RT-001/rating", headers=auth_headers).status_code == 204
    assert client.get("/movies/RT-001/rating", headers=auth_headers).json()["rated"] is False


def test_movie_rating_weight_recalc_and_dimension_deletion(client, auth_headers):
    _create_movie("RT-002")
    looks = _create_dimension(client, auth_headers, "颜值", weight=3.0)
    plot = _create_dimension(client, auth_headers, "剧情", weight=1.0)

    response = _save_rating(client, auth_headers, "RT-002", {looks["id"]: 5, plot["id"]: 1})
    assert response.status_code == 200 and response.json()["total_score"] == 4.0

    # 改名保留权重；改权重重算总分。
    renamed = client.put(
        f"/movie-rating-dimensions/{looks['id']}", headers=auth_headers, json={"name": "颜值2"}
    )
    assert renamed.status_code == 200 and renamed.json()["weight"] == 3.0
    assert client.get("/movies/RT-002/rating", headers=auth_headers).json()["total_score"] == 4.0

    reweighted = client.put(
        f"/movie-rating-dimensions/{looks['id']}",
        headers=auth_headers,
        json={"name": "颜值2", "weight": 1.0},
    )
    assert reweighted.status_code == 200
    assert client.get("/movies/RT-002/rating", headers=auth_headers).json()["total_score"] == 3.0

    assert client.delete(f"/movie-rating-dimensions/{looks['id']}", headers=auth_headers).status_code == 204
    rating = client.get("/movies/RT-002/rating", headers=auth_headers).json()
    assert rating["total_score"] == 1.0
    assert [item["dimension_id"] for item in rating["values"]] == [plot["id"]]

    assert client.delete(f"/movie-rating-dimensions/{plot['id']}", headers=auth_headers).status_code == 204
    assert MovieRating.select().count() == 0
    assert client.get("/movies/RT-002/rating", headers=auth_headers).json()["rated"] is False


def test_movie_list_rated_filters_sorting_and_tag_list_base_shape(
    client, auth_headers, make_library
):
    m_sub = _create_movie("RT-101", is_subscribed=True)
    m_play = _create_movie("RT-102", is_subscribed=False)
    _create_movie("RT-103")
    m_col = _create_movie("RT-104", is_subscribed=True, is_collection=True)
    library = make_library("rating-filter-library", provider_key="test")
    Media.create(movie=m_play, library=library, file_name="playable.mp4", valid=True)

    looks = _create_dimension(client, auth_headers, "颜值")
    plot = _create_dimension(client, auth_headers, "剧情")
    assert _save_rating(client, auth_headers, m_sub.movie_number, {looks["id"]: 5}).status_code == 200
    assert (
        _save_rating(client, auth_headers, m_play.movie_number, {looks["id"]: 4, plot["id"]: 2}).status_code
        == 200
    )
    assert _save_rating(client, auth_headers, m_col.movie_number, {looks["id"]: 2}).status_code == 200

    rated = client.get("/movies?rated=true&sort=my_score:desc", headers=auth_headers)
    assert rated.status_code == 200 and rated.json()["total"] == 3
    assert [item["movie_number"] for item in rated.json()["items"]] == [
        "RT-101", "RT-102", "RT-104"
    ]
    assert rated.json()["items"][0]["my_rating_values"] == {str(looks["id"]): 5}
    assert rated.json()["items"][1]["my_rating_values"] == {
        str(looks["id"]): 4,
        str(plot["id"]): 2,
    }

    by_dim = client.get(
        f"/movies?rated=true&sort=dimension_{plot['id']}:desc", headers=auth_headers
    )
    assert by_dim.json()["items"][0]["movie_number"] == "RT-102"

    # 普通列表不含明细打分，但支持按总分排序（未评分 NULLS LAST）。
    all_movies = client.get("/movies?sort=my_score:desc", headers=auth_headers).json()["items"]
    assert all_movies[-1]["movie_number"] == "RT-103"
    assert all(item["my_rating_values"] == {} for item in all_movies)

    # 组合状态与单体筛选。
    assert [
        item["movie_number"]
        for item in client.get(
            "/movies",
            headers=auth_headers,
            params={"rated": True, "status": "subscribed", "collection_type": "single"},
        ).json()["items"]
    ] == ["RT-101"]
    assert [
        item["movie_number"]
        for item in client.get(
            "/movies",
            headers=auth_headers,
            params={"rated": True, "status": "playable"},
        ).json()["items"]
    ] == ["RT-102"]

    bad_sort = client.get("/movies?sort=dimension_999999:desc", headers=auth_headers)
    assert bad_sort.status_code == 422 and bad_sort.json()["error"]["code"] == "invalid_movie_filter"
    assert RatingDimension.select().count() == 2

    # /tags/{id}/movies 返回基础影片列表结构，不附带个人评分字段。
    tag = Tag.create(name="tag")
    MovieTag.create(movie=m_sub, tag=tag)
    tag_item = client.get(f"/tags/{tag.id}/movies", headers=auth_headers).json()["items"][0]
    assert tag_item["movie_number"] == "RT-101"
    assert "my_score" not in tag_item and "my_rating_values" not in tag_item
