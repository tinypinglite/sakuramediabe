"""外部扫描 JAV 媒体库的未匹配池（unmatched / ignored）管理与 4 出口操作。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from loguru import logger
from peewee import JOIN

from src.common import build_signed_media_url
from src.common.errors import ApiError
from src.common.movie_numbers import parse_movie_number_from_text
from src.common.runtime_time import utc_now_for_db
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    Actor,
    BackgroundTaskRun,
    Image,
    Media,
    MediaLibrary,
    Movie,
    MovieActor,
    MovieTag,
    Tag,
    get_database,
)
from src.model.catalog.movies import MOVIE_ACTOR_LIST_FIELD
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.playback.library_browse import (
    UnmatchedCreateMovieRequest,
    UnmatchedMediaMatchRequest,
    UnmatchedMediaMatchResponse,
    UnmatchedMediaResource,
    UnmatchedStatusUpdateResponse,
)
from src.schema.playback.media_libraries import MediaLibraryScanAcceptedResponse
from src.schema.transfers.media_import import ImportMetadataSearchResponse
from src.service.catalog import movie_collection_rule_service
from src.service.catalog.actor_resolution_service import ActorLookupIndex
from src.service.catalog.movie_metadata_service import CatalogImportService
from src.service.catalog.ownership_gateway import MANUAL_MOVIE_FIELD_OWNER
from src.service.catalog.plugin_sources import MetadataSourceService
from src.service.catalog.tag_service import resolve_tag_name
from src.service.helpers import (
    find_movie_by_number,
    normalized_number_contains,
    validate_page,
)
from src.service.playback import media_tag_service, media_thumbnail_service
from src.service.playback.operation_locks import MEDIA_LOCK, media_operation_lock
from src.service.playback.provider_helpers import (
    external_scan_connection_scope_key,
    require_scan_library,
)
from src.service.system.activity import task_runs
from src.service.transfers.imports import metadata_search_service

EXTERNAL_LIBRARY_UNMATCHED_RETRY_TASK_KEY = "external_library_unmatched_retry"


def _require_jav_scan_library(library_id: int) -> MediaLibrary:
    library = require_scan_library(library_id)
    if library.content_kind != LIBRARY_CONTENT_KIND_JAV:
        raise ApiError(
            422,
            "media_library_content_kind_unsupported",
            "仅 JAV 外部扫描媒体库支持未匹配池",
            {"library_id": library.id, "content_kind": library.content_kind},
        )
    return library


def _require_unmatched_media(library: MediaLibrary, media_id: int) -> Media:
    media = Media.get_or_none(Media.id == media_id, Media.library == library.id)
    if media is None:
        raise ApiError(404, "media_not_found", "未匹配媒体不存在")
    if media.match_status not in (
        Media.MATCH_STATUS_UNMATCHED,
        Media.MATCH_STATUS_IGNORED,
    ):
        raise ApiError(409, "media_already_matched", "该媒体已绑定到影片")
    return media


def _to_unmatched_resource(
    media: Media,
    *,
    deliveries: list[str],
    provider_key: str | None = None,
) -> UnmatchedMediaResource:
    play_url = (
        build_signed_media_url(media.id, delivery=deliveries[0])
        if media.valid and deliveries
        else None
    )
    preview = (
        ImageResource.from_attributes_model(media.preview_image)
        if media.preview_image_id is not None
        else None
    )
    return UnmatchedMediaResource(
        media_id=media.id,
        library_id=media.library_id,
        file_name=media.file_name,
        relative_path=media.relative_path or media.file_name,
        folder_path=media.folder_path or "",
        file_size_bytes=media.file_size_bytes,
        duration_seconds=media.duration_seconds,
        resolution=media.resolution,
        valid=media.valid,
        match_status=media.match_status,  # type: ignore[arg-type]
        match_error_reason=media.match_error_reason,
        match_error_detail=media.match_error_detail,
        parsed_movie_number=media.parsed_movie_number,
        preview_image=preview,
        play_url=play_url,
        play_provider_key=provider_key if play_url else None,
        playback_deliveries=deliveries,  # type: ignore[arg-type]
        created_at=media.created_at,
        updated_at=media.updated_at,
    )


def list_unmatched(
    library_id: int,
    *,
    status: str = "unmatched",
    reason: str | None = None,
    search: str | None = None,
    valid_only: bool = True,
    page: int = 1,
    page_size: int = 20,
) -> PageResponse[UnmatchedMediaResource]:
    library = _require_jav_scan_library(library_id)
    validate_page(
        page, page_size, error_code="invalid_unmatched_filter", max_page_size=200
    )
    if status not in (Media.MATCH_STATUS_UNMATCHED, Media.MATCH_STATUS_IGNORED):
        raise ApiError(422, "invalid_unmatched_filter", "无效的未匹配状态筛选")

    query = (
        Media.select(Media, Image)
        .join(Image, JOIN.LEFT_OUTER, on=(Media.preview_image == Image.id))
        .where(Media.library == library.id, Media.match_status == status)
    )
    if valid_only:
        query = query.where(Media.valid == True)
    if reason and reason.strip():
        query = query.where(Media.match_error_reason == reason.strip())
    if search and search.strip():
        kw = search.strip()
        search_condition = (
            Media.file_name.contains(kw)
            | Media.relative_path.contains(kw)
            | Media.parsed_movie_number.contains(kw)
        )
        number_condition = normalized_number_contains(Media.parsed_movie_number, kw)
        if number_condition is not None:
            search_condition = search_condition | number_condition
        query = query.where(search_condition)

    total = query.count()
    rows = list(
        query.order_by(Media.created_at.desc(), Media.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(library.provider_key)
        deliveries = list(bundle.playback_deliveries)
    except ProviderUnavailableError:
        deliveries = []
    return PageResponse[UnmatchedMediaResource](
        items=[
            _to_unmatched_resource(
                row, deliveries=deliveries, provider_key=library.provider_key
            )
            for row in rows
        ],
        page=page,
        page_size=page_size,
        total=total,
    )


def search_metadata(
    library_id: int, media_id: int, *, movie_number: str
) -> ImportMetadataSearchResponse:
    library = _require_jav_scan_library(library_id)
    _require_unmatched_media(library, media_id)
    return metadata_search_service.search_by_number(movie_number)


def _bind_media_to_movie(
    media: Media, movie: Movie, *, trigger_thumbnails: bool = True
) -> None:
    from src.service.playback import media_thumbnail_storage

    tag_rules = media_tag_service.load_active_rules()
    with get_database().atomic():
        media.movie = movie
        media.video_item = None
        media.match_status = Media.MATCH_STATUS_MATCHED
        media.match_error_reason = None
        media.match_error_detail = None
        media.parsed_movie_number = movie.movie_number
        media.thumbnail_generation_state = Media.THUMBNAIL_STATE_PENDING
        media.save()
        media_tag_service.attach_matching_tags(media, tag_rules)
        media_thumbnail_storage.adopt_for_media(media)
    if trigger_thumbnails and media.thumbnail_generation_state == Media.THUMBNAIL_STATE_PENDING:
        media_thumbnail_service.trigger_thumbnail_generation()


def match_media(
    library_id: int,
    media_id: int,
    payload: UnmatchedMediaMatchRequest,
) -> UnmatchedMediaMatchResponse:
    library = _require_jav_scan_library(library_id)
    if bool(payload.candidate_id) == bool(payload.movie_number):
        raise ApiError(
            422,
            "invalid_unmatched_match_request",
            "candidate_id 与 movie_number 必须且只能提供一个",
        )
    with media_operation_lock(MEDIA_LOCK, media_id):
        media = _require_unmatched_media(library, media_id)
        if payload.movie_number is not None:
            movie = find_movie_by_number(payload.movie_number)
            if movie is None:
                raise ApiError(404, "movie_not_found", "目标番号影片不存在")
        else:
            with (
                CatalogImportService() as catalog_import,
                metadata_search_service.fetch_candidate(payload.candidate_id or "") as (
                    detail,
                    source,
                ),
            ):
                movie, _created = catalog_import.import_movie(detail, source)
        _bind_media_to_movie(media, movie)
    return UnmatchedMediaMatchResponse(
        media_id=media.id,
        movie_id=movie.id,
        movie_number=movie.movie_number,
    )


def create_movie_for_unmatched(
    library_id: int,
    media_id: int,
    payload: UnmatchedCreateMovieRequest,
) -> UnmatchedMediaMatchResponse:
    library = _require_jav_scan_library(library_id)
    movie_number = payload.movie_number.strip()
    title = payload.title.strip()
    if not movie_number or not title:
        raise ApiError(422, "invalid_movie_payload", "番号与标题不能为空")

    release_dt: datetime | None = None
    if payload.release_date and payload.release_date.strip():
        raw_date = payload.release_date.strip()[:10]
        try:
            release_dt = datetime.strptime(raw_date, "%Y-%m-%d")
        except ValueError as exc:
            raise ApiError(
                422, "invalid_release_date", "发行日期格式必须为 YYYY-MM-DD"
            ) from exc

    with media_operation_lock(MEDIA_LOCK, media_id):
        media = _require_unmatched_media(library, media_id)
        existing = find_movie_by_number(movie_number)
        if existing is not None:
            raise ApiError(
                409,
                "movie_number_already_exists",
                "该番号影片已存在，可直接关联到已有影片",
                {"movie_number": existing.movie_number, "movie_id": existing.id},
            )

        cover_image = (
            media.preview_image
            if payload.use_preview_as_cover and media.preview_image_id is not None
            else None
        )
        field_owners: dict[str, str] = {"title": MANUAL_MOVIE_FIELD_OWNER}
        if payload.summary.strip():
            field_owners["summary"] = MANUAL_MOVIE_FIELD_OWNER
        if payload.maker_name and payload.maker_name.strip():
            field_owners["maker_name"] = MANUAL_MOVIE_FIELD_OWNER
        if payload.director_name and payload.director_name.strip():
            field_owners["director_name"] = MANUAL_MOVIE_FIELD_OWNER
        if cover_image is not None:
            field_owners["cover_image"] = MANUAL_MOVIE_FIELD_OWNER
        if payload.actor_names:
            field_owners[MOVIE_ACTOR_LIST_FIELD] = MANUAL_MOVIE_FIELD_OWNER

        actor_lookup = ActorLookupIndex()
        with get_database().atomic():
            movie = Movie.create(
                movie_number=movie_number,
                title=title,
                summary=payload.summary.strip(),
                release_date=release_dt,
                duration_minutes=max(0, round(media.duration_seconds / 60)),
                maker_name=(payload.maker_name or "").strip() or None,
                director_name=(payload.director_name or "").strip() or None,
                series_name=(payload.series_name or "").strip() or None,
                cover_image=cover_image,
                metadata_source={"source": "manual", "library_id": str(library.id)},
                field_owners=field_owners,
            )
            for raw_actor in payload.actor_names:
                name = (raw_actor or "").strip()
                if not name:
                    continue
                actor_id = actor_lookup.find_existing_id([name])
                actor = Actor.get_or_none(Actor.id == actor_id) if actor_id else None
                if actor is None:
                    actor = Actor.create(name=name, alias_name="")
                    actor_lookup.add_or_refresh(actor)
                MovieActor.get_or_create(movie=movie, actor=actor)
            for raw_tag in payload.tag_names:
                t_name = (raw_tag or "").strip()
                if not t_name:
                    continue
                tag, _ = Tag.get_or_create(name=resolve_tag_name(t_name))
                MovieTag.get_or_create(movie=movie, tag=tag)
            movie_collection_rule_service.evaluate_and_apply_for_movie(movie)
            _bind_media_to_movie(media, movie, trigger_thumbnails=False)
        if media.thumbnail_generation_state == Media.THUMBNAIL_STATE_PENDING:
            media_thumbnail_service.trigger_thumbnail_generation()

    return UnmatchedMediaMatchResponse(
        media_id=media.id,
        movie_id=movie.id,
        movie_number=movie.movie_number,
    )


def update_status(
    library_id: int,
    *,
    media_ids: list[int],
    match_status: str,
) -> UnmatchedStatusUpdateResponse:
    library = _require_jav_scan_library(library_id)
    if match_status not in (Media.MATCH_STATUS_IGNORED, Media.MATCH_STATUS_UNMATCHED):
        raise ApiError(422, "invalid_unmatched_status", "仅支持切换为 ignored 或 unmatched")
    updated = (
        Media.update(match_status=match_status, updated_at=utc_now_for_db())
        .where(
            Media.library == library.id,
            Media.id.in_(media_ids),
            Media.match_status.in_(
                (Media.MATCH_STATUS_UNMATCHED, Media.MATCH_STATUS_IGNORED)
            ),
        )
        .execute()
    )
    return UnmatchedStatusUpdateResponse(updated_count=int(updated))


def _active_retry_run_for_library(library_id: int) -> BackgroundTaskRun | None:
    return (
        BackgroundTaskRun.select()
        .where(
            BackgroundTaskRun.task_key == EXTERNAL_LIBRARY_UNMATCHED_RETRY_TASK_KEY,
            BackgroundTaskRun.mutex_key == f"external_unmatched_retry:{library_id}",
            BackgroundTaskRun.state.in_(("pending", "running")),
        )
        .order_by(BackgroundTaskRun.id.desc())
        .first()
    )


def enqueue_retry(
    library_id: int, *, media_ids: list[int] | None = None
) -> MediaLibraryScanAcceptedResponse:
    library = _require_jav_scan_library(library_id)
    existing = _active_retry_run_for_library(library.id)
    if existing is not None:
        return MediaLibraryScanAcceptedResponse(
            task_run_id=existing.id,
            task_key=existing.task_key,
            state=existing.state,
        )
    scope_key = external_scan_connection_scope_key(
        connection_id=library.connection_id
    )
    task_run = task_runs.create_task_run(
        task_key=EXTERNAL_LIBRARY_UNMATCHED_RETRY_TASK_KEY,
        task_name=f"重试未匹配媒体 · {library.name}",
        trigger_type="manual",
        mutex_key=f"external_unmatched_retry:{library.id}",
        scope_key=scope_key,
        params={
            "library_id": library.id,
            "media_ids": list(media_ids) if media_ids is not None else None,
        },
    )
    return MediaLibraryScanAcceptedResponse(
        task_run_id=task_run.id,
        task_key=task_run.task_key,
        state=task_run.state,
    )


def execute_retry_task(reporter, params: dict[str, Any]) -> dict[str, Any]:
    library = _require_jav_scan_library(int(params["library_id"]))
    scan_cfg = dict(library.scan_settings or {})
    fallback_online = bool(scan_cfg.get("fallback_online_scrape", True))
    media_ids = params.get("media_ids")
    query = Media.select().where(
        Media.library == library.id,
        Media.match_status == Media.MATCH_STATUS_UNMATCHED,
        Media.valid == True,
    )
    if isinstance(media_ids, list) and media_ids:
        query = query.where(Media.id.in_(media_ids))
    medias = list(query.order_by(Media.id.asc()))

    stats: dict[str, Any] = {
        "library_id": library.id,
        "total": len(medias),
        "matched": 0,
        "failed": 0,
        "matched_media_added": 0,
    }
    with CatalogImportService() as catalog_import:
        for idx, media in enumerate(medias, start=1):
            candidate_number = (
                media.parsed_movie_number
                or parse_movie_number_from_text(media.file_name)
                or (
                    parse_movie_number_from_text(media.relative_path)
                    if media.relative_path
                    else ""
                )
            )
            if not candidate_number:
                stats["failed"] += 1
            else:
                try:
                    existing = find_movie_by_number(candidate_number)
                    if existing is not None:
                        movie = existing
                    elif fallback_online:
                        movie, _ = MetadataSourceService.import_by_number(
                            candidate_number, catalog_import
                        )
                    else:
                        stats["failed"] += 1
                        movie = None
                    if movie is not None:
                        with media_operation_lock(MEDIA_LOCK, media.id):
                            fresh = Media.get_or_none(Media.id == media.id)
                            if (
                                fresh is not None
                                and fresh.valid
                                and fresh.match_status == Media.MATCH_STATUS_UNMATCHED
                            ):
                                _bind_media_to_movie(
                                    fresh, movie, trigger_thumbnails=False
                                )
                                stats["matched"] += 1
                                stats["matched_media_added"] += 1
                except Exception as exc:
                    stats["failed"] += 1
                    logger.warning(
                        "Unmatched retry failed media_id={} number={} detail={}",
                        media.id,
                        candidate_number,
                        exc,
                    )
            if reporter is not None:
                reporter.emit(
                    current=idx,
                    total=len(medias),
                    text=f"重试未匹配 {idx}/{len(medias)}（成功 {stats['matched']} · 失败 {stats['failed']}）",
                    summary_patch=stats,
                )
    if stats["matched_media_added"] > 0:
        media_thumbnail_service.trigger_thumbnail_generation()
    return stats


__all__ = [
    "EXTERNAL_LIBRARY_UNMATCHED_RETRY_TASK_KEY",
    "create_movie_for_unmatched",
    "enqueue_retry",
    "execute_retry_task",
    "list_unmatched",
    "match_media",
    "search_metadata",
    "update_status",
]
