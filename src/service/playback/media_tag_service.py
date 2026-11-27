"""媒体文件自动标签规则管理、手工接管与全量重算任务。"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import peewee
from loguru import logger
from peewee import JOIN, fn

from src.common.errors import ApiError
from src.i18n import translate
from src.model import Media, MediaMediaTag, MediaTag, get_database
from src.schema.common.media_tags import MediaTagBriefResource
from src.schema.playback.media_tags import (
    MediaTagAssignmentResource,
    MediaTagPreviewMatchResource,
    MediaTagResource,
    MediaTagUpsertRequest,
)
from src.service.helpers import (
    build_ordered_expressions,
    ensure_unique_name,
    require_by_id,
    resolve_sort_expression,
)
from src.service.playback.operation_locks import (
    MEDIA_LOCK,
    MediaOperationBusy,
    media_operation_lock,
)

MEDIA_TAG_RETAG_TASK_KEY = "media_tag_retag"


@dataclass(frozen=True, slots=True)
class MediaTagRule:
    tag_id: int
    name: str
    include_terms: tuple[str, ...]
    exclude_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MediaTagMatch:
    tag_id: int
    name: str
    matched_term: str


def normalize_media_tag_text(value: str | None) -> str:
    return unicodedata.normalize("NFKC", value or "").casefold()


def _normalized_term_key(value: str) -> str:
    return normalize_media_tag_text(value.strip())


def _normalize_terms(
    terms: Iterable[str],
    *,
    field_name: str,
    required: bool = False,
) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_term in terms:
        term = str(raw_term).strip()
        if not term:
            raise ApiError(
                422,
                "invalid_media_tag_filter",
                "媒体标签词条不能为空",
                {field_name: list(terms)},
            )
        if len(term) > 100:
            raise ApiError(
                422,
                "invalid_media_tag_filter",
                "媒体标签词条不能超过 100 个字符",
                {field_name: term},
            )
        key = _normalized_term_key(term)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(term)
    if required and not normalized:
        raise ApiError(
            422,
            "invalid_media_tag_filter",
            "媒体标签至少需要一个命中词",
            {field_name: []},
        )
    if len(normalized) > 50:
        raise ApiError(
            422,
            "invalid_media_tag_filter",
            "媒体标签词条不能超过 50 条",
            {field_name: len(normalized)},
        )
    return normalized


def _require_tag(tag_id: int) -> MediaTag:
    tag = MediaTag.get_or_none(MediaTag.id == tag_id)
    if tag is None:
        raise ApiError(404, "media_tag_not_found", "媒体标签不存在", {"tag_id": tag_id})
    return tag


def _require_jav_media(media_id: int) -> Media:
    media = require_by_id(Media, media_id, "media", error_message="媒体不存在")
    if media.movie_number is None:
        raise ApiError(
            422,
            "media_tag_not_supported",
            "媒体文件标签仅支持 JAV 媒体",
            {"media_id": media_id},
        )
    if not media.valid:
        raise ApiError(
            422,
            "media_tag_assignment_invalid",
            "失效媒体不支持媒体文件标签",
            {"media_id": media_id},
        )
    return media


def _assignment_resource(media: Media) -> MediaTagAssignmentResource:
    tags = list_briefs_by_media_ids([media.id]).get(media.id, [])
    return MediaTagAssignmentResource(
        media_id=media.id,
        tags=tags,
        is_media_tags_manually_managed=media.is_media_tags_manually_managed,
    )


def list_tags(
    *,
    query: str | None = None,
    sort: str | None = None,
) -> list[MediaTagResource]:
    media_count = fn.COUNT(Media.id).alias("media_count")
    order_by = resolve_sort_expression(
        (sort or "").strip() or "media_count:desc",
        {
            "name": MediaTag.name,
            "media_count": fn.COUNT(Media.id),
        },
        error_code="invalid_media_tag_filter",
        tie_breaker=MediaTag.id,
        extra_sort_builders={
            "media_count": lambda _field, direction: build_ordered_expressions(
                fn.COUNT(Media.id),
                direction,
                tie_breaker=MediaTag.id,
                extra=(MediaTag.name.asc(),),
            )
        },
    )
    resource_query = (
        MediaTag.select(MediaTag, media_count)
        .join(MediaMediaTag, JOIN.LEFT_OUTER, on=(MediaMediaTag.tag == MediaTag.id))
        .join(
            Media,
            JOIN.LEFT_OUTER,
            on=(
                (MediaMediaTag.media == Media.id)
                & (Media.valid == True)
                & (Media.movie.is_null(False))
            ),
        )
        .group_by(MediaTag.id)
        .order_by(*order_by)
    )
    if query is not None:
        normalized_query = query.strip()
        if not normalized_query:
            raise ApiError(
                422, "invalid_media_tag_filter", "无效的媒体标签筛选", {"query": query}
            )
        resource_query = resource_query.where(MediaTag.name.contains(normalized_query))
    return MediaTagResource.from_items(resource_query)


def create_tag(payload: MediaTagUpsertRequest) -> MediaTagResource:
    include_terms = _normalize_terms(
        payload.include_terms, field_name="include_terms", required=True
    )
    exclude_terms = _normalize_terms(payload.exclude_terms, field_name="exclude_terms")
    ensure_unique_name(
        MediaTag,
        payload.name,
        error_code="media_tag_name_conflict",
        error_message="媒体标签名称已存在",
    )
    try:
        tag = MediaTag.create(
            name=payload.name,
            include_terms=include_terms,
            exclude_terms=exclude_terms,
            enabled=payload.enabled,
        )
    except peewee.IntegrityError as exc:
        raise ApiError(
            409, "media_tag_name_conflict", "媒体标签名称已存在", {"name": payload.name}
        ) from exc
    return MediaTagResource.from_peewee_model(tag, extra={"media_count": 0})


def update_tag(tag_id: int, payload: MediaTagUpsertRequest) -> MediaTagResource:
    tag = _require_tag(tag_id)
    include_terms = _normalize_terms(
        payload.include_terms, field_name="include_terms", required=True
    )
    exclude_terms = _normalize_terms(payload.exclude_terms, field_name="exclude_terms")
    ensure_unique_name(
        MediaTag,
        payload.name,
        exclude_id=tag.id,
        error_code="media_tag_name_conflict",
        error_message="媒体标签名称已存在",
    )
    tag.name = payload.name
    tag.include_terms = include_terms
    tag.exclude_terms = exclude_terms
    tag.enabled = payload.enabled
    try:
        tag.save(
            only=[
                MediaTag.name,
                MediaTag.include_terms,
                MediaTag.exclude_terms,
                MediaTag.enabled,
            ]
        )
    except peewee.IntegrityError as exc:
        raise ApiError(
            409, "media_tag_name_conflict", "媒体标签名称已存在", {"name": payload.name}
        ) from exc
    media_count = (
        MediaMediaTag.select()
        .join(Media, on=(MediaMediaTag.media == Media.id))
        .where(
            MediaMediaTag.tag == tag.id,
            Media.valid == True,
            Media.movie.is_null(False),
        )
        .count()
    )
    return MediaTagResource.from_peewee_model(tag, extra={"media_count": media_count})


def delete_tag(tag_id: int) -> None:
    _require_tag(tag_id).delete_instance()


def load_active_rules() -> tuple[MediaTagRule, ...]:
    return tuple(
        MediaTagRule(
            tag_id=tag.id,
            name=tag.name,
            include_terms=tuple(tag.include_terms or ()),
            exclude_terms=tuple(tag.exclude_terms or ()),
        )
        for tag in MediaTag.select().where(MediaTag.enabled == True).order_by(MediaTag.id)
    )


def match_rules(
    rules: Sequence[MediaTagRule],
    *,
    file_name: str = "",
    release_title: str | None = None,
    release_description: str | None = None,
) -> list[MediaTagMatch]:
    match_text = normalize_media_tag_text(
        " ".join(
            part
            for part in (file_name, release_title or "", release_description or "")
            if part
        )
    )
    matches: list[MediaTagMatch] = []
    for rule in rules:
        if any(
            _normalized_term_key(term) in match_text
            for term in rule.exclude_terms
            if term.strip()
        ):
            continue
        matched_term = next(
            (
                term
                for term in rule.include_terms
                if term.strip() and _normalized_term_key(term) in match_text
            ),
            None,
        )
        if matched_term is not None:
            matches.append(
                MediaTagMatch(
                    tag_id=rule.tag_id,
                    name=rule.name,
                    matched_term=matched_term,
                )
            )
    return matches


def preview(
    *,
    file_name: str,
    release_title: str | None = None,
    release_description: str | None = None,
) -> list[MediaTagPreviewMatchResource]:
    return [
        MediaTagPreviewMatchResource(
            tag_id=match.tag_id,
            name=match.name,
            matched_term=match.matched_term,
        )
        for match in match_rules(
            load_active_rules(),
            file_name=file_name,
            release_title=release_title,
            release_description=release_description,
        )
    ]


def replace_media_tags(
    media: Media,
    rules: Sequence[MediaTagRule],
    *,
    release_title: str | None = None,
    release_description: str | None = None,
) -> set[int]:
    matches = match_rules(
        rules,
        file_name=media.file_name,
        release_title=release_title,
        release_description=release_description,
    )
    MediaMediaTag.delete().where(MediaMediaTag.media == media.id).execute()
    if not matches:
        return set()
    MediaMediaTag.insert_many(
        [{"media": media.id, "tag": match.tag_id} for match in matches]
    ).execute()
    return {match.tag_id for match in matches}


def attach_matching_tags(
    media: Media,
    rules: Sequence[MediaTagRule],
    *,
    release_title: str | None = None,
    release_description: str | None = None,
) -> set[int]:
    matches = match_rules(
        rules,
        file_name=media.file_name,
        release_title=release_title,
        release_description=release_description,
    )
    if not matches:
        return set()
    MediaMediaTag.insert_many(
        [{"media": media.id, "tag": match.tag_id} for match in matches]
    ).on_conflict_ignore().execute()
    return {match.tag_id for match in matches}


def list_briefs_by_media_ids(
    media_ids: Sequence[int],
) -> dict[int, list[MediaTagBriefResource]]:
    if not media_ids:
        return {}
    rows = (
        MediaMediaTag.select(
            MediaMediaTag.media.alias("media_id"),
            MediaTag.id.alias("id"),
            MediaTag.name,
        )
        .join(MediaTag)
        .where(MediaMediaTag.media.in_(set(media_ids)))
        .order_by(MediaMediaTag.media, MediaTag.name, MediaTag.id)
        .dicts()
    )
    result: dict[int, list[MediaTagBriefResource]] = {}
    for row in rows:
        result.setdefault(int(row["media_id"]), []).append(
            MediaTagBriefResource.model_validate(row)
        )
    return result


def get_media_assignment(media_id: int) -> MediaTagAssignmentResource:
    return _assignment_resource(_require_jav_media(media_id))


def set_manual_assignment(
    media_id: int,
    tag_ids: Sequence[int],
) -> MediaTagAssignmentResource:
    # 与重算任务共用同一条媒体锁，避免手工接管被自动打标覆盖。
    with media_operation_lock(MEDIA_LOCK, media_id):
        media = _require_jav_media(media_id)
        tags: list[MediaTag] = []
        if tag_ids:
            tags = list(
                MediaTag.select()
                .where(MediaTag.id.in_(list(tag_ids)))
                .order_by(MediaTag.name, MediaTag.id)
            )
            found_ids = {tag.id for tag in tags}
            missing_ids = [tag_id for tag_id in tag_ids if tag_id not in found_ids]
            if missing_ids:
                raise ApiError(
                    404, "media_tag_not_found", "媒体标签不存在", {"tag_ids": missing_ids}
                )
        with get_database().atomic():
            MediaMediaTag.delete().where(MediaMediaTag.media == media.id).execute()
            if tags:
                MediaMediaTag.insert_many(
                    [{"media": media.id, "tag": tag.id} for tag in tags]
                ).on_conflict_ignore().execute()
            media.is_media_tags_manually_managed = True
            media.save(only=[Media.is_media_tags_manually_managed])
        return _assignment_resource(media)


def reset_media_assignment_to_auto(media_id: int) -> MediaTagAssignmentResource:
    with media_operation_lock(MEDIA_LOCK, media_id):
        media = _require_jav_media(media_id)
        rules = load_active_rules()
        with get_database().atomic():
            media.is_media_tags_manually_managed = False
            media.save(only=[Media.is_media_tags_manually_managed])
            replace_media_tags(
                media,
                rules,
                release_title=media.release_title,
                release_description=media.release_description,
            )
        return _assignment_resource(media)


def retag_all_jav_media(*, reporter) -> dict[str, Any]:
    media_ids = [
        int(media_id)
        for (media_id,) in (
            Media.select(Media.id)
            .where(Media.movie.is_null(False))
            .order_by(Media.id)
            .tuples()
        )
    ]
    rules = load_active_rules()
    stats: dict[str, Any] = {
        "total_media": len(media_ids),
        "tagged_media": 0,
        "updated_media": 0,
        "cleared_media": 0,
        "manual_skipped": 0,
        "failed_media": 0,
    }
    logger.info(
        "Media tag retag started total_media={} active_rules={}",
        len(media_ids),
        len(rules),
    )

    def emit_progress(completed: int) -> None:
        reporter.emit(
            current=completed,
            total=len(media_ids),
            text=translate(
                "tasks.media_tag_retag.progress.completed",
                current=completed,
                total=len(media_ids),
                tagged=stats["tagged_media"],
                updated=stats["updated_media"],
                cleared=stats["cleared_media"],
                manual_skipped=stats["manual_skipped"],
                failed=stats["failed_media"],
            ),
            summary_patch=stats,
        )

    if not media_ids:
        emit_progress(0)
        return stats

    step = max(len(media_ids) // 20, 1)
    for completed, media_id in enumerate(media_ids, start=1):
        try:
            # 与手工接管共用同一条媒体锁：拿不到锁说明有人正在改这条媒体的标签，
            # 本轮跳过，避免自动结果覆盖用户已接管的选择。
            with media_operation_lock(MEDIA_LOCK, media_id), get_database().atomic():
                media = Media.get_by_id(media_id)
                if media.is_media_tags_manually_managed:
                    stats["manual_skipped"] += 1
                else:
                    old_tag_ids = {
                        int(tag_id)
                        for (tag_id,) in (
                            MediaMediaTag.select(MediaMediaTag.tag)
                            .where(MediaMediaTag.media == media_id)
                            .tuples()
                        )
                    }
                    new_tag_ids = replace_media_tags(
                        media,
                        rules,
                        release_title=media.release_title,
                        release_description=media.release_description,
                    )
                    if new_tag_ids:
                        stats["tagged_media"] += 1
                    if old_tag_ids != new_tag_ids:
                        stats["updated_media"] += 1
                    if old_tag_ids and not new_tag_ids:
                        stats["cleared_media"] += 1
        except MediaOperationBusy:
            stats["manual_skipped"] += 1
            logger.info("Media tag retag skipped busy media_id={}", media_id)
        except Exception as exc:
            stats["failed_media"] += 1
            logger.warning("Media tag retag failed media_id={} detail={}", media_id, exc)
        emit_progress(completed)
        if completed == 1 or completed % step == 0:
            logger.info(
                "Media tag retag progress completed={}/{} tagged={} updated={} cleared={} manual_skipped={} failed={}",
                completed,
                len(media_ids),
                stats["tagged_media"],
                stats["updated_media"],
                stats["cleared_media"],
                stats["manual_skipped"],
                stats["failed_media"],
            )
    return stats


__all__ = [
    "MEDIA_TAG_RETAG_TASK_KEY",
    "MediaTagMatch",
    "MediaTagRule",
    "attach_matching_tags",
    "create_tag",
    "delete_tag",
    "get_media_assignment",
    "list_briefs_by_media_ids",
    "list_tags",
    "load_active_rules",
    "match_rules",
    "normalize_media_tag_text",
    "preview",
    "replace_media_tags",
    "reset_media_assignment_to_auto",
    "retag_all_jav_media",
    "set_manual_assignment",
    "update_tag",
]
