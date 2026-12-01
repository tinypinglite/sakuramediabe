from datetime import timedelta

from src.common.runtime_time import utc_now_for_db
from src.model import (
    VIEW_HISTORY_MAX_ENTRIES,
    Actor,
    Movie,
    MovieActor,
    ViewHistory,
)


def _record(client, headers, entity_type: str, entity_id: int):
    return client.post(
        "/view-history",
        headers=headers,
        json={"entity_type": entity_type, "entity_id": entity_id},
    )


def test_view_history_records_dedupes_lists_and_validates(client, auth_headers):
    movie = Movie.create(movie_number="VH-001", title="title-VH-001")
    actor = Actor.create(name="view actress", gender=0)
    MovieActor.create(movie=movie, actor=actor)

    assert _record(client, auth_headers, "movie", movie.id).status_code == 204
    assert _record(client, auth_headers, "actor", actor.id).status_code == 204

    items = client.get("/view-history", headers=auth_headers).json()["items"]
    assert [item["entity_type"] for item in items] == ["actor", "movie"]
    assert items[0]["actor"] == {
        **items[0]["actor"],
        "id": actor.id,
        "display_name": "view actress",
        "movie_count": 1,
        "is_subscribed": False,
    }
    assert items[0]["movie"] is None
    assert items[1]["movie"] == {
        **items[1]["movie"],
        "id": movie.id,
        "movie_number": "VH-001",
        "title": "title-VH-001",
        "can_play": False,
        "media_items": [],
    }
    assert items[1]["actor"] is None

    # 重复记录刷新时间戳并去重。
    assert _record(client, auth_headers, "movie", movie.id).status_code == 204
    assert ViewHistory.select().count() == 2
    reordered = client.get("/view-history", headers=auth_headers).json()["items"]
    assert [item["entity_type"] for item in reordered] == ["movie", "actor"]

    assert client.get("/view-history?limit=0", headers=auth_headers).status_code == 422
    assert _record(client, auth_headers, "video", 1).status_code == 422


def test_view_history_prunes_to_max_entries_and_filters_deleted(client, auth_headers):
    now = utc_now_for_db()
    ViewHistory.insert_many(
        [
            {
                "entity_type": "movie",
                "entity_id": 100000 + offset,
                "viewed_at": now - timedelta(seconds=offset + 1),
            }
            for offset in range(VIEW_HISTORY_MAX_ENTRIES + 5)
        ]
    ).execute()

    movie = Movie.create(movie_number="VH-PRUNE", title="VH-PRUNE")
    assert _record(client, auth_headers, "movie", movie.id).status_code == 204
    assert ViewHistory.select().count() == VIEW_HISTORY_MAX_ENTRIES
    assert ViewHistory.select().where(ViewHistory.entity_id == movie.id).exists()

    movie.delete_instance()
    assert client.get("/view-history", headers=auth_headers).json()["items"] == []


def test_view_history_resolves_and_dedupes_merged_actors(client, auth_headers):
    target = Actor.create(name="canonical", gender=0)
    source_only = Actor.create(name="merged-only", gender=0)
    source_dup = Actor.create(name="merged-dup", gender=0)

    assert _record(client, auth_headers, "actor", source_only.id).status_code == 204
    assert (
        client.post(
            f"/actors/{target.id}/merge",
            headers=auth_headers,
            json={"source_actor_ids": [source_only.id]},
        ).status_code
        == 200
    )
    items = client.get("/view-history", headers=auth_headers).json()["items"]
    assert len(items) == 1
    assert items[0]["actor"]["id"] == target.id
    assert items[0]["actor"]["display_name"] == "canonical"

    # 同时看过被合并演员与目标演员时合并去重。
    assert _record(client, auth_headers, "actor", source_dup.id).status_code == 204
    assert _record(client, auth_headers, "actor", target.id).status_code == 204
    assert (
        client.post(
            f"/actors/{target.id}/merge",
            headers=auth_headers,
            json={"source_actor_ids": [source_dup.id]},
        ).status_code
        == 200
    )
    deduped = client.get("/view-history", headers=auth_headers).json()["items"]
    assert [item["actor"]["id"] for item in deduped] == [target.id]
