"""演员合并：来源记录归并到保留记录后，来源退化为墓碑指针。

只允许人工显式触发；合并后所有查询/写入通过 ``Actor.resolve_canonical`` 收敛到保留记录。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from src.common.errors import ApiError
from src.common.han_variants import han_script_variants
from src.common.runtime_time import utc_now_for_db
from src.metadata.gfriends import get_gfriends_directory
from src.model import Actor, MovieActor, get_database
from src.model.catalog.actors import (
    PROTECTED_ACTOR_FIELDS,
    merge_actor_alias_name,
    split_actor_alias_name,
)
from src.schema.catalog.actors import (
    ActorDetailResource,
    ActorMergeCandidateReason,
    ActorMergeCandidateResource,
    ActorResource,
)
from src.service.catalog import actor_service
from src.service.catalog.actor_resolution_service import _normalize_actor_name
from src.service.catalog.ownership_gateway import (
    MANUAL_ACTOR_FIELD_OWNER,
    apply_actor_merge_target_update,
)

_BRACKET_RE = re.compile(r"[\(（\[【][^\)）\]】]*[\)）\]】]")
_REASON_WEIGHTS = {
    ActorMergeCandidateReason.GFRIENDS_ALIAS: 4,
    ActorMergeCandidateReason.SIMILAR_NAME: 2,
    ActorMergeCandidateReason.SAME_BIRTHDAY: 1,
}


def _name_variants(names: Sequence[str]) -> tuple[set[str], set[str]]:
    """生成 (精确归一化变体集, 含去括号基名的归一化变体集)。"""
    exact_keys: set[str] = set()
    core_keys: set[str] = set()
    for raw in names:
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        for variant in han_script_variants(cleaned):
            norm = _normalize_actor_name(variant)
            if norm:
                exact_keys.add(norm)
                core_keys.add(norm)
        stripped = _BRACKET_RE.sub("", cleaned).strip()
        if stripped and stripped != cleaned:
            for variant in han_script_variants(stripped):
                norm = _normalize_actor_name(variant)
                if norm:
                    core_keys.add(norm)
    return exact_keys, core_keys


def _has_similar_name(target_cores: set[str], cand_cores: set[str]) -> bool:
    if target_cores & cand_cores:
        return True
    return any(
        len(left) >= 3 and len(right) >= 3 and (left in right or right in left)
        for left in target_cores
        for right in cand_cores
    )


def get_merge_candidates(
    actor_id: int,
    *,
    limit: int = 15,
) -> list[ActorMergeCandidateResource]:
    """按 GFriends 别名交叉、近似名与同生日发现本地疑似重复演员。"""
    target = actor_service._require_actor(actor_id)
    target_names = [
        value.strip()
        for value in (
            target.name,
            target.display_name_override,
            *split_actor_alias_name(target.alias_name),
        )
        if value and value.strip()
    ]
    _, target_core_keys = _name_variants(target_names)
    related_gfriends = get_gfriends_directory().find_related_names(target_names)
    gfriends_keys, _ = _name_variants(related_gfriends)

    rows = (
        Actor.select(
            Actor.id,
            Actor.name,
            Actor.alias_name,
            Actor.display_name_override,
            Actor.gender,
            Actor.birthday,
        )
        .where(Actor.merged_into.is_null(), Actor.id != target.id)
        .tuples()
    )

    scored_candidates: list[tuple[int, int, list[ActorMergeCandidateReason]]] = []
    for row_id, row_name, row_alias, row_override, row_gender, row_birthday in rows:
        cand_names = [
            value.strip()
            for value in (row_name, row_override, *split_actor_alias_name(row_alias))
            if value and value.strip()
        ]
        cand_exact_keys, cand_core_keys = _name_variants(cand_names)
        reasons: list[ActorMergeCandidateReason] = []
        if gfriends_keys and (gfriends_keys & cand_exact_keys):
            reasons.append(ActorMergeCandidateReason.GFRIENDS_ALIAS)
        if target_core_keys and _has_similar_name(target_core_keys, cand_core_keys):
            reasons.append(ActorMergeCandidateReason.SIMILAR_NAME)
        if (
            target.birthday is not None
            and row_birthday == target.birthday
            and (target.gender == 0 or row_gender == 0 or row_gender == target.gender)
        ):
            reasons.append(ActorMergeCandidateReason.SAME_BIRTHDAY)
        if not reasons:
            continue
        weight = sum(_REASON_WEIGHTS[reason] for reason in reasons)
        scored_candidates.append((weight, row_id, reasons))

    if not scored_candidates:
        return []

    scored_candidates.sort(key=lambda item: (-item[0], item[1]))
    preliminary = scored_candidates[: max(limit * 3, 50)]
    reasons_by_id = {actor_id_val: reasons for _, actor_id_val, reasons in preliminary}
    weights_by_id = {actor_id_val: weight for weight, actor_id_val, _ in preliminary}

    actors = list(
        actor_service.actor_query().where(Actor.id.in_(list(reasons_by_id)))
    )
    actors.sort(
        key=lambda actor: (
            -weights_by_id[actor.id],
            -(getattr(actor, "movie_count", 0) or 0),
            actor.id,
        )
    )
    return [
        ActorMergeCandidateResource(
            actor=ActorResource.from_actor(actor),
            reasons=reasons_by_id[actor.id],
        )
        for actor in actors[:limit]
    ]


def merge_actors(
    target_actor_id: int, source_actor_ids: list[int]
) -> ActorDetailResource:
    source_ids = list(dict.fromkeys(source_actor_ids))
    with get_database().atomic():
        target = _locked_actor(target_actor_id)
        if target.merged_into_id is not None:
            target = _locked_actor(target.merged_into_id)

        active_sources: list[Actor] = []
        for source_id in source_ids:
            source = _locked_actor(source_id)
            if source.id == target.id:
                raise ApiError(
                    422,
                    "invalid_actor_merge",
                    "不能把演员合并到自身",
                    {"reason": "merge_self", "actor_id": source.id},
                )
            if source.merged_into_id is None:
                active_sources.append(source)
                continue
            if source.merged_into_id == target.id:
                continue
            raise ApiError(
                422,
                "invalid_actor_merge",
                "来源演员已合并到其他演员",
                {"reason": "source_already_merged", "actor_id": source.id},
            )

        if active_sources:
            _apply_merge(target, active_sources)

    return actor_service.get_actor_detail(target.id)


def _locked_actor(actor_id: int) -> Actor:
    actor = Actor.select().where(Actor.id == actor_id).for_update().get_or_none()
    if actor is None:
        raise ApiError(
            404, "actor_not_found", "演员不存在", {"actor_id": actor_id}
        )
    return actor


def _field_is_empty(actor: Actor, field: str) -> bool:
    value = getattr(actor, field)
    if field == "gender":
        return value in (None, 0)
    return value is None


def _apply_merge(target: Actor, sources: list[Actor]) -> None:
    database = get_database()
    source_ids = [source.id for source in sources]
    placeholders = ", ".join(["%s"] * len(source_ids))

    # 关联搬运：同一部影片两边都有时按 (movie, actor) 唯一约束去重。
    database.execute_sql(
        f"""
        INSERT INTO movie_actor (movie_id, actor_id)
        SELECT movie_id, %s FROM movie_actor WHERE actor_id IN ({placeholders})
        ON CONFLICT (movie_id, actor_id) DO NOTHING
        """,
        [target.id, *source_ids],
    )
    MovieActor.delete().where(MovieActor.actor.in_(source_ids)).execute()

    alias_names: list[str] = []
    for source in sources:
        alias_names.append(source.name)
        alias_names.extend(split_actor_alias_name(source.alias_name))
        override = (source.display_name_override or "").strip()
        if override:
            alias_names.append(override)
    merged_alias_name = merge_actor_alias_name(
        target.name, alias_names, target.alias_name
    )

    source_subscribed = [source for source in sources if source.is_subscribed]
    is_subscribed = target.is_subscribed or bool(source_subscribed)
    subscribed_at = target.subscribed_at
    subscribed_dates = [
        actor.subscribed_at
        for actor in (target, *source_subscribed)
        if actor.subscribed_at is not None
    ]
    if is_subscribed and subscribed_dates:
        earliest = min(subscribed_dates)
        if subscribed_at is None or earliest < subscribed_at:
            subscribed_at = earliest
    elif is_subscribed and subscribed_at is None:
        subscribed_at = utc_now_for_db()

    field_updates: dict[str, Any] = {}
    owner_updates: dict[str, str] = {}
    for field in sorted(PROTECTED_ACTOR_FIELDS):
        if not _field_is_empty(target, field):
            continue
        for source in sources:
            if _field_is_empty(source, field):
                continue
            owners = source.field_owners or {}
            if owners.get(field) == MANUAL_ACTOR_FIELD_OWNER:
                continue
            field_updates[field] = getattr(source, field)
            if owners.get(field):
                owner_updates[field] = owners[field]
            break

    profile_image_id = target.profile_image_id
    profile_image_override_id = target.profile_image_override_id
    moved_image: tuple[int, str] | None = None
    if profile_image_id is None and profile_image_override_id is None:
        for source in sources:
            if source.profile_image_override_id is not None:
                profile_image_override_id = source.profile_image_override_id
                moved_image = (source.id, "profile_image_override_id")
                override_owner = (source.field_owners or {}).get("profile_image_override")
                if override_owner:
                    owner_updates["profile_image_override"] = override_owner
                break
        if moved_image is None:
            for source in sources:
                if source.profile_image_id is not None:
                    profile_image_id = source.profile_image_id
                    moved_image = (source.id, "profile_image_id")
                    break

    base_updates: dict[str, Any] = {
        "alias_name": merged_alias_name,
        "is_subscribed": is_subscribed,
        "subscribed_at": subscribed_at,
    }
    if profile_image_id != target.profile_image_id:
        base_updates["profile_image_id"] = profile_image_id
    if profile_image_override_id != target.profile_image_override_id:
        base_updates["profile_image_override_id"] = profile_image_override_id
    apply_actor_merge_target_update(
        target.id,
        base_updates=base_updates,
        field_updates=field_updates,
        owner_updates=owner_updates,
    )

    database.execute_sql(
        f"""
        UPDATE actor SET is_subscribed = FALSE,
            subscribed_at = NULL,
            merged_into_id = %s,
            updated_at = now()
        WHERE id IN ({placeholders})
        """,
        [target.id, *source_ids],
    )
    database.execute_sql(
        f"""
        UPDATE actor SET merged_into_id = %s, updated_at = now()
        WHERE merged_into_id IN ({placeholders})
        """,
        [target.id, *source_ids],
    )
    if moved_image is not None:
        moved_source_id, moved_field = moved_image
        database.execute_sql(
            f"UPDATE actor SET {moved_field} = NULL, updated_at = now() WHERE id = %s",
            [moved_source_id],
        )
