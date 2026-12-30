"""Movie / Actor 受保护字段的统一条件写入网关（v2-lite）。

所有受保护字段的写入都走单条条件 UPDATE，依赖 PostgreSQL 行锁 + EvalPlanQual
保证原子性：

- ``patch_plugin``：插件写入并接管/续持 owner，要求 revision 与 owner 同时匹配；
- ``update_host_unowned`` / ``update_host_source``：宿主按主权规则回填；
- ``update_host_manual``：人工写入并标记为 ``host:manual``；
- ``release_plugin_owners``：管理员释放插件归属并递增 revision 使旧快照失效。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date
from typing import Any

from peewee import Model

from src.model.catalog.actors import (
    ACTOR_FIELD_ALLOWED_VALUES,
    ACTOR_FIELD_CODECS,
    ACTOR_OWNER_TRACKED_FIELDS,
    PROTECTED_ACTOR_FIELDS,
    Actor,
)
from src.model.catalog.movies import (
    MOVIE_ACTOR_LIST_FIELD,
    MOVIE_FIELD_CODECS,
    MOVIE_IMAGE_FIELDS,
    MOVIE_OWNER_TRACKED_FIELDS,
    PROTECTED_MOVIE_FIELDS,
    Movie,
)

MANUAL_FIELD_OWNER = "host:manual"
MANUAL_MOVIE_FIELD_OWNER = MANUAL_FIELD_OWNER
MANUAL_ACTOR_FIELD_OWNER = MANUAL_FIELD_OWNER
HOST_METADATA_FIELD_OWNER = "host:metadata"
NFO_FIELD_OWNER = "host:nfo"
TRANSLATION_FIELD_OWNER = "host:translation"
LEGACY_TRANSLATE_PLUGIN_OWNER = "plugin:sakuramedia_movie_scrape_translate"
COLLECTION_RULE_FIELD_OWNER = "host:collection_rule"
LEGACY_COLLECTION_PLUGIN_ID = "sakuramedia_judge_collecttion_movie"
LEGACY_COLLECTION_PLUGIN_OWNER = f"plugin:{LEGACY_COLLECTION_PLUGIN_ID}"
COLLECTION_RULE_MANAGEABLE_OWNERS = (COLLECTION_RULE_FIELD_OWNER, LEGACY_COLLECTION_PLUGIN_OWNER)


def _plugin_owner(plugin_id: str) -> str:
    return f"plugin:{plugin_id}"


def _validate_expected_revision(expected_revision: int) -> None:
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision 必须是非负整数")


def _execute_plugin_patch(
    model: type[Model],
    row_id: int,
    plugin_id: str,
    fields: dict[str, Any],
    expected_revision: int,
    *,
    extra_where: str = "",
) -> bool:
    """Movie / Actor 共用的插件乐观并发条件 UPDATE。"""
    owner = _plugin_owner(plugin_id)
    assignments = ", ".join(f"{name} = %s" for name in fields)
    owner_conditions = " AND ".join(
        "(field_owners->>%s IS NULL OR field_owners->>%s = %s)" for _ in fields
    )
    params: list[Any] = [
        *fields.values(),
        json.dumps({name: owner for name in fields}, ensure_ascii=False),
        row_id,
        expected_revision,
    ]
    for name in fields:
        params.extend((name, name, owner))
    cursor = model._meta.database.execute_sql(
        f"""
        UPDATE {model._meta.table_name}
        SET {assignments},
            field_owners = field_owners || %s::jsonb,
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s
          AND mutation_revision = %s
          AND {owner_conditions}
          {extra_where}
        """,
        params,
    )
    return cursor.rowcount == 1


def _execute_release_plugin_owners(
    model: type[Model],
    plugin_id: str,
    tracked_fields: frozenset[str],
    fields: tuple[str, ...] | None,
    *,
    invalid_message: str,
) -> int:
    """管理员释放插件归属并递增 revision，确保释放前取得的快照不能再命中写条件。"""
    if fields is not None:
        if not fields:
            raise ValueError("fields 不能为空")
        invalid = set(fields) - set(tracked_fields)
        if invalid:
            raise ValueError(f"{invalid_message}: {sorted(invalid)}")
    condition = "value = %s"
    params: list[Any] = [_plugin_owner(plugin_id)]
    if fields is not None:
        condition += f" AND key IN ({', '.join('%s' for _ in fields)})"
        params.extend(fields)
    cursor = model._meta.database.execute_sql(
        f"""
        UPDATE {model._meta.table_name}
        SET field_owners = (
                SELECT COALESCE(jsonb_object_agg(key, value), '{{}}'::jsonb)
                FROM jsonb_each_text(field_owners)
                WHERE NOT ({condition})
            ),
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE EXISTS (
            SELECT 1 FROM jsonb_each_text(field_owners) WHERE {condition}
        )
        """,
        [*params, *params],
    )
    return cursor.rowcount


def _validate_movie_fields(fields: dict[str, Any], *, allow_none: bool = False) -> None:
    if not fields:
        raise ValueError("fields 不能为空")
    invalid = set(fields) - set(PROTECTED_MOVIE_FIELDS)
    if invalid:
        raise ValueError(f"非受保护字段: {sorted(invalid)}")
    for name, value in fields.items():
        expected_type = MOVIE_FIELD_CODECS.get(name)
        if expected_type is None:
            continue
        if value is None:
            if not allow_none:
                raise ValueError(
                    f"字段 {name} 值类型错误: 期望 {expected_type.__name__}"
                )
            continue
        if not isinstance(value, expected_type):
            raise ValueError(  # noqa: TRY004 - 插件字段校验已公开为 ValueError
                f"字段 {name} 值类型错误: 期望 {expected_type.__name__}"
            )


def patch_movie_plugin(
    movie_id: int,
    plugin_id: str,
    fields: dict[str, Any],
    expected_revision: int,
) -> bool:
    """插件写影片字段：字段无主或归属自己且 revision 匹配才落库；屏蔽已订阅影片返回 False。"""
    _validate_movie_fields(fields)
    _validate_expected_revision(expected_revision)
    extra_where = (
        "AND NOT is_subscribed" if fields.get("is_blacklisted") is True else ""
    )
    return _execute_plugin_patch(
        Movie, movie_id, plugin_id, fields, expected_revision, extra_where=extra_where
    )


def update_movie_host_unowned(movie_id: int, fields: dict[str, Any]) -> int:
    """宿主按字段级独立更新未接管影片字段；仅值真正变化时递增 revision 并刷新 updated_at。"""
    _validate_movie_fields(fields, allow_none=True)
    assignments = ", ".join(
        f"{name} = CASE WHEN field_owners->>%s IS NULL THEN %s ELSE {name} END"
        for name in fields
    )
    revision_terms = " + ".join(
        f"(CASE WHEN field_owners->>%s IS NULL AND {name} IS DISTINCT FROM %s"
        f" THEN 1 ELSE 0 END)"
        for name in fields
    )
    changed_terms = " OR ".join(
        f"(field_owners->>%s IS NULL AND {name} IS DISTINCT FROM %s)"
        for name in fields
    )
    field_pairs = [item for pair in fields.items() for item in pair]
    params = [*field_pairs, *field_pairs, *field_pairs, movie_id]
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET {assignments},
            mutation_revision = mutation_revision + ({revision_terms}),
            updated_at = CASE WHEN {changed_terms} THEN now() ELSE updated_at END
        WHERE id = %s
        """,
        params,
    )
    return cursor.rowcount


def apply_movie_nfo_updates(
    locked_movie: Movie,
    fields: dict[str, Any],
    *,
    relation_fields: Sequence[str] = (),
    lock_owner: bool,
) -> bool:
    """在已持 FOR UPDATE 行锁的影片上写回 NFO 字段与关系归属，仅覆盖无主或 host:nfo。"""
    if fields:
        _validate_movie_fields(fields, allow_none=True)
    allowed_relations = MOVIE_IMAGE_FIELDS | {MOVIE_ACTOR_LIST_FIELD}
    unique_relations = list(dict.fromkeys(relation_fields))
    invalid_relations = set(unique_relations) - allowed_relations
    if invalid_relations:
        raise ValueError(f"非 NFO 关系/图片字段: {sorted(invalid_relations)}")

    owners = dict(locked_movie.field_owners or {})
    value_updates: dict[str, Any] = {}
    changed = False

    def _sync_owner(field_name: str) -> None:
        nonlocal changed
        if lock_owner:
            if owners.get(field_name) != NFO_FIELD_OWNER:
                owners[field_name] = NFO_FIELD_OWNER
                changed = True
        elif owners.get(field_name) == NFO_FIELD_OWNER:
            owners.pop(field_name, None)
            changed = True

    for name, value in fields.items():
        if owners.get(name) not in (None, NFO_FIELD_OWNER):
            continue
        if getattr(locked_movie, name) != value:
            value_updates[name] = value
            changed = True
        _sync_owner(name)

    for name in unique_relations:
        if owners.get(name) not in (None, NFO_FIELD_OWNER):
            continue
        _sync_owner(name)

    if not changed:
        return False

    set_clauses = [f"{name} = %s" for name in value_updates]
    params: list[Any] = list(value_updates.values())
    set_clauses.extend(
        (
            "field_owners = %s::jsonb",
            "mutation_revision = mutation_revision + 1",
            "updated_at = now()",
        )
    )
    params.extend((json.dumps(owners, ensure_ascii=False), locked_movie.id))
    Movie._meta.database.execute_sql(
        f"UPDATE {Movie._meta.table_name} SET {', '.join(set_clauses)} WHERE id = %s",
        params,
    )
    for name, value in value_updates.items():
        setattr(locked_movie, name, value)
    locked_movie.field_owners = owners
    return True


def update_movie_host_translation(
    movie_id: int,
    fields: dict[str, str],
    *,
    allow_takeover_legacy_plugin: bool = False,
) -> bool:
    """内置翻译写回标题/简介并记为 host:translation；永不覆盖人工或 NFO 归属。"""
    allowed_fields = frozenset({"title", "summary"})
    if not fields or (set(fields) - allowed_fields):
        raise ValueError("内置翻译仅允许写回 title 或 summary")
    _validate_movie_fields(fields)

    allowed_owners = [TRANSLATION_FIELD_OWNER]
    if allow_takeover_legacy_plugin:
        allowed_owners.append(LEGACY_TRANSLATE_PLUGIN_OWNER)

    owner_placeholders = ", ".join("%s" for _ in allowed_owners)
    assignments = ", ".join(f"{name} = %s" for name in fields)
    owner_conditions = " AND ".join(
        f"(field_owners->>%s IS NULL OR field_owners->>%s IN ({owner_placeholders}))"
        for _ in fields
    )
    owner_payload = json.dumps(
        {name: TRANSLATION_FIELD_OWNER for name in fields}, ensure_ascii=False
    )
    params: list[Any] = [*fields.values(), owner_payload, movie_id]
    for name in fields:
        params.extend((name, name, *allowed_owners))
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET {assignments},
            field_owners = field_owners || %s::jsonb,
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s
          AND {owner_conditions}
        """,
        params,
    )
    return cursor.rowcount == 1


def update_movie_host_manual(movie_ids: list[int], fields: dict[str, Any]) -> int:
    """人工写入受保护影片字段并取得宿主人工 owner，可覆盖插件归属。"""
    _validate_movie_fields(fields, allow_none=True)
    if not movie_ids:
        return 0
    assignments = ", ".join(f"{name} = %s" for name in fields)
    placeholders = ", ".join("%s" for _ in movie_ids)
    owner_payload = json.dumps(
        {name: MANUAL_MOVIE_FIELD_OWNER for name in fields}, ensure_ascii=False
    )
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET {assignments},
            field_owners = field_owners || %s::jsonb,
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id IN ({placeholders})
        """,
        [*fields.values(), owner_payload, *movie_ids],
    )
    return cursor.rowcount


def apply_movie_collection_rule_mark(movie_ids: list[int], *, is_collection: bool) -> list[int]:
    """内置合集规则批量写合集状态：绝不覆盖人工或第三方插件归属，返回实际变更的 movie.id。"""
    unique_ids = list(dict.fromkeys(movie_ids))
    if not unique_ids:
        return []
    id_ph = ", ".join(["%s"] * len(unique_ids))
    owner_ph = ", ".join(["%s"] * len(COLLECTION_RULE_MANAGEABLE_OWNERS))
    guard = f"(field_owners->>'is_collection' IS NULL OR field_owners->>'is_collection' IN ({owner_ph}))"
    if is_collection:
        set_sql = "is_collection = TRUE, field_owners = field_owners || %s::jsonb"
        diff_sql = "(is_collection IS DISTINCT FROM TRUE OR field_owners->>'is_collection' IS DISTINCT FROM %s)"
        params: list[Any] = [json.dumps({"is_collection": COLLECTION_RULE_FIELD_OWNER}), *unique_ids, *COLLECTION_RULE_MANAGEABLE_OWNERS, COLLECTION_RULE_FIELD_OWNER]
    else:
        set_sql = "is_collection = FALSE, field_owners = field_owners - 'is_collection'"
        diff_sql = "(is_collection IS DISTINCT FROM FALSE OR field_owners ? 'is_collection')"
        params = [*unique_ids, *COLLECTION_RULE_MANAGEABLE_OWNERS]
    cur = Movie._meta.database.execute_sql(
        f"UPDATE {Movie._meta.table_name} SET {set_sql}, mutation_revision = mutation_revision + 1, updated_at = now() "
        f"WHERE id IN ({id_ph}) AND {guard} AND {diff_sql} RETURNING id",
        params,
    )
    return [row[0] for row in cur.fetchall()]


def update_movie_host_metadata_override(movie_id: int, fields: dict[str, Any]) -> int:
    """手动刮削显式覆盖受保护元数据字段，并释放对应字段 owner 回到宿主自动管理。"""
    _validate_movie_fields(fields, allow_none=True)
    assignments = ", ".join(f"{name} = %s" for name in fields)
    field_keys = list(fields.keys())
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET {assignments},
            field_owners = field_owners - %s::text[],
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s
        """,
        [*fields.values(), field_keys, movie_id],
    )
    return cursor.rowcount


def release_movie_image_owners(movie_id: int, fields: tuple[str, ...] | list[str]) -> int:
    """手动刮削覆盖图片槽位后摘除对应图片 owner，便于后续继续维护。"""
    unique_fields = list(dict.fromkeys(fields))
    if not unique_fields:
        return 0
    invalid = set(unique_fields) - MOVIE_IMAGE_FIELDS
    if invalid:
        raise ValueError(f"非图片字段: {sorted(invalid)}")
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET field_owners = field_owners - %s::text[],
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s
        """,
        [unique_fields, movie_id],
    )
    return cursor.rowcount


def take_movie_actor_list_ownership(movie_id: int) -> bool:
    """用户编辑演员表后取得人工 owner，后续自动刷新不再替换关联。"""
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET field_owners = field_owners || %s::jsonb,
            updated_at = now()
        WHERE id = %s
        """,
        (json.dumps({MOVIE_ACTOR_LIST_FIELD: MANUAL_MOVIE_FIELD_OWNER}), movie_id),
    )
    return cursor.rowcount == 1


def release_movie_actor_list_ownership(movie_id: int) -> bool:
    """恢复自动管理：摘掉演员表 owner，下一次元数据刷新可重新同步。"""
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET field_owners = field_owners - %s,
            updated_at = now()
        WHERE id = %s
        """,
        (MOVIE_ACTOR_LIST_FIELD, movie_id),
    )
    return cursor.rowcount == 1


def release_movie_plugin_owners(
    plugin_id: str,
    fields: tuple[str, ...] | None = None,
) -> int:
    return _execute_release_plugin_owners(
        Movie,
        plugin_id,
        MOVIE_OWNER_TRACKED_FIELDS,
        fields,
        invalid_message="非受保护字段或图片",
    )


def _take_movie_image_owner(
    movie_id: int,
    plugin_id: str,
    field: str,
    expected_revision: int,
    *,
    image_id: int | None = None,
) -> bool:
    if field not in MOVIE_IMAGE_FIELDS:
        raise ValueError(f"非图片字段: {field}")
    _validate_expected_revision(expected_revision)
    owner = _plugin_owner(plugin_id)
    set_clauses = ["field_owners = field_owners || %s::jsonb"]
    params: list[Any] = [json.dumps({field: owner}, ensure_ascii=False)]
    if image_id is not None:
        set_clauses.insert(0, "cover_image_id = %s")
        params.insert(0, image_id)
    params.extend((movie_id, expected_revision, field, field, owner))
    cursor = Movie._meta.database.execute_sql(
        f"""
        UPDATE {Movie._meta.table_name}
        SET {", ".join(set_clauses)},
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s
          AND mutation_revision = %s
          AND (field_owners->>%s IS NULL OR field_owners->>%s = %s)
        """,
        params,
    )
    return cursor.rowcount == 1


def replace_movie_cover_image(
    movie_id: int, plugin_id: str, image_id: int, expected_revision: int
) -> bool:
    return _take_movie_image_owner(
        movie_id, plugin_id, "cover_image", expected_revision, image_id=image_id
    )


def take_movie_plot_images_ownership(
    movie_id: int, plugin_id: str, expected_revision: int
) -> bool:
    return _take_movie_image_owner(
        movie_id, plugin_id, "plot_images", expected_revision
    )


def _normalize_actor_fields(fields: dict[str, Any]) -> dict[str, Any]:
    if not fields or set(fields) - PROTECTED_ACTOR_FIELDS:
        raise ValueError("fields 必须是非空的演员资料字段集合")
    normalized = dict(fields)
    for name, value in fields.items():
        if value is None:
            if name in ACTOR_FIELD_ALLOWED_VALUES:
                raise ValueError(
                    f"字段 {name} 值必须是 {sorted(ACTOR_FIELD_ALLOWED_VALUES[name])}"
                )
            continue
        expected = ACTOR_FIELD_CODECS[name]
        if expected is date and isinstance(value, str):
            try:
                value = date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError("birthday 必须是 YYYY-MM-DD 日期") from exc
            if value.isoformat() != fields[name]:
                raise ValueError("birthday 必须是 YYYY-MM-DD 日期")
            normalized[name] = value
        if type(value) is not expected:
            raise ValueError(f"字段 {name} 值类型错误: 期望 {expected.__name__}")
        allowed_values = ACTOR_FIELD_ALLOWED_VALUES.get(name)
        if allowed_values is not None and value not in allowed_values:
            raise ValueError(f"字段 {name} 值必须是 {sorted(allowed_values)}")
        if allowed_values is None and expected is int and not 1 <= value <= 2147483647:
            raise ValueError(f"字段 {name} 必须是正整数厘米值")
        if expected is str and (not value.strip() or len(value) > 255):
            raise ValueError(
                f"字段 {name} 必须是 1 到 255 字符的非空文本；清空请传 None"
            )
    return normalized


def patch_actor_plugin(
    actor_id: int,
    plugin_id: str,
    fields: dict[str, Any],
    expected_revision: int,
) -> bool:
    """任一字段归属或版本不匹配时整次零修改；None 显式清空并保留归属。"""
    fields = _normalize_actor_fields(fields)
    _validate_expected_revision(expected_revision)
    return _execute_plugin_patch(
        Actor, actor_id, plugin_id, fields, expected_revision
    )


def update_actor_host_source(
    actor_id: int,
    fields: dict[str, Any],
    *,
    owner: str = HOST_METADATA_FIELD_OWNER,
) -> bool:
    """宿主权威来源更新演员字段；可替换插件 owner，但不覆盖人工 owner。"""
    fields = _normalize_actor_fields(fields)
    if (
        not isinstance(owner, str)
        or not owner.startswith("host:")
        or owner == MANUAL_ACTOR_FIELD_OWNER
    ):
        raise ValueError("owner 必须是非人工的宿主来源 owner")
    assignments = ", ".join(f"{name} = %s" for name in fields)
    owner_conditions = " AND ".join(
        "(field_owners->>%s IS NULL OR field_owners->>%s <> %s)" for _ in fields
    )
    changed_conditions = " OR ".join(
        f"({name} IS DISTINCT FROM %s OR field_owners->>%s IS DISTINCT FROM %s)"
        for name in fields
    )
    params: list[Any] = [
        *fields.values(),
        json.dumps({name: owner for name in fields}, ensure_ascii=False),
        actor_id,
    ]
    for name in fields:
        params.extend((name, name, MANUAL_ACTOR_FIELD_OWNER))
    for name, value in fields.items():
        params.extend((value, name, owner))
    cursor = Actor._meta.database.execute_sql(
        f"""
        UPDATE {Actor._meta.table_name}
        SET {assignments},
            field_owners = field_owners || %s::jsonb,
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s AND {owner_conditions} AND ({changed_conditions})
        """,
        params,
    )
    return cursor.rowcount == 1


def update_actor_host_manual(
    actor_id: int,
    changes: dict[str, Any],
    *,
    tracked_fields: set[str],
) -> bool:
    """人工修改演员资料（可含非受保护的身份字段与受保护标量字段）。"""
    assignments = [f"{field} = %s" for field in changes]
    params: list[Any] = list(changes.values())
    if tracked_fields:
        assignments.append("field_owners = field_owners || %s::jsonb")
        params.append(
            json.dumps(
                {field: MANUAL_ACTOR_FIELD_OWNER for field in tracked_fields},
                ensure_ascii=False,
            )
        )
        assignments.append("mutation_revision = mutation_revision + 1")
    assignments.append("updated_at = now()")
    params.append(actor_id)
    cursor = Actor._meta.database.execute_sql(
        f"UPDATE {Actor._meta.table_name} SET {', '.join(assignments)} WHERE id = %s",
        params,
    )
    return cursor.rowcount == 1


def apply_actor_merge_target_update(
    target_id: int,
    *,
    base_updates: dict[str, Any],
    field_updates: dict[str, Any],
    owner_updates: dict[str, str],
) -> None:
    """演员合并落库：同语句更新基础字段、回填受保护字段、owner 与版本号。"""
    assignments = [f"{field} = %s" for field in base_updates]
    params: list[Any] = list(base_updates.values())
    for field, value in field_updates.items():
        assignments.append(f"{field} = %s")
        params.append(value)
    if owner_updates:
        assignments.append("field_owners = field_owners || %s::jsonb")
        params.append(json.dumps(owner_updates, ensure_ascii=False))
    if field_updates or "profile_image_override" in owner_updates:
        assignments.append("mutation_revision = mutation_revision + 1")
    assignments.append("updated_at = now()")
    params.append(target_id)
    Actor._meta.database.execute_sql(
        f"UPDATE {Actor._meta.table_name} SET {', '.join(assignments)} WHERE id = %s",
        params,
    )


def release_actor_plugin_owners(
    plugin_id: str, fields: tuple[str, ...] | None = None
) -> int:
    return _execute_release_plugin_owners(
        Actor,
        plugin_id,
        ACTOR_OWNER_TRACKED_FIELDS,
        fields,
        invalid_message="fields 必须是非空的演员资料或头像字段集合",
    )


def write_actor_profile_image_override(
    actor_id: int,
    *,
    image_id: int | None,
    plugin_id: str | None = None,
    owner: str | None = None,
    expected_revision: int | None = None,
) -> bool:
    """头像覆盖列与 ``field_owners`` 键的统一写入。"""
    if expected_revision is not None:
        _validate_expected_revision(expected_revision)
    resolved_owner = _plugin_owner(plugin_id) if plugin_id is not None else owner
    if image_id is not None:
        assignments = (
            "profile_image_override_id = %s, "
            "field_owners = field_owners || %s::jsonb"
        )
        params: list[Any] = [
            image_id,
            json.dumps({"profile_image_override": resolved_owner}, ensure_ascii=False),
        ]
    else:
        assignments = (
            "profile_image_override_id = NULL, "
            "field_owners = field_owners - 'profile_image_override'"
        )
        params = []
    params.append(actor_id)
    conditions = ""
    if expected_revision is not None:
        conditions = " AND mutation_revision = %s"
        params.append(expected_revision)
        if image_id is not None:
            conditions += (
                " AND ((profile_image_override_id IS NULL"
                " AND field_owners->>'profile_image_override' IS NULL)"
                " OR field_owners->>'profile_image_override' = %s)"
            )
        else:
            conditions += " AND field_owners->>'profile_image_override' = %s"
        params.append(resolved_owner)
    cursor = Actor._meta.database.execute_sql(
        f"""
        UPDATE {Actor._meta.table_name}
        SET {assignments},
            mutation_revision = mutation_revision + 1,
            updated_at = now()
        WHERE id = %s{conditions}
        """,
        params,
    )
    return cursor.rowcount == 1
