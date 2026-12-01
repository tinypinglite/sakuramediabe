"""影片列表出演年龄筛选：按最老女优在影片发行日的周岁区间过滤。"""

from datetime import date, datetime

from src.model import Actor, Movie, MovieActor


def _create_movie(number: str, release_date: datetime | None, *actors: Actor) -> Movie:
    movie = Movie.create(movie_number=number, title=number, release_date=release_date)
    for actor in actors:
        MovieActor.create(movie=movie, actor=actor)
    return movie


def _item_numbers(client, headers, **params) -> set[str]:
    response = client.get("/movies", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return {item["movie_number"] for item in response.json()["items"]}


def test_movie_actor_age_filter_release_age_oldest_and_windows(client, auth_headers):
    actress_2000 = Actor.create(name="a-2000", gender=1, birthday=date(2000, 1, 1))
    actress_1998 = Actor.create(name="a-1998", gender=1, birthday=date(1998, 1, 1))
    actress_1975 = Actor.create(name="a-1975", gender=1, birthday=date(1975, 1, 1))
    unknown_bday = Actor.create(name="a-none", gender=1, birthday=None)

    # 2019-06-01 时 19 岁；2025-01-01 时 25 岁。
    _create_movie("AGE-19", datetime(2019, 6, 1), actress_2000)
    _create_movie("AGE-25", datetime(2025, 1, 1), actress_2000)
    # 2020-01-01 共演（22 岁 + 45 岁）按最老 45 岁计算；单人（22 岁 + 无生日）忽略无生日者按 22 岁计算。
    _create_movie("AGE-45-MIXED", datetime(2020, 1, 1), actress_1998, actress_1975)
    _create_movie("AGE-22-SINGLE", datetime(2020, 1, 1), actress_1998, unknown_bday)

    assert len(_item_numbers(client, auth_headers)) == 4
    assert _item_numbers(client, auth_headers, actor_age_min=40) == {"AGE-45-MIXED"}
    assert _item_numbers(client, auth_headers, actor_age_max=20) == {"AGE-19"}
    assert _item_numbers(client, auth_headers, actor_age_min=18, actor_age_max=20) == {"AGE-19"}
    assert _item_numbers(client, auth_headers, actor_age_min=22, actor_age_max=22) == {
        "AGE-22-SINGLE"
    }
    assert _item_numbers(client, auth_headers, actor_age_min=18, actor_age_max=30) == {
        "AGE-19",
        "AGE-25",
        "AGE-22-SINGLE",
    }


def test_movie_actor_age_filter_boundaries_and_unknown_exclusions(client, auth_headers):
    anniversary = Actor.create(name="anniv", gender=1, birthday=date(2000, 6, 15))
    leap = Actor.create(name="leap", gender=1, birthday=date(2000, 2, 29))
    unknown = Actor.create(name="unknown", gender=1, birthday=None)
    male = Actor.create(name="male", gender=2, birthday=date(2000, 1, 1))

    # 生日当天满 18，前一天 17；闰日 2/29 出生者在非闰年 2/28 仍为 17，3/1 满 18。
    _create_movie("EXACT-18", datetime(2018, 6, 15), anniversary)
    _create_movie("ALMOST-18", datetime(2018, 6, 14), anniversary)
    _create_movie("LEAP-EVE", datetime(2018, 2, 28), leap)
    _create_movie("LEAP-AFTER", datetime(2018, 3, 1), leap)
    # 缺失生日/演员/发行日或仅男优的影片应被排除。
    _create_movie("NO-BDAY", datetime(2018, 6, 15), unknown)
    _create_movie("NO-ACTOR", datetime(2018, 6, 15))
    _create_movie("MALE-ONLY", datetime(2018, 6, 15), male)
    _create_movie("NO-RELEASE", None, anniversary)

    assert _item_numbers(client, auth_headers, actor_age_min=18) == {"EXACT-18", "LEAP-AFTER"}
    assert _item_numbers(client, auth_headers, actor_age_max=17) == {"ALMOST-18", "LEAP-EVE"}


def test_movie_actor_age_filter_rejects_invalid_ranges(client, auth_headers):
    for params in (
        {"actor_age_min": 40, "actor_age_max": 20},
        {"actor_age_min": 201},
        {"actor_age_max": 201},
        {"actor_age_min": 9999},
        {"actor_age_max": 9999},
    ):
        response = client.get("/movies", headers=auth_headers, params=params)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_movie_filter"
