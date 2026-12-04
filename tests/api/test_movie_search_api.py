"""本地目录搜索：影片列表 query 参数的行为回归。"""

from datetime import datetime

import pytest

from src.model import Actor, Media, Movie, MovieActor, MovieSeries, MovieTag, Tag


def _create_movie(
    movie_number: str, title: str, *, release_date: datetime | None = None
) -> Movie:
    return Movie.create(movie_number=movie_number, title=title, release_date=release_date)


def _search(client, headers, **params) -> dict:
    response = client.get("/movies", headers=headers, params=params)
    assert response.status_code == 200
    return response.json()


def _item_ids(body: dict) -> list[int]:
    return [item["id"] for item in body["items"]]


@pytest.fixture()
def search_movies(test_db):
    actor = Actor.create(name="三上悠亞", alias_name="鬼头桃菜")
    tag = Tag.create(name="痴女")
    onsen = _create_movie(
        "SSNI-888", "新人 温泉旅行 完全版", release_date=datetime(2023, 5, 1)
    )
    kiss = _create_movie("SSNI-889", "三上悠亞 接吻", release_date=datetime(2024, 2, 1))
    fc2 = _create_movie("FC2-PPV-1234567", "温泉 4時間", release_date=datetime(2022, 1, 1))
    tagged = _create_movie("ABP-001", "無関係な作品")
    MovieActor.create(movie=kiss, actor=actor)
    MovieActor.create(movie=fc2, actor=actor)
    MovieTag.create(movie=tagged, tag=tag)
    MovieTag.create(movie=fc2, tag=tag)
    return onsen, kiss, fc2, tagged, actor, tag


def test_search_matches_number_variants_ranking_and_separators(
    client, auth_headers, search_movies
):
    onsen, _kiss, fc2, _tagged, _actor, _tag = search_movies
    title_match = _create_movie("XYZ-001", "SSNI-888 特集")
    n0646 = _create_movie("n0646", "東熱作品")
    underscore = _create_movie("222333_444", "一本道作品")
    hyphen = _create_movie("222333-444", "加勒比作品")
    fc2_canonical = _create_movie("FC2-7654321", "FC2 テスト")

    # 番号精确命中排在片名命中之前，分隔符与大小写宽容。
    assert _item_ids(_search(client, auth_headers, query="SSNI-888")) == [onsen.id, title_match.id]
    assert _item_ids(_search(client, auth_headers, query="SSNI888")) == [onsen.id]
    assert _item_ids(_search(client, auth_headers, query="ssni_888")) == [onsen.id]

    for query in ("N0646", "n0646", "0646"):
        assert _item_ids(_search(client, auth_headers, query=query)) == [n0646.id]

    assert _item_ids(_search(client, auth_headers, query="222333_444")) == [underscore.id]
    assert _item_ids(_search(client, auth_headers, query="222333-444")) == [hyphen.id]
    assert set(_item_ids(_search(client, auth_headers, query="222333"))) == {
        underscore.id,
        hyphen.id,
    }

    assert _item_ids(_search(client, auth_headers, query="FC2-PPV-1234567")) == [fc2.id]
    assert _item_ids(_search(client, auth_headers, query="FC2-1234567")) == [fc2.id]
    assert _item_ids(_search(client, auth_headers, query="FC2-7654321")) == [fc2_canonical.id]
    assert _item_ids(_search(client, auth_headers, query="FC2-PPV-7654321")) == [fc2_canonical.id]


def test_search_matches_actor_names_han_variants_tags_and_multi_terms(
    client, auth_headers, search_movies
):
    _onsen, kiss, fc2, tagged, _actor, _tag = search_movies
    override_actor = Actor.create(name="来源名称", display_name_override="本地显示名", gender=1)
    han_actor = Actor.create(name="亜美", gender=1)
    override_movie = _create_movie("ABC-999", "無関係な作品")
    han_movie = _create_movie("ABC-998", "無関係な作品")
    MovieActor.create(movie=override_movie, actor=override_actor)
    MovieActor.create(movie=han_movie, actor=han_actor)

    name_body = _search(client, auth_headers, query="三上")
    assert set(_item_ids(name_body)) == {kiss.id, fc2.id}
    assert _item_ids(name_body)[0] == kiss.id
    assert set(_item_ids(_search(client, auth_headers, query="鬼头桃菜"))) == {kiss.id, fc2.id}
    assert _item_ids(_search(client, auth_headers, query="本地显示名")) == [override_movie.id]
    for query in ("亚美", "亜美", "亞美"):
        assert _item_ids(_search(client, auth_headers, query=query)) == [han_movie.id]

    assert set(_item_ids(_search(client, auth_headers, query="痴女"))) == {tagged.id, fc2.id}
    assert _item_ids(_search(client, auth_headers, query="温泉 三上")) == [fc2.id]
    assert _item_ids(_search(client, auth_headers, query="温泉 不存在")) == []


def test_search_filters_pagination_sort_and_blank_query(
    client, auth_headers, make_library, search_movies
):
    onsen, kiss, fc2, _tagged, _actor, _tag = search_movies
    library = make_library("search-test-library", provider_key="test")
    Media.create(movie=onsen, library=library, file_name="SSNI-888.mp4", valid=True)

    assert _item_ids(_search(client, auth_headers, query="温泉", status="playable")) == [onsen.id]
    assert _item_ids(_search(client, auth_headers, query="温泉", sort="release_date:asc")) == [
        fc2.id,
        onsen.id,
    ]

    first_page = _search(client, auth_headers, query="SSNI", page=1, page_size=1)
    second_page = _search(client, auth_headers, query="SSNI", page=2, page_size=1)
    assert first_page["total"] == 2
    assert _item_ids(first_page) == [kiss.id]
    assert _item_ids(second_page) != _item_ids(first_page)

    assert _search(client, auth_headers)["total"] == 4
    assert _search(client, auth_headers, query="")["total"] == 4
    assert _search(client, auth_headers, query="   ")["total"] == 4


def test_search_escapes_wildcards_and_rejects_invalid_queries(
    client, auth_headers, search_movies
):
    assert _search(client, auth_headers, query="%")["total"] == 0
    assert _search(client, auth_headers, query="_")["total"] == 0

    for bad_query in ("一 二 三 四 五 六 七", "a" * 65):
        response = client.get("/movies", headers=auth_headers, params={"query": bad_query})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_movie_filter"


def test_search_matches_maker_director_and_series_with_relevance_priority(
    client, auth_headers, search_movies
):
    series = MovieSeries.create(name="人妻温泉シリーズ")
    title_match = Movie.create(
        movie_number="PRE-001",
        title="Prestige 精选",
        release_date=datetime(2020, 1, 1),
    )
    maker_match = Movie.create(
        movie_number="ABP-100",
        title="普通标题",
        maker_name="Prestige Studio",
        release_date=datetime(2024, 6, 1),
    )
    director_match = Movie.create(
        movie_number="SONE-200",
        title="另一部作品",
        director_name="鮫島",
        release_date=datetime(2024, 5, 1),
    )
    series_match = Movie.create(
        movie_number="JUX-300",
        title="普通标题二",
        series=series,
        release_date=datetime(2024, 4, 1),
    )

    # 标题命中（score=3）仍排在厂商命中（score=5）之前。
    assert _item_ids(_search(client, auth_headers, query="Prestige")) == [
        title_match.id,
        maker_match.id,
    ]
    assert _item_ids(_search(client, auth_headers, query="鮫島")) == [director_match.id]
    assert _item_ids(_search(client, auth_headers, query="人妻温泉")) == [series_match.id]
