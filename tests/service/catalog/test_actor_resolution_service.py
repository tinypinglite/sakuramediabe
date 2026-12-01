from types import SimpleNamespace

from src.model import Actor
from src.plugins.extensions.metadata import PluginMetadataActor
from src.service.catalog import actor_resolution_service, actor_service
from src.service.catalog.actor_resolution_service import ActorLookupIndex


def test_find_existing_prefers_primary_name_then_lowest_id(test_db):
    Actor.create(name="別名俳優", alias_name="鬼头桃菜")
    primary = Actor.create(name="鬼头桃菜")
    assert actor_resolution_service.find_existing(["鬼头桃菜"]).id == primary.id

    duplicate = Actor.create(name="另一个别名", alias_name="鬼头桃菜")
    assert actor_resolution_service.find_existing(["鬼头桃菜"]).id == primary.id
    assert actor_resolution_service.find_existing(["另一个别名"]).id == duplicate.id

    first_alias = Actor.create(name="第一别名", alias_name="重叠别名")
    second_alias = Actor.create(name="第二别名", alias_name="重叠别名")
    assert actor_resolution_service.find_existing(["重叠别名"]).id == min(
        first_alias.id, second_alias.id
    )


def test_resolve_movie_actors_creates_aliases_and_respects_gender_ownership(
    test_db, monkeypatch
):
    monkeypatch.setattr(
        actor_resolution_service, "ensure_avatar", lambda *_args, **_kwargs: None
    )
    unknown = Actor.create(name="未知演员", gender=0)
    manual = Actor.create(
        name="人工演员", gender=0, field_owners={"gender": "host:manual"}
    )
    known = Actor.create(name="已知演员", gender=2)

    resolved = actor_resolution_service.resolve_movie_actors(
        [
            PluginMetadataActor(name="未知演员", gender=1),
            PluginMetadataActor(name="人工演员", gender=1),
            PluginMetadataActor(name="已知演员", gender=1),
            PluginMetadataActor(
                name="新演员", alias_names=["别名A", "别名B"], gender=1
            ),
        ]
    )

    assert len(resolved) == 4
    filled = Actor.get_by_id(unknown.id)
    assert filled.gender == 1
    assert filled.field_owners["gender"] == "host:metadata"
    assert Actor.get_by_id(manual.id).gender == 0
    assert Actor.get_by_id(manual.id).field_owners["gender"] == "host:manual"
    assert Actor.get_by_id(known.id).gender == 2
    created = Actor.get(Actor.name == "新演员")
    assert created.gender == 1
    assert "别名A" in created.alias_name and "别名B" in created.alias_name


def test_actor_lookup_index_caches_normalizes_and_refreshes(test_db, monkeypatch):
    monkeypatch.setattr(
        actor_resolution_service, "ensure_avatar", lambda *_args, **_kwargs: None
    )
    normalized = Actor.create(
        name="Ｍｉｋａｍｉ Ｙｕａ",
        alias_name="Ｍｉｋａｍｉ Ｙｕａ / 鬼头 桃菜",
    )
    load_count = 0
    original = ActorLookupIndex._ensure_loaded_locked

    def counting_load(index):
        nonlocal load_count
        if not index._loaded:
            load_count += 1
        original(index)

    monkeypatch.setattr(ActorLookupIndex, "_ensure_loaded_locked", counting_load)
    lookup = ActorLookupIndex()

    assert lookup.find_existing_id(["mikami yua"]) == normalized.id
    assert lookup.find_existing(["鬼头桃菜"]).id == normalized.id

    normalized.alias_name = f"{normalized.alias_name} / 新别名"
    normalized.save(only=[Actor.alias_name])
    lookup.add_or_refresh(normalized)
    assert lookup.find_existing_id(["新别名"]) == normalized.id

    actor_resolution_service.resolve_movie_actors(
        [PluginMetadataActor(name="缓存演员")], lookup=lookup
    )
    actor_resolution_service.resolve_movie_actors(
        [PluginMetadataActor(name="缓存演员")], lookup=lookup
    )

    assert load_count == 1
    assert Actor.select().where(Actor.name == "缓存演员").count() == 1


def test_gfriends_search_and_import_reuse_existing_actor(test_db, monkeypatch):
    existing = Actor.create(name="三上悠亚", alias_name="三上悠亞")
    candidate = SimpleNamespace(
        candidate_id="candidate-1",
        name="三上悠亜",
        alias_names=("三上悠亚", "鬼头桃菜"),
        avatar_url="https://example.com/avatar.jpg",
    )

    class Directory:
        def search(self, query, *, limit):
            assert query == "三上"
            return [candidate]

        def candidate(self, candidate_id):
            assert candidate_id == "candidate-1"
            return candidate

    directory = Directory()
    monkeypatch.setattr(actor_service, "get_gfriends_directory", lambda: directory)
    monkeypatch.setattr(
        actor_resolution_service, "ensure_avatar", lambda *_args, **_kwargs: None
    )

    resources = actor_service.search_gfriends(" 三上 ")
    assert len(resources) == 1
    assert resources[0].existing_actor_id == existing.id
    assert resources[0].name == "三上悠亜"

    actor = actor_resolution_service.import_gfriends_candidate(
        "candidate-1", directory=directory
    )
    assert actor.id == existing.id
    assert "鬼头桃菜" in Actor.get_by_id(actor.id).alias_name
