from datetime import date

from src.model import Actor, Movie, MovieActor
from src.service.catalog import actor_merge_service


def test_local_actor_create_and_identity_edit(client, auth_headers):
    created = client.post(
        "/actors",
        headers=auth_headers,
        json={"name": " 本地女优 ", "alias_name": "别名A / 别名B"},
    )
    assert created.status_code == 201
    payload = created.json()
    assert payload["name"] == "本地女优"
    assert payload["alias_name"] == "本地女优 / 别名A / 别名B"
    assert payload["display_name"] == "本地女优"
    assert payload["gender"] == 1
    assert payload["manual_fields"] == ["gender"]

    assert client.post("/actors", headers=auth_headers, json={"name": "本地女优"}).status_code == 201

    renamed = client.patch(f"/actors/{payload['id']}", headers=auth_headers, json={"name": "新名字"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "新名字"
    assert renamed.json()["alias_name"] == "新名字 / 本地女优 / 别名A / 别名B"

    aliased = client.patch(
        f"/actors/{payload['id']}", headers=auth_headers, json={"alias_name": "新别名"}
    )
    assert aliased.status_code == 200
    assert aliased.json()["alias_name"] == "新名字 / 新别名"


def test_movie_actor_add_remove_and_manual_ownership(client, auth_headers):
    movie = Movie.create(movie_number="API-CAST-1", title="影片")
    first_actor = Actor.create(name="女优一")
    second_actor = Actor.create(name="女优二")

    for actor in (first_actor, second_actor):
        assert (
            client.put(
                f"/movies/{movie.movie_number}/actors/{actor.id}", headers=auth_headers
            ).status_code
            == 204
        )

    detail = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert detail.status_code == 200
    assert {item["id"] for item in detail.json()["actors"]} == {first_actor.id, second_actor.id}
    assert detail.json()["is_actors_manually_managed"] is True

    for _ in range(2):
        assert (
            client.delete(
                f"/movies/{movie.movie_number}/actors/{first_actor.id}", headers=auth_headers
            ).status_code
            == 204
        )
    detail = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert [item["id"] for item in detail.json()["actors"]] == [second_actor.id]

    assert (
        client.post(f"/movies/{movie.movie_number}/actors/reset", headers=auth_headers).status_code
        == 204
    )
    assert (
        client.get(f"/movies/{movie.movie_number}", headers=auth_headers).json()[
            "is_actors_manually_managed"
        ]
        is False
    )


def test_actor_delete_requires_no_references(client, auth_headers):
    movie = Movie.create(movie_number="API-CAST-1", title="影片")
    actor = Actor.create(name="女优")

    client.put(f"/movies/{movie.movie_number}/actors/{actor.id}", headers=auth_headers)
    in_use = client.delete(f"/actors/{actor.id}", headers=auth_headers)
    assert in_use.status_code == 409
    assert in_use.json()["error"]["code"] == "actor_in_use"

    MovieActor.delete().where(MovieActor.actor == actor.id).execute()
    assert client.delete(f"/actors/{actor.id}", headers=auth_headers).status_code == 204
    assert client.get(f"/actors/{actor.id}", headers=auth_headers).status_code == 404


def test_actor_subscription_toggle(client, auth_headers):
    actor = Actor.create(name="女优")

    assert client.put(f"/actors/{actor.id}/subscription", headers=auth_headers).status_code == 204
    fresh = Actor.get_by_id(actor.id)
    assert fresh.is_subscribed is True and fresh.subscribed_at is not None

    assert client.delete(f"/actors/{actor.id}/subscription", headers=auth_headers).status_code == 204
    fresh = Actor.get_by_id(actor.id)
    assert fresh.is_subscribed is False and fresh.subscribed_at is None


def test_actor_merge_api_carries_state_resolves_tombstone_and_validates(client, auth_headers):
    source = Actor.create(name="旧名", gender=1, is_subscribed=True)
    target = Actor.create(name="新名", gender=1)
    movie = Movie.create(movie_number="API-MERGE-1", title="API-MERGE-1")
    MovieActor.create(movie=movie, actor=source)

    merged = client.post(
        f"/actors/{target.id}/merge",
        headers=auth_headers,
        json={"source_actor_ids": [source.id]},
    )
    assert merged.status_code == 200
    assert merged.json()["id"] == target.id and merged.json()["movie_count"] == 1
    refreshed = Actor.get_by_id(target.id)
    assert refreshed.is_subscribed is True and refreshed.subscribed_at is not None

    # 合并后通过旧 id 或旧名仍解析到目标演员。
    assert client.get(f"/actors/{source.id}", headers=auth_headers).json()["id"] == target.id
    assert [
        item["id"]
        for item in client.get("/actors", headers=auth_headers, params={"query": "旧名"}).json()[
            "items"
        ]
    ] == [target.id]
    assert [
        item["id"]
        for item in client.get("/movies", headers=auth_headers, params={"actor_id": source.id}).json()[
            "items"
        ]
    ] == [movie.id]

    self_merge = client.post(
        f"/actors/{target.id}/merge", headers=auth_headers, json={"source_actor_ids": [target.id]}
    )
    assert self_merge.status_code == 422
    assert self_merge.json()["error"]["code"] == "invalid_actor_merge"
    assert (
        client.post(
            f"/actors/{target.id}/merge", headers=auth_headers, json={"source_actor_ids": [999999]}
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/actors/{target.id}/merge", headers=auth_headers, json={"source_actor_ids": []}
        ).status_code
        == 422
    )


def test_actor_merge_candidates_endpoint_returns_ranked_candidates_and_handles_tombstone(
    client, auth_headers, monkeypatch
):
    class _FakeDirectory:
        def find_related_names(self, names, *, limit=20):
            return ["别名甲", "跨名命中"]

    monkeypatch.setattr(
        actor_merge_service, "get_gfriends_directory", lambda: _FakeDirectory()
    )

    target = Actor.create(name="正主", gender=1, birthday=date(1996, 1, 2))
    tombstone = Actor.create(name="正主旧号", gender=1, merged_into=target)
    candidate = Actor.create(name="跨名命中", gender=1)

    resp = client.get(
        f"/actors/{tombstone.id}/merge-candidates",
        headers=auth_headers,
        params={"limit": 5},
    )
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 1
    assert items[0]["actor"]["id"] == candidate.id
    assert items[0]["reasons"] == ["gfriends_alias"]

    assert (
        client.get("/actors/999999/merge-candidates", headers=auth_headers).status_code
        == 404
    )
