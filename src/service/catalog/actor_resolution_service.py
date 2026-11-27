"""把插件演员名称解析为本地演员，并补齐 GFriends 头像。"""

from __future__ import annotations

import re
import unicodedata
from contextlib import nullcontext
from threading import RLock

from loguru import logger

from src.metadata.gfriends import GfriendsActorImageResolver, get_gfriends_directory
from src.model import Actor
from src.model.catalog.actors import (
    merge_actor_alias_name,
    split_actor_alias_name,
)
from src.plugins.extensions.metadata import PluginMetadataActor
from src.service.catalog.movie_image_service import MovieImageService
from src.service.catalog.ownership_gateway import update_actor_host_source


def _normalize_actor_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").strip().casefold()
    return re.sub(r"\s+", "", normalized)


class ActorLookupIndex:
    """批次内复用的演员归一化索引；更新操作与索引查询共用一把锁。"""

    def __init__(self) -> None:
        self.lock = RLock()
        self._loaded = False
        self._primary: dict[str, list[int]] = {}
        self._aliases: dict[str, list[int]] = {}
        self._keys_by_actor: dict[int, tuple[set[str], set[str]]] = {}

    @classmethod
    def load(cls) -> ActorLookupIndex:
        index = cls()
        with index.lock:
            index._ensure_loaded_locked()
        return index

    def invalidate(self) -> None:
        with self.lock:
            self._loaded = False
            self._primary.clear()
            self._aliases.clear()
            self._keys_by_actor.clear()

    def find_existing(self, names: list[str]) -> Actor | None:
        actor_id = self.find_existing_id(names)
        if actor_id is None:
            return None
        return Actor.get_or_none(Actor.id == actor_id)

    def find_existing_id(self, names: list[str]) -> int | None:
        wanted = {
            _normalize_actor_name(name)
            for name in names
            if name and name.strip()
        }
        if not wanted:
            return None
        with self.lock:
            self._ensure_loaded_locked()
            primary_matches = [
                actor_id
                for key in wanted
                for actor_id in self._primary.get(key, ())
            ]
            if primary_matches:
                return min(primary_matches)
            alias_matches = [
                actor_id
                for key in wanted
                for actor_id in self._aliases.get(key, ())
            ]
            if alias_matches:
                return min(alias_matches)
            return None

    def add_or_refresh(self, actor: Actor) -> None:
        with self.lock:
            self._ensure_loaded_locked()
            self._remove_actor_locked(actor.id)
            primary_keys, alias_keys = self._actor_keys(actor.name, actor.alias_name)
            self._keys_by_actor[actor.id] = (primary_keys, alias_keys)
            for key in primary_keys:
                self._primary.setdefault(key, []).append(actor.id)
            for key in alias_keys:
                self._aliases.setdefault(key, []).append(actor.id)

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        actor_rows = (
            Actor.select(Actor.id, Actor.name, Actor.alias_name)
            .where(Actor.merged_into.is_null())
            .order_by(Actor.id)
            .tuples()
        )
        self._primary.clear()
        self._aliases.clear()
        self._keys_by_actor.clear()
        for actor_id, name, alias_name in actor_rows:
            primary_keys, alias_keys = self._actor_keys(name, alias_name)
            self._keys_by_actor[actor_id] = (primary_keys, alias_keys)
            for key in primary_keys:
                self._primary.setdefault(key, []).append(actor_id)
            for key in alias_keys:
                self._aliases.setdefault(key, []).append(actor_id)
        self._loaded = True

    @staticmethod
    def _actor_keys(name: str, alias_name: str) -> tuple[set[str], set[str]]:
        primary_key = _normalize_actor_name(name)
        primary_keys = {primary_key} if primary_key else set()
        alias_keys = {
            key
            for alias in split_actor_alias_name(alias_name)
            if (key := _normalize_actor_name(alias))
        }
        return primary_keys, alias_keys

    def _remove_actor_locked(self, actor_id: int) -> None:
        keys = self._keys_by_actor.pop(actor_id, None)
        if keys is None:
            return
        primary_keys, alias_keys = keys
        for key in primary_keys:
            self._drop_actor(self._primary.get(key), actor_id)
        for key in alias_keys:
            self._drop_actor(self._aliases.get(key), actor_id)

    @staticmethod
    def _drop_actor(bucket: list[int] | None, actor_id: int) -> None:
        if bucket is None:
            return
        bucket[:] = [stored_id for stored_id in bucket if stored_id != actor_id]


def resolve_movie_actors(
    actors: list[PluginMetadataActor],
    *,
    image_service: MovieImageService | None = None,
    lookup: ActorLookupIndex | None = None,
) -> list[Actor]:
    resolved: list[Actor] = []
    seen_ids: set[int] = set()
    lookup = lookup or ActorLookupIndex.load()
    service_ctx = (
        nullcontext(image_service)
        if image_service is not None
        else MovieImageService()
    )
    with service_ctx as service:
        for plugin_actor in actors:
            names = [plugin_actor.name, *plugin_actor.alias_names]
            with lookup.lock:
                actor = lookup.find_existing(names)
                if actor is None:
                    actor = Actor.create(
                        name=plugin_actor.name,
                        alias_name=merge_actor_alias_name(
                            plugin_actor.name,
                            plugin_actor.alias_names,
                            "",
                        ),
                        gender=plugin_actor.gender,
                    )
                else:
                    _merge_aliases(
                        actor, plugin_actor.name, plugin_actor.alias_names
                    )
                    _fill_unknown_gender(actor, plugin_actor.gender)
                lookup.add_or_refresh(actor)
            ensure_avatar(actor, names, image_service=service)
            if actor.id not in seen_ids:
                seen_ids.add(actor.id)
                resolved.append(actor)
    return resolved


def _fill_unknown_gender(actor: Actor, gender: int) -> None:
    """只补齐未知性别；人工归属由受控写入层保护，已有性别不覆盖。"""
    if actor.gender != 0 or gender not in {1, 2}:
        return
    if update_actor_host_source(actor.id, {"gender": gender}):
        actor.gender = gender


def import_gfriends_candidate(
    candidate_id: str,
    *,
    directory: GfriendsActorImageResolver | None = None,
    image_service: MovieImageService | None = None,
) -> Actor:
    directory = directory or get_gfriends_directory()
    candidate = directory.candidate(candidate_id)
    if candidate is None:
        raise ValueError("GFriends 候选无效或已过期")
    names = [candidate.name, *candidate.alias_names]
    actor = find_existing(names)
    if actor is None:
        actor = Actor.create(
            name=candidate.name,
            alias_name=merge_actor_alias_name(
                candidate.name,
                list(candidate.alias_names),
                "",
            ),
            gender=1,
        )
    else:
        _merge_aliases(actor, candidate.name, list(candidate.alias_names))
    ensure_avatar(actor, names, image_service=image_service)
    return Actor.get_by_id(actor.id)


def find_existing(
    names: list[str],
    *,
    lookup: ActorLookupIndex | None = None,
) -> Actor | None:
    index = lookup or ActorLookupIndex.load()
    return index.find_existing(names)


def ensure_avatar(
    actor: Actor,
    names: list[str],
    *,
    image_service: MovieImageService | None = None,
) -> None:
    if actor.profile_image_id is not None or actor.profile_image_override_id is not None:
        return
    avatar_url = get_gfriends_directory().resolve(names)
    if not avatar_url:
        return
    service_ctx = (
        nullcontext(image_service)
        if image_service is not None
        else MovieImageService()
    )
    try:
        with service_ctx as service:
            image = service.persist_image(
                owner_type="actor",
                owner_key=str(actor.id),
                image_url=avatar_url,
            )
            if image is None:
                return
            actor.profile_image = image
            actor.save(only=[Actor.profile_image])
    except Exception as exc:
        logger.warning(
            "GFriends actor avatar download failed actor_id={} detail={}",
            actor.id,
            exc,
        )


def _merge_aliases(
    actor: Actor,
    primary_name: str,
    alias_names: list[str],
) -> None:
    if (actor.field_owners or {}).get("alias_name") == "host:manual":
        return
    merged = merge_actor_alias_name(
        actor.name,
        [primary_name, *alias_names],
        actor.alias_name,
    )
    if merged != actor.alias_name:
        actor.alias_name = merged
        actor.save(only=[Actor.alias_name])
