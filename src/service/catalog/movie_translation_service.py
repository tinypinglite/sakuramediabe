"""影片存量补简介与内置标题/简介翻译服务。"""

from __future__ import annotations

import time
from collections.abc import Collection
from typing import Any

from loguru import logger
from peewee import Case, IntegrityError, fn
from pydantic import BaseModel, ConfigDict, Field

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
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
    BackgroundTaskRun,
    Movie,
    MovieActor,
    MovieTranslation,
    get_database,
)
from src.schema.system.movie_translation import (
    MovieTranslateResultResource,
    MovieTranslationTestRequest,
    MovieTranslationTestResource,
    TranslationTargetLanguage,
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
from src.service.system.activity.task_execution import raise_if_task_cancelled
from src.service.system.activity.task_runs import ACTIVE_TASK_RUN_STATES

MOVIE_SUMMARY_BACKFILL_TASK_KEY = "movie_summary_backfill"
MOVIE_TRANSLATION_SYNC_TASK_KEY = "movie_translation_sync"

MAX_ATTEMPTS = 5
_FEMALE_GENDER = 1
_CONSECUTIVE_BACKFILL_RATE_LIMIT_ABORT = 3
_RATE_LIMIT_MARKERS = ("429", "403", "rate limit", "too many requests")
_TEST_SYSTEM_PROMPTS: dict[TranslationTargetLanguage, str] = {
    "zh-CN": "将下面短语翻译为简体中文，只输出结果本身。",
    "en": "Translate the following phrase into English. Output only the translation.",
}
_TERMINAL_BACKFILL_STATUSES = (
    BACKFILL_STATUS_FOUND,
    BACKFILL_STATUS_NOT_FOUND,
    BACKFILL_STATUS_EXHAUSTED,
    BACKFILL_STATUS_SKIPPED,
)


class MovieNumberOptionalParams(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    movie_number: str | None = Field(default=None, min_length=1, max_length=128)


def _is_batch_writable_owner(owner: str | None) -> bool:
    return owner in (None, TRANSLATION_FIELD_OWNER)


def _is_manual_writable_owner(owner: str | None) -> bool:
    return owner in (None, TRANSLATION_FIELD_OWNER, LEGACY_TRANSLATE_PLUGIN_OWNER)


def _release_year(movie: Movie) -> int | None:
    return movie.release_date.year if movie.release_date is not None else None


def _load_prompts(target_language: TranslationTargetLanguage) -> dict[str, str]:
    return {
        "title": load_translation_prompt("title", target_language),
        "summary": load_translation_prompt("summary", target_language),
    }


def _load_existing_translation_rows(movies: list[Movie]) -> dict[int, MovieTranslation]:
    if not movies:
        return {}
    return {
        row.movie_id: row
        for row in MovieTranslation.select().where(
            MovieTranslation.movie.in_([movie.id for movie in movies])
        )
    }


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

    title_status = (
        TRANSLATION_STATUS_PENDING
        if snap_title and _is_batch_writable_owner(title_owner)
        else TRANSLATION_STATUS_SKIPPED
    )
    summary_status = (
        TRANSLATION_STATUS_PENDING
        if snap_summary and _is_batch_writable_owner(summary_owner)
        else TRANSLATION_STATUS_SKIPPED
    )
    backfill_status = (
        BACKFILL_STATUS_FOUND
        if snap_summary
        else (
            BACKFILL_STATUS_PENDING
            if _is_batch_writable_owner(summary_owner)
            else BACKFILL_STATUS_SKIPPED
        )
    )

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


def _reset_title_translation_fields(row: MovieTranslation, cleaned_title: str) -> list:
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


def _reset_summary_translation_fields(row: MovieTranslation, cleaned_summary: str) -> list:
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


_FIELD_RESETTERS = (
    ("title", _reset_title_translation_fields),
    ("summary", _reset_summary_translation_fields),
)


def record_imported_movie_source_text(
    movie: Movie,
    *,
    raw_title: str,
    raw_summary: str,
) -> None:
    """新片入库时写入原文快照，供后续定时或单部翻译消费。"""
    _ensure_translation_row(movie, raw_title=raw_title, raw_summary=raw_summary)


def sync_refreshed_movie_source_text(
    movie: Movie,
    *,
    raw_title: str,
    raw_summary: str,
) -> None:
    """刷新影片元数据时比对新旧原文：不覆盖已翻内容，原文变化则自动重标待翻。"""
    owners = movie.field_owners or {}
    incoming = {"title": (raw_title or "").strip(), "summary": (raw_summary or "").strip()}
    row = MovieTranslation.get_or_none(MovieTranslation.movie == movie.id)
    if row is None:
        _ensure_translation_row(
            movie,
            raw_title=incoming["title"] or movie.title,
            raw_summary=incoming["summary"] or movie.summary,
        )
        return

    updated_fields: list = []
    for field_name, reset_fn in _FIELD_RESETTERS:
        cleaned = incoming[field_name]
        if (
            cleaned
            and cleaned != getattr(row, f"raw_{field_name}")
            and _is_batch_writable_owner(owners.get(field_name))
        ):
            updated_fields.extend(reset_fn(row, cleaned))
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
    incoming = {"title": raw_title, "summary": raw_summary}
    row = MovieTranslation.get_or_none(MovieTranslation.movie == movie.id)
    if row is None:
        _ensure_translation_row(
            movie,
            raw_title=raw_title if raw_title is not None else movie.title,
            raw_summary=raw_summary if raw_summary is not None else movie.summary,
            released_owner_fields=[k for k, v in incoming.items() if v is not None],
        )
        return

    updated_fields: list = []
    for field_name, reset_fn in _FIELD_RESETTERS:
        if incoming[field_name] is not None:
            updated_fields.extend(reset_fn(row, incoming[field_name].strip()))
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


def _priority_key(
    movie: Movie, subscribed_actress_movies: set[int]
) -> tuple[int, int, int, int]:
    tier = 0 if movie.is_subscribed else (1 if movie.id in subscribed_actress_movies else 2)
    return (tier, -(_release_year(movie) or 0), -int(movie.heat or 0), -movie.id)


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
    movies = [
        movie
        for movie in Movie.select().where(Movie.is_blacklisted == False).iterator()
        if min_release_year is None
        or (year := _release_year(movie)) is None
        or year >= min_release_year
    ]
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
    existing_rows = _load_existing_translation_rows(movies)
    candidates: list[tuple[Movie, MovieTranslation | None]] = []
    for movie in movies:
        owners = movie.field_owners or {}
        row = existing_rows.get(movie.id)
        skip = (
            bool((movie.summary or "").strip())
            or not _is_batch_writable_owner(owners.get("summary"))
            or (
                row is not None
                and not parsed.movie_number
                and (
                    row.summary_backfill_status in _TERMINAL_BACKFILL_STATUSES
                    or row.summary_backfill_attempts >= MAX_ATTEMPTS
                )
            )
        )
        if skip:
            stats["skipped"] += 1
        else:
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
            row.save(only=_reset_summary_translation_fields(row, summary_text))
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

    def _save_state(
        status: str,
        *,
        new_attempts: int | None = None,
        error: str = "",
        mark_translated: bool = False,
    ) -> None:
        setattr(row, status_attr, status)
        setattr(row, error_attr, error)
        cols = [
            getattr(MovieTranslation, status_attr),
            getattr(MovieTranslation, error_attr),
        ]
        if new_attempts is not None:
            setattr(row, attempts_attr, new_attempts)
            cols.append(getattr(MovieTranslation, attempts_attr))
        if mark_translated:
            row.translated_at = utc_now_for_db()
            cols.append(MovieTranslation.translated_at)
        row.save(only=cols)

    try:
        translated = normalize_translation(
            client.translate(system_prompt=prompt, source_text=source_text)
        )
    except TranslationError as exc:
        if exc.retryable:
            attempts += 1
        elif not exc.abort_batch:
            attempts = MAX_ATTEMPTS
        _save_state(
            TRANSLATION_STATUS_EXHAUSTED
            if attempts >= MAX_ATTEMPTS
            else TRANSLATION_STATUS_FAILED,
            new_attempts=attempts,
            error=str(exc)[:500],
        )
        if exc.abort_batch:
            raise
        return False, str(exc)

    if not translated:
        _save_state(TRANSLATION_STATUS_SKIPPED, new_attempts=0)
        return False, None

    if not update_movie_host_translation(
        movie.id,
        {field: translated},
        allow_takeover_legacy_plugin=allow_takeover_legacy_plugin,
    ):
        _save_state(TRANSLATION_STATUS_SKIPPED)
        return False, None

    _save_state(TRANSLATION_STATUS_TRANSLATED, new_attempts=0, mark_translated=True)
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
    existing_rows = _load_existing_translation_rows(movies)
    work_items: list[tuple[Movie, MovieTranslation, list[tuple[str, str]]]] = []
    for movie in movies:
        row = existing_rows.get(movie.id) or _ensure_translation_row(movie)
        owners = movie.field_owners or {}
        pending_fields: list[tuple[str, str]] = []
        for field_name in ("title", "summary"):
            if not _is_batch_writable_owner(owners.get(field_name)):
                continue
            source_text = (getattr(row, f"raw_{field_name}") or "").strip()
            if not source_text:
                continue
            if parsed.movie_number or (
                getattr(row, f"{field_name}_status")
                in (TRANSLATION_STATUS_PENDING, TRANSLATION_STATUS_FAILED)
                and int(getattr(row, f"{field_name}_attempts") or 0) < MAX_ATTEMPTS
            ):
                pending_fields.append((field_name, source_text))
        if pending_fields:
            work_items.append((movie, row, pending_fields))
        else:
            stats["skipped"] += 1

    total = len(work_items)
    if work_items:
        prompts = _load_prompts(validated.target_language)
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
            row.save(only=_reset_summary_translation_fields(row, fetched_summary))

    prompts = _load_prompts(validated.target_language)
    factory = client_factory or OpenAITranslationClient
    translated = {"title": False, "summary": False}
    errors: list[str] = []

    with factory(validated) as client:
        for field_name in ("title", "summary"):
            if not _is_manual_writable_owner(owners.get(field_name)):
                continue
            source_text = (getattr(row, f"raw_{field_name}") or "").strip()
            if not source_text or (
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
                translated[field_name] = True
            elif err is not None:
                errors.append(err)

    refreshed = Movie.get_by_id(movie.id)
    refreshed_row = MovieTranslation.get(MovieTranslation.movie == movie.id)
    return MovieTranslateResultResource(
        movie_number=refreshed.movie_number,
        title=refreshed.title,
        summary=refreshed.summary,
        title_translated=translated["title"],
        summary_translated=translated["summary"],
        summary_backfilled=summary_backfilled,
        title_status=refreshed_row.title_status,
        summary_status=refreshed_row.summary_status,
        error_message="; ".join(errors) if errors else None,
    )


def reset_translation_states() -> int:
    """将内置翻译托管且含原文的翻译状态重置为待翻译，不改动影片主表与补简介状态。"""
    active_sync = (
        BackgroundTaskRun.select(BackgroundTaskRun.id)
        .where(
            BackgroundTaskRun.task_key == MOVIE_TRANSLATION_SYNC_TASK_KEY,
            BackgroundTaskRun.state.in_(ACTIVE_TASK_RUN_STATES),
        )
        .exists()
    )
    if active_sync:
        raise ApiError(
            409,
            "movie_translation_sync_running",
            translate("errors.movie_translation_sync_running"),
        )

    updates: dict[Any, Any] = {
        MovieTranslation.translated_at: None,
        MovieTranslation.updated_at: utc_now_for_db(),
    }
    reset_conditions = []
    for field_name in ("title", "summary"):
        raw_col = getattr(MovieTranslation, f"raw_{field_name}")
        status_col = getattr(MovieTranslation, f"{field_name}_status")
        attempts_col = getattr(MovieTranslation, f"{field_name}_attempts")
        error_col = getattr(MovieTranslation, f"{field_name}_error")
        owner = fn.jsonb_extract_path_text(Movie.field_owners, field_name)
        cond = (
            (fn.BTRIM(raw_col) != "")
            & (owner.is_null(True) | (owner == TRANSLATION_FIELD_OWNER))
            & (
                (status_col != TRANSLATION_STATUS_PENDING)
                | (attempts_col != 0)
                | (error_col != "")
            )
        )
        reset_conditions.append(cond)
        updates[status_col] = Case(None, ((cond, TRANSLATION_STATUS_PENDING),), status_col)
        updates[attempts_col] = Case(None, ((cond, 0),), attempts_col)
        updates[error_col] = Case(None, ((cond, ""),), error_col)

    with get_database().atomic():
        return (
            MovieTranslation.update(updates)
            .from_(Movie)
            .where(
                Movie.id == MovieTranslation.movie,
                Movie.is_blacklisted == False,
                reset_conditions[0] | reset_conditions[1],
            )
            .execute()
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
    sample_output: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    try:
        with factory(config) as client:
            output = normalize_translation(
                client.translate(
                    system_prompt=_TEST_SYSTEM_PROMPTS[config.target_language],
                    source_text="こんにちは",
                )
            )
            sample_output = output[:120] or None
    except TranslationError as exc:
        error_code, error_message = exc.code, exc.message
    except Exception as exc:
        error_code, error_message = "unexpected_error", str(exc)
    return MovieTranslationTestResource(
        ok=error_code is None,
        duration_ms=round((time.perf_counter() - started) * 1000),
        sample_output=sample_output,
        error_code=error_code,
        error_message=error_message,
    )
