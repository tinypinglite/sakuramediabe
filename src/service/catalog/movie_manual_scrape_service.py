"""影片详情手动单源刮削：预览（含图片暂存与签名 URL）与按字段选择性落库。"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from src.common.errors import ApiError, ImageDownloadError
from src.common.file_signatures import build_signed_image_url
from src.common.media_paths import (
    MANUAL_SCRAPE_PREVIEWS_SUBDIR,
    manual_scrape_previews_root,
)
from src.common.utils import atomic_write_bytes
from src.i18n.text import resolve_text
from src.metadata.errors import MetadataNotFoundError
from src.model import (
    Image,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieTag,
    get_database,
)
from src.plugins.extensions.metadata import (
    MetadataField,
    PluginMetadataActor,
    metadata_source_matches_number,
    metadata_source_provided_fields,
)
from src.schema.catalog.movies import (
    MovieDetailResource,
    MovieManualScrapeActorResource,
    MovieManualScrapePreviewResource,
    MovieManualScrapeSourceResource,
)
from src.service.catalog import (
    actor_resolution_service,
    movie_collection_rule_service,
    movie_service,
    movie_translation_service,
)
from src.service.catalog.movie_image_service import (
    MovieImageService,
    finalize_movie_image_updates,
)
from src.service.catalog.movie_metadata_service import (
    attach_movie_plot_images,
    link_movie_actors,
    link_movie_tags,
)
from src.service.catalog.ownership_gateway import (
    release_movie_actor_list_ownership,
    release_movie_image_owners,
    update_movie_host_metadata_override,
)
from src.service.catalog.plugin_sources import (
    MetadataSourceError,
    MetadataSourceService,
)
from src.service.catalog.tag_service import resolve_tag_name

PREVIEW_TTL_SECONDS = 30 * 60
MAX_STAGED_PREVIEWS = 50
_SESSION_FILENAME = "session.json"
_APPLYING_PREFIX = ".applying-"
_PREVIEW_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")

MANUAL_SCRAPE_FIELD_ORDER: tuple[MetadataField, ...] = (
    "title",
    "summary",
    "cover_image",
    "plot_images",
    "release_date",
    "duration_minutes",
    "maker_name",
    "director_name",
    "series_name",
    "actors",
    "tags",
)


class _StagedManualScrapeSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str
    movie_id: int
    movie_number: str
    created_at: float
    expires_at: float
    source: dict[str, str | None]
    title: str | None = None
    summary: str = ""
    release_date: str | None = None
    duration_minutes: int | None = None
    maker_name: str | None = None
    director_name: str | None = None
    series_name: str | None = None
    actors: list[PluginMetadataActor] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    cover_file: str | None = None
    plot_files: list[str] = Field(default_factory=list)
    cover_image_warning: str | None = None
    failed_plot_image_count: int = 0


def _preview_not_found_error(
    preview_id: str, *, movie_number: str | None = None
) -> ApiError:
    details: dict[str, str] = {"preview_id": preview_id}
    if movie_number is not None:
        details["movie_number"] = movie_number
    return ApiError(
        404,
        "movie_manual_scrape_preview_not_found",
        "手动刮削预览不存在或已过期",
        details,
    )


def _preview_dir(preview_id: str) -> Path:
    if not _PREVIEW_ID_PATTERN.match(preview_id or ""):
        raise _preview_not_found_error(preview_id)
    return manual_scrape_previews_root() / preview_id


def _safe_staged_file(staging_dir: Path, relative_name: str | None) -> Path | None:
    if not relative_name:
        return None
    resolved_dir = staging_dir.resolve()
    candidate = (resolved_dir / relative_name).resolve()
    try:
        candidate.relative_to(resolved_dir)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _preview_image_url(preview_id: str, relative_name: str) -> str:
    return build_signed_image_url(
        f"{MANUAL_SCRAPE_PREVIEWS_SUBDIR}/{preview_id}/{relative_name}"
    )


def _available_fields(
    session: _StagedManualScrapeSession, staging_dir: Path
) -> list[MetadataField]:
    checks: dict[MetadataField, bool] = {
        "title": bool(session.title and session.title.strip()),
        "summary": bool(session.summary and session.summary.strip()),
        "cover_image": _safe_staged_file(staging_dir, session.cover_file) is not None,
        "plot_images": bool(session.plot_files)
        and all(
            _safe_staged_file(staging_dir, name) is not None
            for name in session.plot_files
        ),
        "release_date": session.release_date is not None,
        "duration_minutes": (
            session.duration_minutes is not None and session.duration_minutes > 0
        ),
        "maker_name": bool(session.maker_name and session.maker_name.strip()),
        "director_name": bool(session.director_name and session.director_name.strip()),
        "series_name": bool(session.series_name and session.series_name.strip()),
        "actors": bool(session.actors),
        "tags": bool(session.tags),
    }
    return [field_name for field_name in MANUAL_SCRAPE_FIELD_ORDER if checks[field_name]]


def _sweep_staged_previews(
    *, now: float | None = None, enforce_limit: bool = True
) -> int:
    """清理过期的暂存预览目录，并按需在超出数量上限时淘汰最旧条目。"""
    root = manual_scrape_previews_root()
    if not root.is_dir() or root.is_symlink():
        return 0
    current_ts = time.time() if now is None else now
    active: list[tuple[float, Path]] = []
    deleted = 0
    for entry in root.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        session_file = entry / _SESSION_FILENAME
        created_at: float | None = None
        expired = False
        if session_file.is_file():
            try:
                raw = json.loads(session_file.read_text(encoding="utf-8"))
                created_at = float(raw.get("created_at", 0))
                expires_at = float(raw.get("expires_at", 0))
                expired = current_ts >= expires_at
            except (OSError, ValueError, TypeError):
                expired = True
        else:
            try:
                mtime = entry.stat().st_mtime
                expired = (current_ts - mtime) >= PREVIEW_TTL_SECONDS
                created_at = mtime
            except OSError:
                expired = True
        if expired:
            shutil.rmtree(entry, ignore_errors=True)
            deleted += 1
        elif not entry.name.startswith(_APPLYING_PREFIX):
            # 正在应用中的目录（.applying-*）不参与数量淘汰，仅受 TTL 兜底回收。
            active.append((created_at or 0.0, entry))

    if enforce_limit and len(active) >= MAX_STAGED_PREVIEWS:
        active.sort(key=lambda item: item[0])
        overflow = len(active) - MAX_STAGED_PREVIEWS + 1
        for _ts, stale_dir in active[:overflow]:
            shutil.rmtree(stale_dir, ignore_errors=True)
            deleted += 1
    return deleted


def cleanup_expired_previews(*, now: float | None = None) -> int:
    """供活动中心定时清理任务回收已过期的手动刮削预览暂存目录。"""
    return _sweep_staged_previews(now=now, enforce_limit=False)


def _load_session(
    movie: Movie, preview_id: str
) -> tuple[_StagedManualScrapeSession, Path]:
    staging_dir = _preview_dir(preview_id)
    session_file = staging_dir / _SESSION_FILENAME
    if not session_file.is_file():
        raise _preview_not_found_error(preview_id, movie_number=movie.movie_number)
    try:
        session = _StagedManualScrapeSession.model_validate_json(
            session_file.read_text(encoding="utf-8")
        )
    except Exception as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise _preview_not_found_error(
            preview_id, movie_number=movie.movie_number
        ) from exc

    if time.time() >= session.expires_at:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise _preview_not_found_error(preview_id, movie_number=movie.movie_number)

    if session.movie_id != movie.id:
        raise _preview_not_found_error(preview_id, movie_number=movie.movie_number)
    return session, staging_dir


def list_manual_scrape_sources(
    movie_number: str,
) -> list[MovieManualScrapeSourceResource]:
    """返回当前所有已启用元数据插件，并标注是否匹配该影片的默认番号路由。"""
    movie, _ = movie_service.require_movie_by_normalized_number(movie_number)
    items: list[MovieManualScrapeSourceResource] = []
    for plugin_id, name, name_i18n, source in (
        MetadataSourceService.enabled_plugin_sources()
    ):
        supported_kinds = getattr(source, "supported_number_kinds", None)
        supported_prefixes = getattr(source, "supported_prefixes", ()) or ()
        excluded_prefixes = getattr(source, "excluded_prefixes", ()) or ()
        provided_set = metadata_source_provided_fields(source)
        items.append(
            MovieManualScrapeSourceResource(
                plugin_id=plugin_id,
                display_name=resolve_text(name, name_i18n),
                matches_movie_number=metadata_source_matches_number(
                    source, movie.movie_number
                ),
                supported_number_kinds=(
                    list(supported_kinds) if supported_kinds is not None else None
                ),
                supported_prefixes=list(supported_prefixes),
                excluded_prefixes=list(excluded_prefixes),
                provided_fields=[
                    field_name
                    for field_name in MANUAL_SCRAPE_FIELD_ORDER
                    if field_name in provided_set
                ],
            )
        )
    return items


def preview_manual_scrape(
    movie_number: str,
    plugin_id: str,
    *,
    query_movie_number: str | None = None,
) -> MovieManualScrapePreviewResource:
    """使用指定单个元数据插件抓取并暂存图片，返回可供前端对比选择的预览结果。"""
    movie, normalized_movie_number = movie_service.require_movie_by_normalized_number(
        movie_number
    )
    if not MetadataSourceService.is_plugin_enabled(plugin_id):
        raise ApiError(
            404,
            "movie_manual_scrape_source_not_found",
            "指定的元数据插件未启用或不存在",
            {"movie_number": movie.movie_number, "plugin_id": plugin_id},
        )

    search_number = (query_movie_number or "").strip() or normalized_movie_number
    _sweep_staged_previews()
    preview_id = uuid4().hex
    staging_dir = manual_scrape_previews_root() / preview_id
    try:
        fetched = MetadataSourceService.fetch_plugin_manual(
            plugin_id, search_number, staging_dir
        )
    except MetadataNotFoundError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise ApiError(
            404,
            "movie_metadata_not_found",
            "该元数据来源未找到此影片",
            {
                "movie_number": movie.movie_number,
                "queried_movie_number": search_number,
                "plugin_id": plugin_id,
            },
        ) from exc
    except MetadataSourceError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise ApiError(
            502,
            "movie_manual_scrape_failed",
            "手动刮削失败",
            {
                "movie_number": movie.movie_number,
                "queried_movie_number": search_number,
                "plugin_id": plugin_id,
                "source_errors": [item.as_dict() for item in exc.failures],
                "detail": str(exc),
            },
        ) from exc
    except Exception as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        logger.exception(
            "Manual scrape preview failed movie_number={} queried={} plugin={} detail={}",
            movie.movie_number,
            search_number,
            plugin_id,
            exc,
        )
        raise ApiError(
            502,
            "movie_manual_scrape_failed",
            "手动刮削失败",
            {
                "movie_number": movie.movie_number,
                "queried_movie_number": search_number,
                "plugin_id": plugin_id,
                "detail": str(exc),
            },
        ) from exc

    now = time.time()
    expires_at = now + PREVIEW_TTL_SECONDS
    draft = fetched.draft
    # 预览阶段即按宿主标签规范化映射并去重，确保预览与落库一致、前端对比无误报。
    resolved_tags = list(
        dict.fromkeys(
            resolve_tag_name(tag.strip())
            for tag in draft.tags
            if tag and tag.strip()
        )
    )
    session = _StagedManualScrapeSession(
        preview_id=preview_id,
        movie_id=movie.id,
        movie_number=movie.movie_number,
        created_at=now,
        expires_at=expires_at,
        source=dict(fetched.source),
        title=draft.title,
        summary=draft.summary,
        release_date=(
            draft.release_date.isoformat() if draft.release_date is not None else None
        ),
        duration_minutes=draft.duration_minutes,
        maker_name=draft.maker_name,
        director_name=draft.director_name,
        series_name=draft.series_name,
        actors=list(draft.actors),
        tags=resolved_tags,
        cover_file=fetched.cover_file,
        plot_files=list(fetched.plot_files),
        cover_image_warning=fetched.cover_image_warning,
        failed_plot_image_count=fetched.failed_plot_image_count,
    )
    atomic_write_bytes(
        staging_dir / _SESSION_FILENAME,
        session.model_dump_json().encode("utf-8"),
    )

    available = _available_fields(session, staging_dir)
    return MovieManualScrapePreviewResource(
        preview_id=preview_id,
        expires_at=datetime.fromtimestamp(expires_at, tz=timezone.utc),
        movie_number=movie.movie_number,
        queried_movie_number=search_number,
        source=session.source,
        available_fields=available,
        title=session.title,
        summary=session.summary,
        release_date=session.release_date,
        duration_minutes=session.duration_minutes,
        maker_name=session.maker_name,
        director_name=session.director_name,
        series_name=session.series_name,
        actors=[
            MovieManualScrapeActorResource(
                name=actor.name,
                alias_names=list(actor.alias_names),
                gender=actor.gender,
            )
            for actor in session.actors
        ],
        tags=list(session.tags),
        cover_image_url=(
            _preview_image_url(preview_id, session.cover_file)
            if session.cover_file is not None and "cover_image" in available
            else None
        ),
        plot_image_urls=(
            [
                _preview_image_url(preview_id, name)
                for name in session.plot_files
            ]
            if "plot_images" in available
            else []
        ),
        cover_image_warning=session.cover_image_warning,
        failed_plot_image_count=session.failed_plot_image_count,
    )


def _claim_preview_dir(
    staging_dir: Path, preview_id: str, movie_number: str
) -> Path:
    """原子重命名暂存目录以排他消费本次预览，防止并发重复 apply。"""
    claimed_dir = staging_dir.with_name(
        f"{_APPLYING_PREFIX}{preview_id}-{uuid4().hex}"
    )
    try:
        os.rename(staging_dir, claimed_dir)
    except OSError as exc:
        raise _preview_not_found_error(preview_id, movie_number=movie_number) from exc
    return claimed_dir


def _restore_claimed_dir(claimed_dir: Path, staging_dir: Path) -> None:
    """应用失败时尽量还原暂存目录以便用户重试；还原失败则直接清理。"""
    if not claimed_dir.exists():
        return
    try:
        if not staging_dir.exists():
            os.rename(claimed_dir, staging_dir)
            return
    except OSError:
        pass
    shutil.rmtree(claimed_dir, ignore_errors=True)


def apply_manual_scrape(
    movie_number: str,
    preview_id: str,
    fields: Sequence[MetadataField],
) -> MovieDetailResource:
    """将暂存预览中用户勾选的字段选择性写入影片并回收暂存目录。"""
    movie, _ = movie_service.require_movie_by_normalized_number(movie_number)
    session, staging_dir = _load_session(movie, preview_id)

    selected = list(dict.fromkeys(fields))
    if not selected:
        raise ApiError(
            422,
            "movie_manual_scrape_field_unavailable",
            "所选字段在本次刮削结果中不可用",
            {"movie_number": movie.movie_number},
        )
    selected_set = set(selected)
    available = set(_available_fields(session, staging_dir))
    unavailable = [name for name in selected if name not in available]
    if unavailable:
        raise ApiError(
            422,
            "movie_manual_scrape_field_unavailable",
            "所选字段在本次刮削结果中不可用",
            {"movie_number": movie.movie_number, "fields": unavailable},
        )

    claimed_dir = _claim_preview_dir(staging_dir, preview_id, movie.movie_number)
    try:
        cover_path: str | None = None
        if "cover_image" in selected_set:
            resolved_cover = _safe_staged_file(claimed_dir, session.cover_file)
            if resolved_cover is None:
                shutil.rmtree(claimed_dir, ignore_errors=True)
                raise _preview_not_found_error(
                    preview_id, movie_number=movie.movie_number
                )
            cover_path = str(resolved_cover)

        plot_paths: list[str] = []
        if "plot_images" in selected_set:
            for name in session.plot_files:
                resolved_plot = _safe_staged_file(claimed_dir, name)
                if resolved_plot is None:
                    shutil.rmtree(claimed_dir, ignore_errors=True)
                    raise _preview_not_found_error(
                        preview_id, movie_number=movie.movie_number
                    )
                plot_paths.append(str(resolved_plot))

        with MovieImageService() as image_service:
            actors = (
                actor_resolution_service.resolve_movie_actors(
                    session.actors, image_service=image_service
                )
                if "actors" in selected_set
                else []
            )
            image_context = (
                image_service.prepare_metadata_images(
                    movie.movie_number,
                    cover_path,
                    plot_paths,
                    generate_thin_cover=False,
                )
                if (cover_path is not None or plot_paths)
                else nullcontext((None, [], None))
            )
            obsolete_images: list[Image] = []
            old_plot_image_ids: list[int] = []
            images_changed = False
            needs_thin_cover_refresh = False
            movie_id = movie.id

            with image_context as (
                cover_task,
                plot_tasks,
                _thin,
            ), get_database().atomic():
                locked = Movie.select().where(Movie.id == movie.id).for_update().get()
                old_cover = locked.cover_image
                old_plot_links = (
                    list(
                        MoviePlotImage.select(MoviePlotImage, Image)
                        .join(Image)
                        .where(MoviePlotImage.movie == locked.id)
                        .order_by(MoviePlotImage.id)
                    )
                    if "plot_images" in selected_set
                    else []
                )

                direct_save_cols: list = []
                if "release_date" in selected_set and session.release_date is not None:
                    locked.release_date = date.fromisoformat(session.release_date)
                    direct_save_cols.append(Movie.release_date)
                if (
                    "duration_minutes" in selected_set
                    and session.duration_minutes is not None
                ):
                    locked.duration_minutes = session.duration_minutes
                    direct_save_cols.append(Movie.duration_minutes)
                if "series_name" in selected_set and session.series_name:
                    locked.series = Movie.resolve_series(session.series_name)
                    direct_save_cols.append(Movie.series)
                if not (locked.metadata_source or {}).get("plugin_id") or {
                    "title",
                    "cover_image",
                }.issubset(selected_set):
                    locked.metadata_source = session.source
                    direct_save_cols.append(Movie.metadata_source)
                if direct_save_cols:
                    locked.save(only=direct_save_cols)

                protected_fields: dict[str, object] = {}
                if "title" in selected_set and session.title:
                    protected_fields["title"] = session.title
                if "summary" in selected_set and session.summary.strip():
                    protected_fields["summary"] = session.summary
                if "maker_name" in selected_set and session.maker_name:
                    protected_fields["maker_name"] = session.maker_name
                if "director_name" in selected_set and session.director_name:
                    protected_fields["director_name"] = session.director_name
                if protected_fields:
                    update_movie_host_metadata_override(locked.id, protected_fields)
                    # 同步移除内存中的已释放 owner，避免后续读到陈旧状态。
                    if locked.field_owners:
                        locked.field_owners = {
                            k: v
                            for k, v in locked.field_owners.items()
                            if k not in protected_fields
                        }

                if "title" in selected_set or "summary" in selected_set:
                    movie_translation_service.sync_manual_scraped_movie_source_text(
                        locked,
                        raw_title=session.title if "title" in selected_set else None,
                        raw_summary=(
                            session.summary if "summary" in selected_set else None
                        ),
                    )

                if "actors" in selected_set:
                    MovieActor.delete().where(MovieActor.movie == locked.id).execute()
                    link_movie_actors(locked, actors)
                    release_movie_actor_list_ownership(locked.id)

                if "tags" in selected_set:
                    MovieTag.delete().where(MovieTag.movie == locked.id).execute()
                    link_movie_tags(locked, session.tags)

                if "duration_minutes" in selected_set or "tags" in selected_set:
                    movie_collection_rule_service.evaluate_and_apply_for_movie(locked)

                image_owner_releases: list[str] = []
                cover_changed = False
                if "cover_image" in selected_set and cover_task is not None:
                    new_cover = image_service.persist_prepared_image(cover_task)
                    if new_cover is not None:
                        locked.cover_image = new_cover
                        locked.cover_image_search_index_status = (
                            Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING
                        )
                        locked.save(
                            only=[
                                Movie.cover_image,
                                Movie.cover_image_search_index_status,
                            ]
                        )
                        images_changed = True
                        cover_changed = True
                        image_owner_releases.append("cover_image")
                        if old_cover is not None and old_cover.id != new_cover.id:
                            obsolete_images.append(old_cover)

                if "plot_images" in selected_set and plot_tasks:
                    MoviePlotImage.delete().where(
                        MoviePlotImage.movie == locked.id
                    ).execute()
                    attach_movie_plot_images(locked, image_service, plot_tasks)
                    images_changed = True
                    image_owner_releases.append("plot_images")
                    obsolete_images.extend(link.image for link in old_plot_links)
                    old_plot_image_ids = [link.id for link in old_plot_links]

                if image_owner_releases:
                    release_movie_image_owners(locked.id, image_owner_releases)

                old_plot_image_record_ids = {link.image_id for link in old_plot_links}
                thin_cover_invalidated = (
                    locked.thin_cover_image_id is None
                    or locked.thin_cover_image_id in old_plot_image_record_ids
                )
                needs_thin_cover_refresh = cover_changed or (
                    "plot_images" in selected_set and thin_cover_invalidated
                )
                movie_id = locked.id

            if images_changed:
                finalize_movie_image_updates(
                    movie_id,
                    movie.movie_number,
                    image_service,
                    obsolete_images=obsolete_images,
                    old_plot_image_ids=old_plot_image_ids,
                    refresh_thin_cover=needs_thin_cover_refresh,
                )
    except ApiError:
        _restore_claimed_dir(claimed_dir, staging_dir)
        raise
    except Exception as exc:
        _restore_claimed_dir(claimed_dir, staging_dir)
        if isinstance(exc, ImageDownloadError):
            logger.warning(
                "Manual scrape apply image failed movie_number={} preview_id={} detail={}",
                movie.movie_number,
                preview_id,
                exc,
            )
        else:
            logger.exception(
                "Manual scrape apply failed movie_number={} preview_id={} detail={}",
                movie.movie_number,
                preview_id,
                exc,
            )
        raise ApiError(
            502,
            "movie_manual_scrape_apply_failed",
            "应用手动刮削结果失败",
            {
                "movie_number": movie.movie_number,
                "preview_id": preview_id,
                "detail": str(exc),
            },
        ) from exc

    shutil.rmtree(claimed_dir, ignore_errors=True)
    logger.info(
        "Manual scrape applied movie_id={} movie_number={} source={} fields={}",
        movie.id,
        movie.movie_number,
        session.source.get("plugin_id"),
        selected,
    )
    return movie_service.get_movie_detail(movie.movie_number)


def discard_manual_scrape_preview(movie_number: str, preview_id: str) -> None:
    """幂等清理未采用的手动刮削预览目录。"""
    movie, _ = movie_service.require_movie_by_normalized_number(movie_number)
    if not _PREVIEW_ID_PATTERN.match(preview_id or ""):
        return
    staging_dir = manual_scrape_previews_root() / preview_id
    if not staging_dir.is_dir():
        return
    session_file = staging_dir / _SESSION_FILENAME
    if session_file.is_file():
        try:
            raw = json.loads(session_file.read_text(encoding="utf-8"))
            if raw.get("movie_id") != movie.id:
                return
        except (OSError, ValueError, TypeError):
            pass
    shutil.rmtree(staging_dir, ignore_errors=True)
