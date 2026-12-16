"""智能列表接口的回归测试：筛选快照、实时成员、临时筛选与统一排序。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from src.common.runtime_time import runtime_now, utc_now_for_db
from src.model import (
    Actor,
    Media,
    MediaMediaTag,
    MediaProgress,
    MediaTag,
    Movie,
    MovieActor,
    MovieRating,
    MovieSeries,
    MovieTag,
    Playlist,
    PlaylistMovie,
    Tag,
)


def _create_smart_playlist(
    client, headers: dict[str, str], filter_payload: dict, *, name: str = "智能片单"
) -> dict:
    response = client.post(
        "/playlists",
        headers=headers,
        json={"name": name, "kind": "smart", "filter": filter_payload},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _numbers(payload: dict) -> set[str]:
    return {item["movie_number"] for item in payload["items"]}


@pytest.fixture()
def smart_catalog(make_library):
    """共享目录夹具，一次覆盖热度、女优、合并女优、状态、观看进度、分辨率、年份、标签与评分。"""
    library = make_library("smart-catalog")
    actor_a = Actor.create(name="智能女优A", gender=1)
    actor_b = Actor.create(name="智能女优B", gender=1)
    merged_actor = Actor.create(name="被合并女优", gender=1, merged_into=actor_a)
    tag_a = Tag.create(name="筛选标签A")
    tag_b = Tag.create(name="筛选标签B")
    media_tag = MediaTag.create(name="媒体标签4K", include_terms=[], exclude_terms=[])

    # M1: 2024, heat=900, single, playable(4K, bitrate=3000), subscribed, unwatched, actor_a, tag_a, media_tag, score=5.0
    m1 = Movie.create(
        movie_number="SMART-001",
        title="SMART-001",
        heat=900,
        release_date=datetime(2024, 5, 1),
        is_subscribed=True,
        subscribed_at=datetime(2026, 1, 1),
    )
    # M2: 2023, heat=600, collection, playable(1080P, bitrate=1000), unsubscribed, watched, actor_a+actor_b, tag_b, score=3.0
    m2 = Movie.create(
        movie_number="SMART-002",
        title="SMART-002",
        heat=600,
        is_collection=True,
        release_date=datetime(2023, 5, 1),
        subscribed_at=datetime(2025, 1, 1),
    )
    # M3: 2022, heat=100, single, playable(1080P), unsubscribed, watching, actor_b, tag_a
    m3 = Movie.create(
        movie_number="SMART-003",
        title="SMART-003",
        heat=100,
        release_date=datetime(2022, 5, 1),
    )
    # M4: 2024, heat=10, single, unplayable, subscribed, unwatched
    m4 = Movie.create(
        movie_number="SMART-004",
        title="SMART-004",
        heat=10,
        release_date=datetime(2024, 6, 1),
        is_subscribed=True,
    )

    MovieActor.create(movie=m1, actor=actor_a)
    MovieActor.create(movie=m2, actor=actor_a)
    MovieActor.create(movie=m2, actor=actor_b)
    MovieActor.create(movie=m3, actor=actor_b)
    MovieTag.create(movie=m1, tag=tag_a)
    MovieTag.create(movie=m2, tag=tag_b)
    MovieTag.create(movie=m3, tag=tag_a)

    media_1 = Media.create(
        movie=m1,
        library=library,
        file_name="m1.mp4",
        duration_seconds=7200,
        resolution="3840x2160",
        video_info={"video": {"bit_rate": 3000}},
        created_at=datetime(2026, 1, 3),
    )
    media_2 = Media.create(
        movie=m2,
        library=library,
        file_name="m2.mp4",
        duration_seconds=7200,
        resolution="1920x1080",
        video_info={"video": {"bit_rate": 1000}},
        created_at=datetime(2026, 1, 2),
    )
    media_3 = Media.create(
        movie=m3,
        library=library,
        file_name="m3.mp4",
        duration_seconds=7200,
        resolution="1920x1080",
        created_at=datetime(2026, 1, 1),
    )
    MediaMediaTag.create(media=media_1, tag=media_tag)
    MediaProgress.create(media=media_2, position_seconds=7000)
    MediaProgress.create(media=media_3, position_seconds=1800)
    MovieRating.create(movie=m1, values={}, total_score=5.0)
    MovieRating.create(movie=m2, values={}, total_score=3.0)

    return SimpleNamespace(
        movies=(m1, m2, m3, m4),
        actor_a=actor_a,
        actor_b=actor_b,
        merged_actor=merged_actor,
        tag_a=tag_a,
        tag_b=tag_b,
        media_tag=media_tag,
    )


def test_smart_playlist_crud_live_count_and_readonly_membership(
    client, auth_headers, smart_catalog
):
    body = _create_smart_playlist(client, auth_headers, {"heat_min": 500}, name="高热片单")
    assert body["kind"] == "smart" and body["is_smart"] is True
    assert body["smart_filter"]["heat_min"] == 500
    assert body["movie_count"] == 2 and body["is_deletable"] is True

    listing = client.get(f"/playlists/{body['id']}/movies", headers=auth_headers)
    assert listing.status_code == 200
    assert _numbers(listing.json()) == {"SMART-001", "SMART-002"}
    assert listing.json()["items"][0]["playlist_item_updated_at"] is not None

    updated = client.patch(
        f"/playlists/{body['id']}",
        headers=auth_headers,
        json={"filter": {"collection_type": "single", "heat_min": 500}},
    )
    assert updated.status_code == 200 and updated.json()["movie_count"] == 1

    readonly = client.put(
        f"/playlists/{body['id']}/movies/SMART-001", headers=auth_headers
    )
    assert readonly.status_code == 409
    assert readonly.json()["error"]["code"] == "smart_playlist_membership_read_only"


def test_smart_playlist_create_update_and_legacy_lift(client, auth_headers):
    for payload, expected_code in (
        ({"name": "缺筛选", "kind": "smart"}, "smart_playlist_filter_required"),
        ({"name": "普通带筛选", "filter": {"heat_min": 1}}, "smart_playlist_filter_not_supported"),
        ({"name": "坏分辨率", "kind": "smart", "filter": {"resolutions": ["4K", "16K"]}}, "invalid_playlist_filter"),
        ({"name": "坏年份", "kind": "smart", "filter": {"years": [99999]}}, "validation_error"),
    ):
        response = client.post("/playlists", headers=auth_headers, json=payload)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == expected_code

    custom = Playlist.create(name="已有普通列表")
    reject_update = client.patch(
        f"/playlists/{custom.id}", headers=auth_headers, json={"filter": {"heat_min": 1}}
    )
    assert reject_update.status_code == 422
    assert reject_update.json()["error"]["code"] == "smart_playlist_filter_not_supported"

    lifted = _create_smart_playlist(
        client,
        auth_headers,
        {"status": "playable", "watch_status": "unwatched", "resolution": "4K"},
        name="旧格式片单",
    )
    assert lifted["smart_filter"]["statuses"] == ["playable"]
    assert lifted["smart_filter"]["watch_statuses"] == ["unwatched"]
    assert lifted["smart_filter"]["resolutions"] == ["4K"]


@pytest.mark.parametrize(
    ("build_filter", "expected_numbers"),
    [
        (lambda c: {"actor_ids": [c.actor_a.id, c.actor_b.id], "actor_match": "or"}, {"SMART-001", "SMART-002", "SMART-003"}),
        (lambda c: {"actor_ids": [c.actor_a.id, c.actor_b.id], "actor_match": "and"}, {"SMART-002"}),
        (lambda _c: {"actor_ids": []}, {"SMART-001", "SMART-002", "SMART-003", "SMART-004"}),
        (lambda c: {"actor_ids": [c.merged_actor.id]}, {"SMART-001", "SMART-002"}),
        (lambda _c: {"statuses": ["subscribed", "playable"], "status_match": "or"}, {"SMART-001", "SMART-002", "SMART-003", "SMART-004"}),
        (lambda _c: {"statuses": ["subscribed", "playable"], "status_match": "and"}, {"SMART-001"}),
        (lambda _c: {"statuses": ["subscribed", "unsubscribed"], "status_match": "and"}, set()),
        (lambda _c: {"watch_statuses": ["watching", "watched"], "watch_match": "or"}, {"SMART-002", "SMART-003"}),
        (lambda _c: {"watch_statuses": ["watching", "watched"], "watch_match": "and"}, set()),
        (lambda _c: {"resolutions": ["4K", "1080P"]}, {"SMART-001", "SMART-002", "SMART-003"}),
        (lambda _c: {"resolutions": ["4K"]}, {"SMART-001"}),
        (lambda _c: {"years": [2024, 2023]}, {"SMART-001", "SMART-002", "SMART-004"}),
    ],
)
def test_smart_playlist_filter_matrix(
    client, auth_headers, smart_catalog, build_filter, expected_numbers
):
    body = _create_smart_playlist(client, auth_headers, build_filter(smart_catalog))
    assert body["movie_count"] == len(expected_numbers)
    listing = client.get(f"/playlists/{body['id']}/movies", headers=auth_headers).json()
    assert _numbers(listing) == expected_numbers


def test_smart_and_custom_playlist_temporary_filters_and_validation(
    client, auth_headers, smart_catalog
):
    smart = _create_smart_playlist(
        client,
        auth_headers,
        {
            "statuses": ["playable"],
            "watch_statuses": ["unwatched"],
            "years": [2024],
            "resolutions": ["4K"],
            "tag_ids": [smart_catalog.tag_a.id],
            "media_tag_ids": [smart_catalog.media_tag.id],
        },
        name="临时筛选测试",
    )
    endpoint = f"/playlists/{smart['id']}/movies"

    assert _numbers(client.get(endpoint, headers=auth_headers).json()) == {"SMART-001"}

    overridden = client.get(
        endpoint,
        headers=auth_headers,
        params={
            "statuses": "playable",
            "watch_statuses": "watched",
            "year": "2023",
            "resolutions": "1080P",
            "tag_ids": str(smart_catalog.tag_b.id),
            "media_tag_ids": "",
        },
    )
    assert overridden.status_code == 200
    assert _numbers(overridden.json()) == {"SMART-002"}

    cleared = client.get(
        endpoint,
        headers=auth_headers,
        params={
            "statuses": "",
            "watch_statuses": "",
            "year": "",
            "resolutions": "",
            "tag_ids": "",
            "media_tag_ids": "",
        },
    )
    assert cleared.status_code == 200 and cleared.json()["total"] == 4

    custom = Playlist.create(name="普通临时筛选", kind="custom")
    for movie in smart_catalog.movies[:2]:
        PlaylistMovie.create(playlist=custom, movie=movie)
    custom_filtered = client.get(
        f"/playlists/{custom.id}/movies",
        headers=auth_headers,
        params={
            "statuses": "playable",
            "watch_statuses": "watched",
            "year": "2023",
            "resolutions": "1080P",
            "tag_ids": str(smart_catalog.tag_b.id),
        },
    )
    assert custom_filtered.status_code == 200
    assert _numbers(custom_filtered.json()) == {"SMART-002"}

    for params in (
        {"statuses": "invalid"},
        {"watch_statuses": "invalid"},
        {"tag_ids": "0"},
        {"year": "2024,invalid"},
        {"resolutions": "5K"},
    ):
        invalid = client.get(endpoint, headers=auth_headers, params=params)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "invalid_playlist_filter"


def test_playlist_sort_resolutions_and_whitespace_sort(
    client, auth_headers, smart_catalog
):
    custom = Playlist.create(name="统一排序普通列表", kind="custom")
    for movie in smart_catalog.movies[:3]:
        PlaylistMovie.create(playlist=custom, movie=movie)
    smart = _create_smart_playlist(
        client,
        auth_headers,
        {"heat_min": 100, "sort": "heat:desc"},
        name="统一排序智能列表",
    )

    expected = {
        "bitrate:desc": ["SMART-001", "SMART-002", "SMART-003"],
        "my_score:desc": ["SMART-001", "SMART-002", "SMART-003"],
        "subscribed_at:desc": ["SMART-001", "SMART-002", "SMART-003"],
        "added_at:desc": ["SMART-001", "SMART-002", "SMART-003"],
    }
    for path in (f"/playlists/{custom.id}/movies", f"/playlists/{smart['id']}/movies"):
        for sort, numbers in expected.items():
            response = client.get(path, headers=auth_headers, params={"sort": sort})
            assert response.status_code == 200, response.text
            assert [item["movie_number"] for item in response.json()["items"]] == numbers

    resolutions = client.get(f"/playlists/{smart['id']}/resolutions", headers=auth_headers)
    assert resolutions.status_code == 200
    assert resolutions.json() == [
        {"resolution": "4K", "count": 1},
        {"resolution": "1080P", "count": 2},
    ]

    whitespace_sort = client.get(
        f"/playlists/{smart['id']}/movies", headers=auth_headers, params={"sort": "   "}
    )
    assert whitespace_sort.status_code == 200
    assert [item["movie_number"] for item in whitespace_sort.json()["items"]] == [
        "SMART-001",
        "SMART-002",
        "SMART-003",
    ]


def test_smart_playlist_new_filter_dimensions(client, auth_headers, make_library):
    library = make_library("smart-new-filters")
    sub_actor = Actor.create(name="已订阅女优", gender=1, is_subscribed=True)
    unsub_actor_1 = Actor.create(name="未订阅女优1", gender=1, is_subscribed=False)
    unsub_actor_2 = Actor.create(name="未订阅女优2", gender=0, is_subscribed=False)
    unsub_actor_3 = Actor.create(name="未订阅女优3", gender=2, is_subscribed=False)

    tag_keep = Tag.create(name="纯爱")
    tag_ntr = Tag.create(name="NTR")
    tag_sm = Tag.create(name="SM")

    series_a = MovieSeries.create(name="温泉旅行系列")
    series_b = MovieSeries.create(name="深夜电车系列")

    today = runtime_now().date()
    now_utc = utc_now_for_db()
    recent_release = datetime(today.year, today.month, today.day) - timedelta(days=5)
    future_release = datetime(today.year, today.month, today.day) + timedelta(days=10)
    old_release = datetime(2021, 3, 1)

    # N1: 1 actor (subscribed), maker=S1, series_a, tag_keep, recent_release, added 3 days ago
    n1 = Movie.create(
        movie_number="NEW-001",
        title="NEW-001",
        maker_name="S1",
        series=series_a,
        release_date=recent_release,
    )
    # N2: 2 actors (sub + unsub -> subscribed), maker=MOODYZ, series_b, tag_keep + tag_ntr, future_release, added 20 days ago
    n2 = Movie.create(
        movie_number="NEW-002",
        title="NEW-002",
        maker_name="MOODYZ",
        series=series_b,
        release_date=future_release,
    )
    # N3: 3 actors (all unsubscribed), maker=S1, series_a, tag_sm, old_release, no valid media in window (invalid media only)
    n3 = Movie.create(
        movie_number="NEW-003",
        title="NEW-003",
        maker_name="S1",
        series=series_a,
        release_date=old_release,
    )
    # N4: 4 actors (all unsubscribed), maker=Prestige, no series, tag_keep, old_release, valid media added 40 days ago
    n4 = Movie.create(
        movie_number="NEW-004",
        title="NEW-004",
        maker_name="Prestige",
        release_date=old_release,
    )
    # N5: 0 actors, no maker, no series, no tags, old_release
    Movie.create(
        movie_number="NEW-005",
        title="NEW-005",
        release_date=old_release,
    )

    MovieActor.create(movie=n1, actor=sub_actor)
    MovieActor.create(movie=n2, actor=sub_actor)
    MovieActor.create(movie=n2, actor=unsub_actor_1)
    for actor in (unsub_actor_1, unsub_actor_2, unsub_actor_3):
        MovieActor.create(movie=n3, actor=actor)
    extra_actor = Actor.create(name="未订阅女优4", gender=1, is_subscribed=False)
    for actor in (unsub_actor_1, unsub_actor_2, unsub_actor_3, extra_actor):
        MovieActor.create(movie=n4, actor=actor)

    MovieTag.create(movie=n1, tag=tag_keep)
    MovieTag.create(movie=n2, tag=tag_keep)
    MovieTag.create(movie=n2, tag=tag_ntr)
    MovieTag.create(movie=n3, tag=tag_sm)
    MovieTag.create(movie=n4, tag=tag_keep)

    Media.create(
        movie=n1,
        library=library,
        file_name="n1.mp4",
        valid=True,
        created_at=now_utc - timedelta(days=3),
    )
    Media.create(
        movie=n2,
        library=library,
        file_name="n2.mp4",
        valid=True,
        created_at=now_utc - timedelta(days=20),
    )
    Media.create(
        movie=n3,
        library=library,
        file_name="n3.mp4",
        valid=False,
        created_at=now_utc - timedelta(days=1),
    )
    Media.create(
        movie=n4,
        library=library,
        file_name="n4.mp4",
        valid=True,
        created_at=now_utc - timedelta(days=40),
    )

    cases = [
        ({"actor_counts": ["1"]}, {"NEW-001"}),
        ({"actor_counts": ["2", "3"]}, {"NEW-002", "NEW-003"}),
        ({"actor_counts": ["4+"]}, {"NEW-004"}),
        ({"exclude_tag_ids": [tag_ntr.id, tag_sm.id]}, {"NEW-001", "NEW-004", "NEW-005"}),
        ({"tag_ids": [tag_keep.id], "exclude_tag_ids": [tag_ntr.id]}, {"NEW-001", "NEW-004"}),
        ({"actor_subscription": "subscribed"}, {"NEW-001", "NEW-002"}),
        ({"actor_subscription": "unsubscribed"}, {"NEW-003", "NEW-004"}),
        ({"maker_names": ["S1", "Prestige"]}, {"NEW-001", "NEW-003", "NEW-004"}),
        ({"series_ids": [series_a.id, series_b.id]}, {"NEW-001", "NEW-002", "NEW-003"}),
        ({"release_recent_days": 30}, {"NEW-001", "NEW-002"}),
        ({"added_recent_days": 7}, {"NEW-001"}),
        ({"added_recent_days": 30}, {"NEW-001", "NEW-002"}),
    ]
    for index, (filter_payload, expected_numbers) in enumerate(cases):
        body = _create_smart_playlist(
            client, auth_headers, filter_payload, name=f"新条件-{index}"
        )
        listing = client.get(f"/playlists/{body['id']}/movies", headers=auth_headers).json()
        assert _numbers(listing) == expected_numbers, filter_payload

    # 详情页临时年份覆盖保存的 release_recent_days，不会因互斥而报错或被截空。
    rolling = _create_smart_playlist(
        client, auth_headers, {"release_recent_days": 30}, name="滚动时间覆盖测试"
    )
    overridden = client.get(
        f"/playlists/{rolling['id']}/movies",
        headers=auth_headers,
        params={"year": "2021"},
    )
    assert overridden.status_code == 200
    assert _numbers(overridden.json()) == {"NEW-003", "NEW-004", "NEW-005"}


def test_smart_playlist_new_filter_validation_and_maker_series_options(
    client, auth_headers
):
    tag = Tag.create(name="校验标签")
    for payload in (
        {"years": [2024], "release_recent_days": 30},
        {"tag_ids": [tag.id], "exclude_tag_ids": [tag.id]},
        {"release_recent_days": 0},
        {"added_recent_days": 4000},
        {"actor_counts": ["5"]},
        {"maker_names": ["  "]},
    ):
        resp = client.post(
            "/playlists",
            headers=auth_headers,
            json={"name": "校验失败", "kind": "smart", "filter": payload},
        )
        assert resp.status_code == 422, (payload, resp.text)

    series_a = MovieSeries.create(name="系列Alpha")
    series_b = MovieSeries.create(name="系列Beta")
    series_empty = MovieSeries.create(name="无有效片系列")
    Movie.create(movie_number="OPT-1", title="OPT-1", maker_name="Studio One", series=series_a)
    Movie.create(movie_number="OPT-2", title="OPT-2", maker_name="Studio One", series=series_a)
    Movie.create(movie_number="OPT-3", title="OPT-3", maker_name="Studio Two", series=series_b)
    Movie.create(
        movie_number="OPT-4",
        title="OPT-4",
        maker_name="Hidden Studio",
        series=series_empty,
        is_blacklisted=True,
    )

    makers_resp = client.get("/movies/makers", headers=auth_headers)
    assert makers_resp.status_code == 200
    assert makers_resp.json() == [
        {"name": "Studio One", "movie_count": 2},
        {"name": "Studio Two", "movie_count": 1},
    ]

    makers_search = client.get(
        "/movies/makers", headers=auth_headers, params={"query": "two"}
    )
    assert makers_search.status_code == 200
    assert makers_search.json() == [{"name": "Studio Two", "movie_count": 1}]

    series_resp = client.get("/movies/series", headers=auth_headers)
    assert series_resp.status_code == 200
    assert series_resp.json() == [
        {"series_id": series_a.id, "name": "系列Alpha", "movie_count": 2},
        {"series_id": series_b.id, "name": "系列Beta", "movie_count": 1},
    ]

    series_by_ids = client.get(
        "/movies/series",
        headers=auth_headers,
        params={"ids": f"{series_b.id},{series_empty.id}"},
    )
    assert series_by_ids.status_code == 200
    assert series_by_ids.json() == [
        {"series_id": series_b.id, "name": "系列Beta", "movie_count": 1},
        {"series_id": series_empty.id, "name": "无有效片系列", "movie_count": 0},
    ]

    blank_query = client.get(
        "/movies/makers", headers=auth_headers, params={"query": "   "}
    )
    assert blank_query.status_code == 422
    assert blank_query.json()["error"]["code"] == "invalid_movie_filter"
