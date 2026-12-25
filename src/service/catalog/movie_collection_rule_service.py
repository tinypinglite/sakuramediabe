"""内置合集影片判定规则服务（DB 单例、入库即时判定、前缀快捷应用与全库双向重算）。"""

from __future__ import annotations

import json
import operator
import re
from collections.abc import Iterable
from functools import reduce
from typing import Any

from loguru import logger
from peewee import JOIN, SQL, NodeList, fn

from src.common.errors import ApiError
from src.common.movie_numbers import normalize_movie_number
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import Movie, MovieCollectionRuleSettings, MovieTag, Tag, get_database
from src.schema.catalog.movies import (
    MovieCollectionPrefixAddResource,
    MovieCollectionPrefixPreviewResource,
    MovieCollectionRuleSettingsResource,
    MovieCollectionRuleSettingsUpdateRequest,
    MovieCollectionRuleSettingsUpdateResponse,
)
from src.service.catalog.ownership_gateway import (
    COLLECTION_RULE_FIELD_OWNER,
    COLLECTION_RULE_MANAGEABLE_OWNERS,
    apply_movie_collection_rule_mark,
)
from src.service.system.activity.task_execution import raise_if_task_cancelled

MOVIE_COLLECTION_RECALCULATE_TASK_KEY = "movie_collection_recalculate"
_CONTROLLABLE_OWNERS = {None, *COLLECTION_RULE_MANAGEABLE_OWNERS}
_PAGE_SIZE = 500
_MAX_TOKEN_LEN = 64
_MAX_RECALCULATE_PASSES = 3
_NUMERIC_NUMBER_PATTERN = re.compile(r"^\d+[-_]\d+$")


def normalize_number_prefix(raw: str) -> str:
    return (raw or "").strip().upper().replace(" ", "").replace("_", "-").rstrip("-")


def _normalize_number_suffix(raw: str) -> str:
    # 保留下划线以兼容纯数字无码番号（如 072625_001）；非纯数字番号匹配时再统一分隔符。
    return (raw or "").strip().upper().replace(" ", "")


def normalize_rule_tokens(
    values: Iterable[Any], kind: str, *, strict: bool = True
) -> list[str]:
    if kind == "prefix":
        normalizer = normalize_number_prefix
    elif kind == "suffix":
        normalizer = _normalize_number_suffix
    else:
        normalizer = str.strip

    fold = kind == "tag"
    seen: dict[str, str] = {}
    for item in values:
        token = normalizer(str(item))
        if not token:
            continue
        if len(token) > _MAX_TOKEN_LEN:
            if strict:
                raise ApiError(
                    422,
                    "invalid_collection_rule_settings",
                    translate("errors.collection_rule_invalid"),
                )
            continue
        key = token.casefold() if fold else token
        seen.setdefault(key, token)
    return sorted(seen.values(), key=str.casefold if fold else None)


def matches_number_prefix(movie_number: str, prefix: str) -> bool:
    """按边界匹配前缀，避免短前缀误杀长厂牌（如 ID 与 IDOL-001、T28 与 T280-001）。"""
    num = normalize_movie_number(movie_number)
    norm = normalize_number_prefix(prefix)
    if not num or not norm:
        return False
    if num == norm:
        return True
    if not num.startswith(norm):
        return False
    next_char = num[len(norm)]
    if norm[-1].isdigit():
        return not next_char.isalnum()
    return not ("A" <= next_char <= "Z")


def _matches_number_suffix(normalized_number: str, suffix: str) -> bool:
    if not suffix:
        return False
    if _NUMERIC_NUMBER_PATTERN.fullmatch(normalized_number):
        return normalized_number.endswith(suffix)
    return normalized_number.endswith(suffix.replace("_", "-"))


def _matches_rules(
    movie_number: str,
    duration_minutes: int | None,
    tags: Iterable[str],
    row: MovieCollectionRuleSettings,
) -> bool:
    if (
        row.duration_threshold_minutes is not None
        and (duration_minutes or 0) >= row.duration_threshold_minutes
    ):
        return True
    num = normalize_movie_number(movie_number)
    if num and (
        any(matches_number_prefix(num, prefix) for prefix in (row.number_prefixes or ()))
        or any(
            _matches_number_suffix(num, suffix)
            for suffix in (row.number_suffixes or ())
        )
    ):
        return True
    folded_tags = {tag.casefold() for tag in (row.tag_names or ())}
    return bool(folded_tags) and any(
        (tag or "").strip().casefold() in folded_tags for tag in tags
    )


def _rule_snapshot(row: MovieCollectionRuleSettings) -> tuple[Any, ...]:
    return (
        row.duration_threshold_minutes,
        tuple(row.number_prefixes or ()),
        tuple(row.number_suffixes or ()),
        tuple(row.tag_names or ()),
    )


def _get_row(*, for_update: bool = False) -> MovieCollectionRuleSettings:
    query = MovieCollectionRuleSettings.select().where(
        MovieCollectionRuleSettings.id == 1
    )
    if for_update:
        query = query.for_update()
    row = query.get_or_none()
    if row is not None:
        return row
    # 使用 ON CONFLICT DO NOTHING 避免在调用方外层 atomic() 事务中触发 IntegrityError 导致整笔事务中止。
    now = utc_now_for_db()
    get_database().execute_sql(
        "INSERT INTO movie_collection_rule_settings ("
        "id, duration_threshold_minutes, number_prefixes, number_suffixes, "
        "tag_names, created_at, updated_at"
        ") VALUES (1, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        [
            MovieCollectionRuleSettings.DEFAULT_DURATION_THRESHOLD_MINUTES,
            json.dumps(list(MovieCollectionRuleSettings.DEFAULT_NUMBER_PREFIXES)),
            "[]",
            "[]",
            now,
            now,
        ],
    )
    return query.get()


def get_settings_resource(
    row: MovieCollectionRuleSettings | None = None,
) -> MovieCollectionRuleSettingsResource:
    resolved = row or _get_row()
    return MovieCollectionRuleSettingsResource(
        duration_threshold_minutes=resolved.duration_threshold_minutes,
        number_prefixes=list(resolved.number_prefixes or ()),
        number_suffixes=list(resolved.number_suffixes or ()),
        tag_names=list(resolved.tag_names or ()),
    )


def update_settings(
    payload: MovieCollectionRuleSettingsUpdateRequest,
) -> MovieCollectionRuleSettingsUpdateResponse:
    fields = payload.model_fields_set
    with get_database().atomic():
        row = _get_row(for_update=True)
        before = _rule_snapshot(row)
        if "duration_threshold_minutes" in fields:
            row.duration_threshold_minutes = payload.duration_threshold_minutes
        for attr, kind in (
            ("number_prefixes", "prefix"),
            ("number_suffixes", "suffix"),
            ("tag_names", "tag"),
        ):
            if attr in fields:
                raw_values = getattr(payload, attr)
                setattr(row, attr, normalize_rule_tokens(raw_values, kind))
        changed = _rule_snapshot(row) != before
        if changed:
            row.save(
                only=[
                    MovieCollectionRuleSettings.duration_threshold_minutes,
                    MovieCollectionRuleSettings.number_prefixes,
                    MovieCollectionRuleSettings.number_suffixes,
                    MovieCollectionRuleSettings.tag_names,
                ]
            )

    queued = False
    if changed:
        from src.service.system import task_queue_service
        from src.service.system.language_service import task_language_scope

        try:
            with task_language_scope():
                queued = (
                    task_queue_service.enqueue(
                        task_key=MOVIE_COLLECTION_RECALCULATE_TASK_KEY,
                        task_name=translate("tasks.movie_collection_recalculate.name"),
                        trigger_type="manual",
                        conflict="skip",
                    )
                    is not None
                )
        except Exception:
            logger.warning("触发合集规则全库重算任务入队失败", exc_info=True)

    return MovieCollectionRuleSettingsUpdateResponse(
        duration_threshold_minutes=row.duration_threshold_minutes,
        number_prefixes=list(row.number_prefixes or ()),
        number_suffixes=list(row.number_suffixes or ()),
        tag_names=list(row.tag_names or ()),
        recalculation_queued=queued,
    )


def _escape_like_prefix(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _query_by_prefix(raw: str) -> tuple[str, list[Movie]]:
    prefix = normalize_number_prefix(raw)
    if not prefix or len(prefix) > _MAX_TOKEN_LEN:
        raise ApiError(
            422,
            "invalid_collection_rule_prefix",
            translate("errors.collection_rule_invalid"),
        )
    variants = sorted({prefix, prefix.replace("-", "_")})
    conditions = [
        NodeList(
            (
                fn.UPPER(Movie.movie_number),
                SQL("LIKE %s ESCAPE '\\'", [_escape_like_prefix(variant)]),
            )
        )
        for variant in variants
    ]
    rows = (
        Movie.select(
            Movie.id,
            Movie.movie_number,
            Movie.is_collection,
            Movie.field_owners,
        )
        .where(reduce(operator.or_, conditions))
        .order_by(Movie.id)
    )
    return prefix, [m for m in rows if matches_number_prefix(m.movie_number, prefix)]


def preview_prefix(raw_prefix: str) -> MovieCollectionPrefixPreviewResource:
    prefix, matched = _query_by_prefix(raw_prefix)
    already_collection = sum(1 for movie in matched if movie.is_collection)
    skipped_owned = sum(
        1
        for movie in matched
        if not movie.is_collection
        and (movie.field_owners or {}).get("is_collection") not in _CONTROLLABLE_OWNERS
    )
    return MovieCollectionPrefixPreviewResource(
        prefix=prefix,
        already_exists=prefix in (_get_row().number_prefixes or ()),
        matched_total=len(matched),
        will_mark_count=len(matched) - already_collection - skipped_owned,
        already_collection_count=already_collection,
        skipped_owned_count=skipped_owned,
    )


def add_prefix(raw_prefix: str) -> MovieCollectionPrefixAddResource:
    with get_database().atomic():
        prefix, matched = _query_by_prefix(raw_prefix)
        row = _get_row(for_update=True)
        prefixes = list(row.number_prefixes or ())
        if prefix not in prefixes:
            row.number_prefixes = sorted([*prefixes, prefix])
            row.save(only=[MovieCollectionRuleSettings.number_prefixes])

        candidates = {
            movie.id: movie.movie_number
            for movie in matched
            if not movie.is_collection
            and (movie.field_owners or {}).get("is_collection")
            in _CONTROLLABLE_OWNERS
        }
        apply_ids = [
            movie.id
            for movie in matched
            if (owner := (movie.field_owners or {}).get("is_collection"))
            in _CONTROLLABLE_OWNERS
            and (not movie.is_collection or owner != COLLECTION_RULE_FIELD_OWNER)
        ]
        applied = set(apply_movie_collection_rule_mark(apply_ids, is_collection=True))
        updated = [
            movie_number
            for movie_id, movie_number in candidates.items()
            if movie_id in applied
        ]
    return MovieCollectionPrefixAddResource(
        prefix=prefix,
        updated_count=len(updated),
        updated_movie_numbers=updated,
    )


def evaluate_and_apply_for_movie(movie: Movie) -> bool:
    owners = dict(movie.field_owners or {})
    owner = owners.get("is_collection")
    if owner not in _CONTROLLABLE_OWNERS:
        return False

    row = _get_row()
    tags = (
        [
            tag.name
            for tag in Tag.select(Tag.name)
            .join(MovieTag, JOIN.INNER, on=(MovieTag.tag == Tag.id))
            .where(MovieTag.movie == movie.id)
        ]
        if row.tag_names
        else ()
    )
    matched = _matches_rules(movie.movie_number, movie.duration_minutes, tags, row)
    already_synced = matched == movie.is_collection and (
        owner == COLLECTION_RULE_FIELD_OWNER if matched else owner is None
    )
    if already_synced or not apply_movie_collection_rule_mark(
        [movie.id], is_collection=matched
    ):
        return False

    movie.is_collection = matched
    if matched:
        owners["is_collection"] = COLLECTION_RULE_FIELD_OWNER
    else:
        owners.pop("is_collection", None)
    movie.field_owners = owners
    return True


def _report_progress(
    reporter: Any,
    *,
    current: int,
    total: int,
    text: str,
    stats: dict[str, int],
    force: bool = False,
) -> None:
    if reporter is None:
        return
    reporter.progress_callback(
        {
            "current": current,
            "total": total,
            "text": text,
            "summary_patch": dict(stats),
            "force": force,
        }
    )


def recalculate_all_movies(reporter: Any = None) -> dict[str, int]:
    """全库双向重算：命中标合集，不再命中且归属规则的自动还原单体，永不覆盖人工标记。"""
    stats = {
        "total": 0,
        "scanned": 0,
        "marked_collection": 0,
        "restored_single": 0,
        "skipped_owned": 0,
    }
    for _pass in range(_MAX_RECALCULATE_PASSES):
        row = _get_row()
        snapshot = _rule_snapshot(row)
        total = Movie.select().count()
        stats["total"] = total
        pass_scanned = 0
        after_id = 0

        while True:
            raise_if_task_cancelled(reporter)
            page = list(
                Movie.select(
                    Movie.id,
                    Movie.movie_number,
                    Movie.duration_minutes,
                    Movie.is_collection,
                    Movie.field_owners,
                )
                .where(Movie.id > after_id)
                .order_by(Movie.id)
                .limit(_PAGE_SIZE)
            )
            if not page:
                break

            tags_by_id: dict[int, list[str]] = {}
            if row.tag_names:
                tag_rows = (
                    MovieTag.select(MovieTag.movie_id, Tag.name)
                    .join(Tag, JOIN.INNER, on=(MovieTag.tag == Tag.id))
                    .where(MovieTag.movie.in_([movie.id for movie in page]))
                    .tuples()
                )
                for movie_id, tag_name in tag_rows:
                    tags_by_id.setdefault(movie_id, []).append(tag_name)

            mark_ids: list[int] = []
            restore_ids: list[int] = []
            was_single: set[int] = set()
            was_collection: set[int] = set()
            for movie in page:
                pass_scanned += 1
                matched = _matches_rules(
                    movie.movie_number,
                    movie.duration_minutes,
                    tags_by_id.get(movie.id, ()),
                    row,
                )
                owner = (movie.field_owners or {}).get("is_collection")
                if matched == movie.is_collection and (
                    owner == COLLECTION_RULE_FIELD_OWNER if matched else owner is None
                ):
                    continue
                if owner not in _CONTROLLABLE_OWNERS:
                    stats["skipped_owned"] += 1
                elif matched:
                    mark_ids.append(movie.id)
                    if not movie.is_collection:
                        was_single.add(movie.id)
                else:
                    restore_ids.append(movie.id)
                    if movie.is_collection:
                        was_collection.add(movie.id)

            stats["marked_collection"] += len(
                set(apply_movie_collection_rule_mark(mark_ids, is_collection=True))
                & was_single
            )
            stats["restored_single"] += len(
                set(apply_movie_collection_rule_mark(restore_ids, is_collection=False))
                & was_collection
            )
            stats["scanned"] = pass_scanned
            _report_progress(
                reporter,
                current=pass_scanned,
                total=total,
                text=translate(
                    "tasks.movie_collection_recalculate.progress.running",
                    current=pass_scanned,
                    total=total,
                    marked=stats["marked_collection"],
                    restored=stats["restored_single"],
                ),
                stats=stats,
            )
            after_id = page[-1].id

        # 扫描期间若用户再次修改了规则，在本次任务内自动补跑一轮，避免 conflict="skip" 丢重算。
        if _rule_snapshot(_get_row()) == snapshot:
            break

    _report_progress(
        reporter,
        current=stats["scanned"],
        total=stats["total"],
        text=translate(
            "tasks.movie_collection_recalculate.progress.completed",
            total=stats["scanned"],
            marked=stats["marked_collection"],
            restored=stats["restored_single"],
            skipped=stats["skipped_owned"],
        ),
        stats=stats,
        force=True,
    )
    return stats
