"""本地目录搜索：演员列表 query 参数的行为回归。"""

import pytest

from src.model import Actor


def _search(client, headers, **params) -> dict:
    response = client.get("/actors", headers=headers, params=params)
    assert response.status_code == 200
    return response.json()


def _item_ids(body: dict) -> list[int]:
    return [item["id"] for item in body["items"]]


@pytest.fixture()
def search_actors(test_db):
    sanshang = Actor.create(name="三上悠亞", alias_name="鬼头桃菜", gender=1, height_cm=160)
    simplified = Actor.create(name="三上悠亚", gender=1, height_cm=170)
    exact = Actor.create(name="三上", gender=1)
    alias_only = Actor.create(name="別名俳優", alias_name="鬼头桃菜", gender=1)
    unrelated = Actor.create(name="無関係", gender=1)
    male = Actor.create(name="三上男", gender=2)
    return sanshang, simplified, exact, alias_only, unrelated, male


def test_search_actors_ranking_alias_filters_sort_and_pagination(
    client, auth_headers, search_actors
):
    sanshang, simplified, exact, alias_only, _unrelated, male = search_actors

    assert _item_ids(_search(client, auth_headers, query="三上")) == [
        exact.id,
        sanshang.id,
        simplified.id,
        male.id,
    ]
    assert set(_item_ids(_search(client, auth_headers, query="鬼头"))) == {
        sanshang.id,
        alias_only.id,
    }

    female_only = _search(client, auth_headers, query="三上", gender="female")
    assert female_only["total"] == 3 and male.id not in _item_ids(female_only)

    sorted_body = _search(client, auth_headers, query="三上", sort="height_cm:desc")
    assert _item_ids(sorted_body)[:2] == [simplified.id, sanshang.id]

    paged = _search(client, auth_headers, query="三上", page=1, page_size=2)
    assert paged["total"] == 4 and len(paged["items"]) == 2
    assert _search(client, auth_headers)["total"] == 6

    invalid = client.get(
        "/actors", headers=auth_headers, params={"query": "一 二 三 四 五 六 七"}
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_actor_filter"


def test_search_actors_display_override_and_han_variants(client, auth_headers):
    exact = Actor.create(name="来源名称", display_name_override="本地显示名", gender=1)
    prefix = Actor.create(name="另一个来源", display_name_override="本地显示名字", gender=1)
    body = _search(client, auth_headers, query="本地显示名")
    assert _item_ids(body) == [exact.id, prefix.id]
    assert body["items"][0]["display_name"] == "本地显示名"
    assert _item_ids(_search(client, auth_headers, query="来源名称")) == [exact.id]

    simplified = Actor.create(name="亚美", gender=1)
    japanese = Actor.create(name="亜美", gender=1)
    traditional = Actor.create(name="亞美", gender=1)
    alias_only = Actor.create(name="别名演员", alias_name="亚美", gender=1)
    override = Actor.create(name="显示名演员", display_name_override="亜美", gender=1)
    multi_word = Actor.create(name="亜美 東京", gender=1)
    expected_ids = {
        simplified.id,
        japanese.id,
        traditional.id,
        alias_only.id,
        override.id,
        multi_word.id,
    }

    for query, top_id in (("亚美", simplified.id), ("亜美", japanese.id), ("亞美", traditional.id)):
        ids = _item_ids(_search(client, auth_headers, query=query))
        assert set(ids) == expected_ids and ids[0] == top_id

    assert _item_ids(_search(client, auth_headers, query="亚美 东京")) == [multi_word.id]
