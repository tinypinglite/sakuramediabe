"""影片存量补简介与内置标题/简介翻译服务。"""

from __future__ import annotations

import time
from collections.abc import Collection
from datetime import datetime
from typing import Any

from loguru import logger
from peewee import IntegrityError
from pydantic import BaseModel, ConfigDict, Field

from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.service.system.activity.task_execution import raise_if_task_cancelled
from src.model import (
    BACKFILL_STATUS_EXHAUSTED,
    BACKFILL_STATUS_FAILED,
    BACKFILL_STATUS_FOUND,
    BACKFILL_STATUS_NOT_FOUND,
    BACKFILL_STATUS_PENDING,
    BACKFILL_STATUS_SKIPPED,
    TRANSLATION_STATUS_EXHAUSTED,
    TRANSLATION_STATUS_FAILED,
    TRANSLATION_STATUS_PENDING,
    TRANSLATION_STATUS_SKIPPED,
    TRANSLATION_STATUS_TRANSLATED,
    Actor,
    Movie,
    MovieActor,
    MovieTranslation,
)
from src.schema.system.movie_translation import (
    MovieTranslateResultResource,
    MovieTranslationTestRequest,
    MovieTranslationTestResource,
)
from src.service.catalog import movie_service, movie_translation_settings_service
from src.service.catalog.movie_translation_client import (
    OpenAITranslationClient,
    TranslationError,
    load_translation_prompt,
    normalize_translation,
)
from src.service.catalog.ownership_gateway import (
    LEGACY_TRANSLATE_PLUGIN_OWNER,
    TRANSLATION_FIELD_OWNER,
    update_movie_host_translation,
    update_movie_host_unowned,
)
from src.service.catalog.plugin_sources import MetadataSourceService
from src.service.helpers import find_movie_by_number

MOVIE_SUMMARY_BACKFILL_TASK_KEY = "movie_summary_backfill"
MOVIE_TRANSLATION_SYNC_TASK_KEY = "movie_translation_sync"

MAX_ATTEMPTS = 5
_FEMALE_GENDER = 1
_CONSECUTIVE_BACKFILL_RATE_LIMIT_ABORT = 3
_RATE_LIMIT_MARKERS = ("429", "403", "rate limit", "too many requests")


class MovieNumberOptionalParams(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    movie_number: str | None = Field(default=None, min_length=1, max_length=128)


def _is_batch_writable_owner(owner: str | None) -> bool:
    return owner in (None, TRANSLATION_FIELD_OWNER)


def _is_manual_writable_owner(owner: str | None) -> bool:
    return owner in (None, TRANSLATION_FIELD_OWNER, LEGACY_TRANSLATE_PLUGIN_OWNER)


def _release_year(movie: Movie) -> int | None:
    release_date = movie.release_date
    if isinstance(release_date, datetime):
        return release_date.year
    return release_date.year if release_date is not None else None


def _ensure_translation_row(
    movie: Movie,
    *,
    raw_title: str | None = None,
    raw_summary: str | None = None,
    released_owner_fields: Collection[str] = (),
) -> MovieTranslation:
    """确保影片存在 1:1 翻译状态行；首次创建时快照当前标题与简介作为原文。"""
    existing = MovieTranslation.get_or_none(MovieTranslation.movie == movie.id)
    if existing is not None:
        return existing

    owners = movie.field_owners or {}
    released = set(released_owner_fields)
    snap_title = (movie.title if raw_title is None else raw_title or "").strip()
    snap_summary = (movie.summary if raw_summary is None else raw_summary or "").strip()
    title_owner = None if "title" in released else owners.get("title")
    summary_owner = None if "summary" in released else owners.get("summary")

    if not snap_title or not _is_batch_writable_owner(title_owner):
        title_status = TRANSLATION_STATUS_SKIPPED
    else:
        title_status = TRANSLATION_STATUS_PENDING

    if not snap_summary or not _is_batch_writable_owner(summary_owner):
        summary_status = TRANSLATION_STATUS_SKIPPED
    else:
        summary_status = TRANSLATION_STATUS_PENDING

    if snap_summary:
        backfill_status = BACKFILL_STATUS_FOUND
    elif not _is_batch_writable_owner(summary_owner):
        backfill_status = BACKFILL_STATUS_SKIPPED
    else:
        backfill_status = BACKFILL_STATUS_PENDING

    now = utc_now_for_db()
    try:
        return MovieTranslation.create(
            movie=movie.id,
            raw_title=snap_title,
            raw_summary=snap_summary,
            title_status=title_status,
            summary_status=summary_status,
            summary_backfill_status=backfill_status,
            created_at=now,
            updated_at=now,
        )
    except IntegrityError:
        return MovieTranslation.get(MovieTranslation.movie == movie.id)


def _reset_title_translation_fields(
    row: MovieTranslation, cleaned_title: str
) -> list:
    row.raw_title = cleaned_title
    row.title_status = (
        TRANSLATION_STATUS_PENDING if cleaned_title else TRANSLATION_STATUS_SKIPPED
    )
    row.title_attempts = 0
    row.title_error = ""
    return [
        MovieTranslation.raw_title,
        MovieTranslation.title_status,
        MovieTranslation.title_attempts,
        MovieTranslation.title_error,
    ]


def _reset_summary_translation_fields(
    row: MovieTranslation, cleaned_summary: str
) -> list:
    row.raw_summary = cleaned_summary
    row.summary_status = (
        TRANSLATION_STATUS_PENDING if cleaned_summary else TRANSLATION_STATUS_SKIPPED
    )
    row.summary_attempts = 0
    row.summary_error = ""
    row.summary_backfill_status = (
        BACKFILL_STATUS_FOUND if cleaned_summary else BACKFILL_STATUS_PENDING
    )
    row.summary_backfill_attempts = 0
    row.summary_backfill_error = ""
    return [
        MovieTranslation.raw_summary,
        MovieTranslation.summary_status,
        MovieTranslation.summary_attempts,
        MovieTranslation.summary_error,
        MovieTranslation.summary_backfill_status,
        MovieTranslation.summary_backfill_attempts,
        MovieTranslation.summary_backfill_error,
    ]


def record_imported_movie_source_text(
    movie: Movie,
    *,
    raw_title: str,
    raw_summary: str,
) -> None:
    """新片入库时写入原文快照，供后续定时或单部翻译消费。"""
    _ensure_translation_row(
        movie,
        raw_title=raw_title,
        raw_summary=raw_summary,
    )


def sync_refreshed_movie_source_text(
    movie: Movie,
    *,
    raw_title: str,
    raw_summary: str,
) -> None:
    """刷新影片元数据时比对新旧原文：不覆盖已翻中文，原文变化则自动重标待翻。"""
    owners = movie.field_owners or {}
    cleaned_title = (raw_title or "").strip()
    cleaned_summary = (raw_summary or "").strip()

    row = MovieTranslation.get_or_none(MovieTranslation.movie == movie.id)
    if row is None:
        _ensure_translation_row(
            movie,
            raw_title=cleaned_title or movie.title,
            raw_summary=cleaned_summary or movie.summary,
        )
        return

    updated_fields: list = []
    if (
        cleaned_title
        and cleaned_title != row.raw_title
        and _is_batch_writable_owner(owners.get("title"))
    ):
        updated_fields.extend(_reset_title_translation_fields(row, cleaned_title))

    if (
        cleaned_summary
        and cleaned_summary != row.raw_summary
        and _is_batch_writable_owner(owners.get("summary"))
    ):
        updated_fields.extend(_reset_summary_translation_fields(row, cleaned_summary))

    if updated_fields:
        row.save(only=updated_fields)


def sync_manual_scraped_movie_source_text(
    movie: Movie,
    *,
    raw_title: str | None = None,
    raw_summary: str | None = None,
) -> None:
    """手动刮削显式覆盖标题/简介后同步翻译原文快照，并重置已选字段的翻译状态。"""
    if raw_title is None and raw_summary is None:
        return

    row = MovieTranslation.get_or_none(MovieTranslation.movie == movie.id)
    if row is None:
        released_fields = [
            *(["title"] if raw_title is not None else []),
            *(["summary"] if raw_summary is not None else []),
        ]
        _ensure_translation_row(
            movie,
            raw_title=raw_title if raw_title is not None else movie.title,
            raw_summary=raw_summary if raw_summary is not None else movie.summary,
            released_owner_fields=released_fields,
        )
        return

    updated_fields: list = []
    if raw_title is not None:
        updated_fields.extend(_reset_title_translation_fields(row, raw_title.strip()))

    if raw_summary is not None:
        updated_fields.extend(
            _reset_summary_translation_fields(row, raw_summary.strip())
        )

    if updated_fields:
        row.save(only=updated_fields)


def _subscribed_actress_movie_ids() -> set[int]:
    rows = (
        MovieActor.select(MovieActor.movie)
        .join(Actor)
        .where((Actor.gender == _FEMALE_GENDER) & (Actor.is_subscribed == True))
        .distinct()
    )
    return {row.movie_id for row in rows}


def _priority_key(movie: Movie, subscribed_actress_movies: set[int]) -> tuple[int, int, int, int]:
    if movie.is_subscribed:
        tier = 0
    elif movie.id in subscribed_actress_movies:
        tier = 1
    else:
        tier = 2
    year = _release_year(movie) or 0
    heat = int(movie.heat or 0)
    return (tier, -year, -heat, -movie.id)


def _emit_progress(
    reporter,
    *,
    current: int,
    total: int,
    text: str,
    summary_patch: dict[str, Any],
) -> None:
    if reporter is None:
        return
    reporter.emit(
        current=current,
        total=total,
        text=text[:255],
        summary_patch=dict(summary_patch),
    )


def _load_target_movies(
    movie_number: str | None,
    *,
    min_release_year: int | None,
) -> list[Movie]:
    if movie_number:
        movie = find_movie_by_number(movie_number)
        return [movie] if movie is not None else []
    query = Movie.select().where(Movie.is_blacklisted == False)
    movies: list[Movie] = []
    for movie in query.iterator():
        year = _release_year(movie)
        if min_release_year is not None and year is not None and year < min_release_year:
            continue
        movies.append(movie)
    subscribed_actress_movies = _subscribed_actress_movie_ids()
    movies.sort(key=lambda item: _priority_key(item, subscribed_actress_movies))
    return movies


def _is_rate_limit_failure(detail: str) -> bool:
    lowered = (detail or "").lower()
    return any(marker in lowered for marker in _RATE_LIMIT_MARKERS)


def run_summary_backfill(
    reporter=None,
    params: dict[str, Any] | None = None,
) -> dict[str, int]:
    """为缺失简介的存量影片按字段能力补拉简介（仅文本请求，零图片下载）。"""
    parsed = MovieNumberOptionalParams.model_validate(params or {})
    config = movie_translation_settings_service.get_effective_config()
    stats = {
        "checked": 0,
        "found": 0,
        "not_found": 0,
        "skipped": 0,
        "failed": 0,
        "exhausted": 0,
        "aborted": 0,
    }

    _emit_progress(
        reporter,
        current=0,
        total=0,
        text=translate("tasks.movie_summary_backfill.progress.starting"),
        summary_patch=stats,
    )

    movies = _load_target_movies(
        parsed.movie_number,
        min_release_year=None if parsed.movie_number else config.min_release_year,
    )
    if not movies:
        _emit_progress(
            reporter,
            current=0,
            total=0,
            text=translate(
                "tasks.movie_summary_backfill.progress.completed",
                total=0,
                found=0,
                not_found=0,
                failed=0,
            ),
            summary_patch=stats,
        )
        return stats

    existing_rows = {
        row.movie_id: row
        for row in MovieTranslation.select().where(
            MovieTranslation.movie.in_([movie.id for movie in movies])
        )
    }

    candidates: list[tuple[Movie, MovieTranslation | None]] = []
    for movie in movies:
        owners = movie.field_owners or {}
        row = existing_rows.get(movie.id)
        if (movie.summary or "").strip():
            stats["skipped"] += 1
            continue
        if not _is_batch_writable_owner(owners.get("summary")):
            stats["skipped"] += 1
            continue
        if row is not None and not parsed.movie_number:
            if row.summary_backfill_status in (
                BACKFILL_STATUS_FOUND,
                BACKFILL_STATUS_NOT_FOUND,
                BACKFILL_STATUS_EXHAUSTED,
                BACKFILL_STATUS_SKIPPED,
            ):
                stats["skipped"] += 1
                continue
            if row.summary_backfill_attempts >= MAX_ATTEMPTS:
                stats["skipped"] += 1
                continue
        candidates.append((movie, row))

    total = len(candidates)
    consecutive_rate_limits = 0

    for index, (movie, existing_row) in enumerate(candidates, start=1):
        raise_if_task_cancelled(reporter)
        stats["checked"] += 1
        row = existing_row or _ensure_translation_row(movie)
        summary_text, _plugin_id, failures = MetadataSourceService.fetch_summary_only(
            movie.movie_number
        )
        if summary_text:
            consecutive_rate_limits = 0
            update_movie_host_unowned(movie.id, {"summary": summary_text})
            row.raw_summary = summary_text
            row.summary_backfill_status = BACKFILL_STATUS_FOUND
            row.summary_backfill_attempts = 0
            row.summary_backfill_error = ""
            row.summary_status = TRANSLATION_STATUS_PENDING
            row.summary_attempts = 0
            row.summary_error = ""
            row.save(
                only=[
                    MovieTranslation.raw_summary,
                    MovieTranslation.summary_backfill_status,
                    MovieTranslation.summary_backfill_attempts,
                    MovieTranslation.summary_backfill_error,
                    MovieTranslation.summary_status,
                    MovieTranslation.summary_attempts,
                    MovieTranslation.summary_error,
                ]
            )
            stats["found"] += 1
        elif not failures:
            consecutive_rate_limits = 0
            row.summary_backfill_status = BACKFILL_STATUS_NOT_FOUND
            row.summary_backfill_error = ""
            row.save(
                only=[
                    MovieTranslation.summary_backfill_status,
                    MovieTranslation.summary_backfill_error,
                ]
            )
            stats["not_found"] += 1
        else:
            error_text = "; ".join(item.detail for item in failures)
            attempts = row.summary_backfill_attempts + 1
            exhausted = attempts >= MAX_ATTEMPTS
            row.summary_backfill_attempts = attempts
            row.summary_backfill_status = (
                BACKFILL_STATUS_EXHAUSTED if exhausted else BACKFILL_STATUS_FAILED
            )
            row.summary_backfill_error = error_text[:500]
            row.save(
                only=[
                    MovieTranslation.summary_backfill_attempts,
                    MovieTranslation.summary_backfill_status,
                    MovieTranslation.summary_backfill_error,
                ]
            )
            stats["failed"] += 1
            if exhausted:
                stats["exhausted"] += 1
            if _is_rate_limit_failure(error_text):
                consecutive_rate_limits += 1
                if consecutive_rate_limits >= _CONSECUTIVE_BACKFILL_RATE_LIMIT_ABORT:
                    stats["aborted"] = 1
                    logger.warning(
                        "存量补简介连续触发限流/拒绝访问，提前结束本轮 movie_number={}",
                        movie.movie_number,
                    )
                    break
            else:
                consecutive_rate_limits = 0

        _emit_progress(
            reporter,
            current=index,
            total=total,
            text=translate(
                "tasks.movie_summary_backfill.progress.running",
                current=index,
                total=total,
                found=stats["found"],
                not_found=stats["not_found"],
                failed=stats["failed"],
            ),
            summary_patch=stats,
        )

    _emit_progress(
        reporter,
        current=stats["checked"],
        total=total,
        text=translate(
            "tasks.movie_summary_backfill.progress.completed",
            total=total,
            found=stats["found"],
            not_found=stats["not_found"],
            failed=stats["failed"],
        ),
        summary_patch=stats,
    )
    return stats


def _translate_single_field(
    *,
    movie: Movie,
    row: MovieTranslation,
    field: str,
    source_text: str,
    prompt: str,
    client: OpenAITranslationClient,
    allow_takeover_legacy_plugin: bool,
) -> tuple[bool, str | None]:
    """翻译单个字段并按主权写回；返回 (是否写回成功, 错误消息)。"""
    attempts_attr = f"{field}_attempts"
    status_attr = f"{field}_status"
    error_attr = f"{field}_error"
    attempts = int(getattr(row, attempts_attr) or 0)

    try:
        translated = normalize_translation(
            client.translate(system_prompt=prompt, source_text=source_text)
        )
    except TranslationError as exc:
        if exc.retryable:
            attempts += 1
        elif not exc.abort_batch:
            attempts = MAX_ATTEMPTS
        setattr(row, attempts_attr, attempts)
        setattr(
            row,
            status_attr,
            TRANSLATION_STATUS_EXHAUSTED
            if attempts >= MAX_ATTEMPTS
            else TRANSLATION_STATUS_FAILED,
        )
        setattr(row, error_attr, str(exc)[:500])
        row.save(
            only=[
                getattr(MovieTranslation, attempts_attr),
                getattr(MovieTranslation, status_attr),
                getattr(MovieTranslation, error_attr),
            ]
        )
        if exc.abort_batch:
            raise
        return False, str(exc)

    if not translated:
        setattr(row, status_attr, TRANSLATION_STATUS_SKIPPED)
        setattr(row, attempts_attr, 0)
        setattr(row, error_attr, "")
        row.save(
            only=[
                getattr(MovieTranslation, status_attr),
                getattr(MovieTranslation, attempts_attr),
                getattr(MovieTranslation, error_attr),
            ]
        )
        return False, None

    applied = update_movie_host_translation(
        movie.id,
        {field: translated},
        allow_takeover_legacy_plugin=allow_takeover_legacy_plugin,
    )
    if not applied:
        setattr(row, status_attr, TRANSLATION_STATUS_SKIPPED)
        setattr(row, error_attr, "")
        row.save(
            only=[
                getattr(MovieTranslation, status_attr),
                getattr(MovieTranslation, error_attr),
            ]
        )
        return False, None

    setattr(row, status_attr, TRANSLATION_STATUS_TRANSLATED)
    setattr(row, attempts_attr, 0)
    setattr(row, error_attr, "")
    row.translated_at = utc_now_for_db()
    row.save(
        only=[
            getattr(MovieTranslation, status_attr),
            getattr(MovieTranslation, attempts_attr),
            getattr(MovieTranslation, error_attr),
            MovieTranslation.translated_at,
        ]
    )
    return True, None


def run_translation_sync(
    reporter=None,
    params: dict[str, Any] | None = None,
    *,
    client_factory=None,
) -> dict[str, int]:
    """内置影片标题与简介批量翻译任务（每日定时或指定番号手动执行）。"""
    parsed = MovieNumberOptionalParams.model_validate(params or {})
    config = movie_translation_settings_service.get_effective_config()
    stats = {
        "checked": 0,
        "translated_fields": 0,
        "skipped": 0,
        "failed": 0,
        "exhausted": 0,
        "aborted": 0,
        "disabled": 0,
    }

    if not config.enabled and not parsed.movie_number:
        stats["disabled"] = 1
        _emit_progress(
            reporter,
            current=0,
            total=0,
            text=translate("tasks.movie_translation_sync.progress.disabled"),
            summary_patch=stats,
        )
        return stats

    validated = movie_translation_settings_service.build_test_config()
    _emit_progress(
        reporter,
        current=0,
        total=0,
        text=translate("tasks.movie_translation_sync.progress.starting"),
        summary_patch=stats,
    )

    movies = _load_target_movies(
        parsed.movie_number,
        min_release_year=None if parsed.movie_number else validated.min_release_year,
    )
    if not movies:
        _emit_progress(
            reporter,
            current=0,
            total=0,
            text=translate(
                "tasks.movie_translation_sync.progress.completed",
                total=0,
                translated=0,
                failed=0,
            ),
            summary_patch=stats,
        )
        return stats

    existing_rows = {
        row.movie_id: row
        for row in MovieTranslation.select().where(
            MovieTranslation.movie.in_([movie.id for movie in movies])
        )
    }

    work_items: list[tuple[Movie, MovieTranslation, list[tuple[str, str]]]] = []
    for movie in movies:
        row = existing_rows.get(movie.id) or _ensure_translation_row(movie)
        owners = movie.field_owners or {}
        pending_fields: list[tuple[str, str]] = []
        for field_name in ("title", "summary"):
            owner = owners.get(field_name)
            if not _is_batch_writable_owner(owner):
                continue
            status_val = getattr(row, f"{field_name}_status")
            attempts_val = int(getattr(row, f"{field_name}_attempts") or 0)
            source_text = (getattr(row, f"raw_{field_name}") or "").strip()
            if not source_text:
                continue
            if parsed.movie_number:
                pending_fields.append((field_name, source_text))
                continue
            if (
                status_val in (TRANSLATION_STATUS_PENDING, TRANSLATION_STATUS_FAILED)
                and attempts_val < MAX_ATTEMPTS
            ):
                pending_fields.append((field_name, source_text))
        if pending_fields:
            work_items.append((movie, row, pending_fields))
        else:
            stats["skipped"] += 1

    total = len(work_items)
    if not work_items:
        _emit_progress(
            reporter,
            current=0,
            total=0,
            text=translate(
                "tasks.movie_translation_sync.progress.completed",
                total=0,
                translated=0,
                failed=0,
            ),
            summary_patch=stats,
        )
        return stats

    prompts = {
        "title": load_translation_prompt("title"),
        "summary": load_translation_prompt("summary"),
    }
    factory = client_factory or OpenAITranslationClient

    try:
        with factory(validated) as client:
            for index, (movie, row, fields) in enumerate(work_items, start=1):
                raise_if_task_cancelled(reporter)
                stats["checked"] += 1
                for field_name, source_text in fields:
                    raise_if_task_cancelled(reporter)
                    applied, err = _translate_single_field(
                        movie=movie,
                        row=row,
                        field=field_name,
                        source_text=source_text,
                        prompt=prompts[field_name],
                        client=client,
                        allow_takeover_legacy_plugin=bool(parsed.movie_number),
                    )
                    if applied:
                        stats["translated_fields"] += 1
                    elif err is not None:
                        stats["failed"] += 1
                        if (
                            getattr(row, f"{field_name}_status")
                            == TRANSLATION_STATUS_EXHAUSTED
                        ):
                            stats["exhausted"] += 1
                _emit_progress(
                    reporter,
                    current=index,
                    total=total,
                    text=translate(
                        "tasks.movie_translation_sync.progress.running",
                        current=index,
                        total=total,
                        translated=stats["translated_fields"],
                        failed=stats["failed"],
                    ),
                    summary_patch=stats,
                )
    except TranslationError as exc:
        if exc.abort_batch:
            stats["aborted"] = 1
            logger.warning("内置影片翻译任务中止 detail={}", exc)
            raise RuntimeError(str(exc)) from exc
        raise

    _emit_progress(
        reporter,
        current=stats["checked"],
        total=total,
        text=translate(
            "tasks.movie_translation_sync.progress.completed",
            total=total,
            translated=stats["translated_fields"],
            failed=stats["failed"],
        ),
        summary_patch=stats,
    )
    return stats


def translate_single_movie(
    movie_number: str,
    *,
    force: bool = True,
    backfill_summary: bool = True,
    client_factory=None,
) -> MovieTranslateResultResource:
    """手动单部触发翻译：缺简介时可先零图片补拉原文简介，再翻译写回。"""
    validated = movie_translation_settings_service.build_test_config()
    movie, _normalized = movie_service.require_movie_by_normalized_number(movie_number)
    row = _ensure_translation_row(movie)
    owners = movie.field_owners or {}

    summary_backfilled = False
    if (
        backfill_summary
        and not (row.raw_summary or "").strip()
        and not (movie.summary or "").strip()
        and _is_manual_writable_owner(owners.get("summary"))
    ):
        fetched_summary, _pid, _failures = MetadataSourceService.fetch_summary_only(
            movie.movie_number
        )
        if fetched_summary:
            summary_backfilled = True
            row.raw_summary = fetched_summary
            row.summary_backfill_status = BACKFILL_STATUS_FOUND
            row.summary_backfill_attempts = 0
            row.summary_backfill_error = ""
            row.summary_status = TRANSLATION_STATUS_PENDING
            row.save(
                only=[
                    MovieTranslation.raw_summary,
                    MovieTranslation.summary_backfill_status,
                    MovieTranslation.summary_backfill_attempts,
                    MovieTranslation.summary_backfill_error,
                    MovieTranslation.summary_status,
                ]
            )

    prompts = {
        "title": load_translation_prompt("title"),
        "summary": load_translation_prompt("summary"),
    }
    factory = client_factory or OpenAITranslationClient

    title_translated = False
    summary_translated = False
    errors: list[str] = []

    with factory(validated) as client:
        for field_name in ("title", "summary"):
            if not _is_manual_writable_owner(owners.get(field_name)):
                continue
            source_text = (getattr(row, f"raw_{field_name}") or "").strip()
            if not source_text:
                continue
            if (
                not force
                and getattr(row, f"{field_name}_status") == TRANSLATION_STATUS_TRANSLATED
            ):
                continue
            try:
                applied, err = _translate_single_field(
                    movie=movie,
                    row=row,
                    field=field_name,
                    source_text=source_text,
                    prompt=prompts[field_name],
                    client=client,
                    allow_takeover_legacy_plugin=True,
                )
            except TranslationError as exc:
                errors.append(str(exc))
                break
            if applied:
                if field_name == "title":
                    title_translated = True
                else:
                    summary_translated = True
            elif err is not None:
                errors.append(err)

    refreshed = Movie.get_by_id(movie.id)
    refreshed_row = MovieTranslation.get(MovieTranslation.movie == movie.id)
    return MovieTranslateResultResource(
        movie_number=refreshed.movie_number,
        title=refreshed.title,
        summary=refreshed.summary,
        title_translated=title_translated,
        summary_translated=summary_translated,
        summary_backfilled=summary_backfilled,
        title_status=refreshed_row.title_status,
        summary_status=refreshed_row.summary_status,
        error_message="; ".join(errors) if errors else None,
    )


def test_translation_connection(
    payload: MovieTranslationTestRequest | None = None,
    *,
    client_factory=None,
) -> MovieTranslationTestResource:
    """用极短样例测试 OpenAI 兼容翻译服务连通性与模型可用性。"""
    config = movie_translation_settings_service.build_test_config(payload)
    factory = client_factory or OpenAITranslationClient
    started = time.perf_counter()
    try:
        with factory(config) as client:
            output = normalize_translation(
                client.translate(
                    system_prompt="将下面短语翻译为简体中文，只输出结果本身。",
                    source_text="こんにちは",
                )
            )
    except TranslationError as exc:
        return MovieTranslationTestResource(
            ok=False,
            duration_ms=round((time.perf_counter() - started) * 1000),
            error_code=exc.code,
            error_message=exc.message,
        )
    except Exception as exc:
        return MovieTranslationTestResource(
            ok=False,
            duration_ms=round((time.perf_counter() - started) * 1000),
            error_code="unexpected_error",
            error_message=str(exc),
        )
    return MovieTranslationTestResource(
        ok=True,
        duration_ms=round((time.perf_counter() - started) * 1000),
        sample_output=output[:120] or None,
    )
