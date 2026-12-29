"""影片元数据导入（新片入库、SSE 检索导入）与存量影片刷新。"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import nullcontext
from pathlib import Path

from loguru import logger
from peewee import IntegrityError

from src.common import normalize_movie_number
from src.common.errors import ApiError, ImageDownloadError
from src.common.runtime_time import utc_now_for_db
from src.metadata.errors import MetadataNotFoundError
from src.model import (
    Actor,
    Image,
    Media,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieTag,
    Tag,
    get_database,
)
from src.model.catalog.movies import MOVIE_ACTOR_LIST_FIELD
from src.plugins.extensions.metadata import PluginMovieMetadata
from src.schema.catalog.movies import MovieListItemResource
from src.service.catalog import (
    actor_resolution_service,
    movie_collection_rule_service,
    movie_query_service,
    movie_service,
    movie_translation_service,
)
from src.service.catalog.actor_resolution_service import ActorLookupIndex
from src.service.catalog.movie_image_service import (
    ImagePersistTask,
    MovieImageService,
    ThinCoverResolution,
    apply_thin_cover_resolution,
    finalize_movie_image_updates,
)
from src.service.catalog.nfo_import_service import resolve_nfo_actors
from src.service.catalog.ownership_gateway import (
    NFO_FIELD_OWNER,
    apply_movie_nfo_updates,
    update_movie_host_unowned,
)
from src.service.catalog.plugin_sources import (
    MetadataSourceError,
    MetadataSourceService,
)
from src.service.catalog.tag_service import resolve_tag_name
from src.service.helpers import find_movie_by_number

__all__ = [
    "CatalogImportService",
    "ImageDownloadError",
    "ImagePersistTask",
    "ThinCoverResolution",
    "attach_movie_plot_images",
    "link_movie_actors",
    "link_movie_tags",
    "refresh_movie_metadata",
    "stream_search_and_upsert_movie",
]


def link_movie_actors(movie: Movie, actors: Sequence[Actor]) -> None:
    for actor in actors:
        MovieActor.get_or_create(movie=movie, actor=actor)


def link_movie_tags(movie: Movie, tag_names: Sequence[str]) -> None:
    for name in dict.fromkeys(tag.strip() for tag in tag_names if tag and tag.strip()):
        tag, _ = Tag.get_or_create(name=resolve_tag_name(name))
        MovieTag.get_or_create(movie=movie, tag=tag)


def attach_movie_plot_images(
    movie: Movie,
    image_service: MovieImageService,
    plot_tasks: Sequence[ImagePersistTask],
) -> dict[int, Image]:
    persisted = image_service.persist_prepared_images(plot_tasks)
    by_index: dict[int, Image] = {}
    for task in plot_tasks:
        image = persisted.get(task.relative_path)
        if image is None:
            continue
        MoviePlotImage.create(movie=movie, image=image)
        if task.plot_index is not None:
            by_index[task.plot_index] = image
    return by_index


class CatalogImportService:
    """把元数据插件交付的完整影片资料导入本地目录。"""

    def __init__(
        self,
        image_downloader: Callable[[str, Path], None] | None = None,
        persist_lock=None,
    ):
        self.image_service = MovieImageService(image_downloader=image_downloader)
        self.persist_lock = persist_lock
        self.actor_lookup = ActorLookupIndex()

    def close(self) -> None:
        self.image_service.close()

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def reset_actor_lookup(self) -> None:
        """每批导入开始时丢弃旧快照；首次演员查找会重新加载。"""
        self.actor_lookup.invalidate()

    def import_movie(
        self,
        detail: PluginMovieMetadata,
        source: dict[str, str | None],
        *,
        force_subscribed: bool = False,
    ) -> tuple[Movie, bool]:
        """按番号新建影片；已存在则原样返回，不更新任何字段。"""
        existing = find_movie_by_number(detail.movie_number)
        if existing is not None:
            return existing, False

        actors = actor_resolution_service.resolve_movie_actors(
            detail.actors,
            image_service=self.image_service,
            lookup=self.actor_lookup,
        )
        with self.image_service.prepare_packed_metadata_images(
            detail.movie_number,
            detail.cover_image_path,
            detail.plot_image_paths,
        ) as (cover, plots, thin, commit_pack):
            try:
                with self.persist_lock or nullcontext(), get_database().atomic():
                    existing = find_movie_by_number(detail.movie_number)
                    if existing is not None:
                        return existing, False
                    movie = Movie.create(
                        movie_number=detail.movie_number,
                        title=detail.title,
                        summary=detail.summary,
                        release_date=detail.release_date,
                        duration_minutes=detail.duration_minutes,
                        maker_name=detail.maker_name,
                        director_name=detail.director_name,
                        series=Movie.resolve_series(detail.series_name),
                        cover_image=self.image_service.persist_prepared_image(cover),
                        metadata_source=source,
                        is_subscribed=force_subscribed,
                        subscribed_at=utc_now_for_db() if force_subscribed else None,
                    )
                    link_movie_actors(movie, actors)
                    link_movie_tags(movie, detail.tags)
                    movie_collection_rule_service.evaluate_and_apply_for_movie(movie)
                    by_index = attach_movie_plot_images(movie, self.image_service, plots)
                    apply_thin_cover_resolution(
                        self.image_service, movie, None, thin, by_index
                    )
                    movie_translation_service.record_imported_movie_source_text(
                        movie,
                        raw_title=detail.title,
                        raw_summary=detail.summary,
                    )
                    commit_pack()
            except IntegrityError:
                existing = find_movie_by_number(detail.movie_number)
                if existing is None:
                    raise
                return existing, False
        logger.info(
            "Catalog import finished movie_id={} movie_number={} source={}",
            movie.id,
            movie.movie_number,
            source.get("plugin_id"),
        )
        return movie, True


def _serialize_movie_list_item(movie: Movie) -> dict:
    loaded = (
        movie_query_service.movie_list_query(
            movie_query_service.MovieListFilter(blacklisted=movie.is_blacklisted)
        )
        .where(Movie.id == movie.id)
        .get_or_none()
        or movie
    )
    movie_query_service.attach_movie_list_media([loaded])
    return MovieListItemResource.from_attributes_model(loaded).model_dump(
        exclude={"can_play"}
    )


def stream_search_and_upsert_movie(movie_number: str) -> Iterator[tuple[str, dict]]:
    """按番号搜索元数据插件并导入影片，使用 SSE 输出进度。"""
    normalized_movie_number = normalize_movie_number(movie_number)
    yield "search_started", {"movie_number": normalized_movie_number}

    if not normalized_movie_number:
        yield "completed", {
            "success": False,
            "reason": "movie_number_not_found",
            "movies": [],
        }
        return

    existing = find_movie_by_number(normalized_movie_number)
    if existing is not None:
        yield "completed", {
            "success": True,
            "movies": [_serialize_movie_list_item(existing)],
            "failed_items": [],
            "stats": {
                "total": 1,
                "created_count": 0,
                "already_exists_count": 1,
                "failed_count": 0,
            },
        }
        return

    try:
        with MetadataSourceService.fetch(normalized_movie_number) as outcome:
            detail = outcome.detail
            source = outcome.source
            source_errors = [item.as_dict() for item in outcome.source_errors]
            yield "movie_found", {
                "movies": [
                    {
                        "movie_number": detail.movie_number,
                        "title": detail.title,
                        "source_name": source.get("display_name"),
                    }
                ],
                "total": 1,
                "source_errors": source_errors,
            }
            yield "upsert_started", {"total": 1}

            stats = {
                "total": 1,
                "created_count": 0,
                "already_exists_count": 0,
                "failed_count": 0,
            }
            failed_items: list[dict[str, str]] = []
            imported_movie: dict | None = None
            with CatalogImportService() as service:
                try:
                    movie, created = service.import_movie(detail, source)
                    imported_movie = _serialize_movie_list_item(movie)
                    stats[
                        "created_count" if created else "already_exists_count"
                    ] += 1
                except Exception as exc:
                    stats["failed_count"] += 1
                    is_image_error = isinstance(exc, ImageDownloadError)
                    if not is_image_error:
                        logger.exception(
                            "Movie metadata import failed movie_number={} detail={}",
                            normalized_movie_number,
                            exc,
                        )
                    failed_items.append(
                        {
                            "movie_number": normalized_movie_number,
                            "reason": (
                                "image_download_failed"
                                if is_image_error
                                else "upsert_failed"
                            ),
                            "detail": str(exc),
                        }
                    )

            yield "upsert_finished", stats
            completed = {
                "success": imported_movie is not None,
                "movies": [imported_movie] if imported_movie is not None else [],
                "failed_items": failed_items,
                "source_errors": source_errors,
                "stats": stats,
            }
            if imported_movie is None:
                completed["reason"] = "internal_error"
            yield "completed", completed
    except MetadataNotFoundError:
        yield "completed", {
            "success": False,
            "reason": "movie_not_found",
            "movies": [],
        }
    except MetadataSourceError as exc:
        logger.warning(
            "Movie metadata sources failed movie_number={} detail={}",
            normalized_movie_number,
            exc,
        )
        yield "completed", {
            "success": False,
            "reason": "metadata_fetch_failed",
            "movies": [],
            "source_errors": [item.as_dict() for item in exc.failures],
        }
    except Exception as exc:
        logger.exception(
            "Movie metadata search failed movie_number={} detail={}",
            normalized_movie_number,
            exc,
        )
        yield "completed", {
            "success": False,
            "reason": "internal_error",
            "movies": [],
        }


def refresh_movie_metadata(movie_number: str):
    """刷新已存在影片元数据：外部扫描库优先局部同步同级目录字幕与 NFO，其余走在线插件。"""
    from src.service.playback import external_scan_service

    movie, normalized_movie_number = movie_service.require_movie_by_normalized_number(
        movie_number
    )
    sidecar_sync = external_scan_service.sync_movie_external_sidecars(movie)
    if sidecar_sync.nfo_payload is not None:
        refreshed = _refresh_movie_records_from_nfo(movie, sidecar_sync.nfo_payload)
        return movie_service.get_movie_detail(refreshed.movie_number)

    if not MetadataSourceService.enabled_plugin_sources():
        if sidecar_sync.directory_scanned:
            return movie_service.get_movie_detail(movie.movie_number)
        raise ApiError(
            503,
            "metadata_source_unavailable",
            "未启用任何元数据插件",
            {"movie_number": movie.movie_number},
        )

    try:
        with MetadataSourceService.fetch(normalized_movie_number) as outcome:
            refreshed = _refresh_movie_records(movie, outcome.detail, outcome.source)
    except MetadataNotFoundError as exc:
        raise ApiError(
            404,
            "movie_metadata_not_found",
            "影片远端元数据不存在",
            {
                "movie_number": movie.movie_number,
                "normalized_movie_number": normalized_movie_number,
            },
        ) from exc
    except MetadataSourceError as exc:
        raise ApiError(
            502,
            "movie_metadata_refresh_failed",
            "影片元数据刷新失败",
            {
                "movie_number": movie.movie_number,
                "normalized_movie_number": normalized_movie_number,
                "source_errors": [item.as_dict() for item in exc.failures],
            },
        ) from exc
    except ApiError:
        raise
    except Exception as exc:
        if isinstance(exc, ImageDownloadError):
            logger.warning(
                "Movie metadata refresh image failed movie_number={} detail={}",
                normalized_movie_number,
                exc,
            )
        else:
            logger.exception(
                "Movie metadata refresh failed movie_number={} detail={}",
                normalized_movie_number,
                exc,
            )
        raise ApiError(
            502,
            "movie_metadata_refresh_failed",
            "影片元数据刷新失败",
            {
                "movie_number": movie.movie_number,
                "normalized_movie_number": normalized_movie_number,
                "detail": str(exc),
            },
        ) from exc

    return movie_service.get_movie_detail(refreshed.movie_number)


def _refresh_movie_records_from_nfo(
    movie: Movie,
    payload,
) -> Movie:
    """用外部扫描目录读取的 NFO 与本地图片刷新已存在影片（保护人工与插件字段主权）。"""
    parsed = payload.parsed
    movie_number = movie.movie_number
    allowed_owners = (None, NFO_FIELD_OWNER)
    owners = movie.field_owners or {}
    cover_managed = owners.get("cover_image") in allowed_owners
    plots_managed = owners.get("plot_images") in allowed_owners
    actors_managed = owners.get(MOVIE_ACTOR_LIST_FIELD) in allowed_owners

    with tempfile.TemporaryDirectory(prefix="sakura-nfo-refresh-") as tmp:
        tmp_dir = Path(tmp)

        def _stage_bytes(name: str, item: tuple[bytes, str] | None) -> str | None:
            if item is None:
                return None
            raw, ext = item
            target = tmp_dir / f"{name}{ext}"
            target.write_bytes(raw)
            return str(target)

        cover_path = _stage_bytes("cover", payload.cover_bytes) if cover_managed else None
        poster_path = (
            _stage_bytes("poster", payload.poster_bytes)
            if cover_managed and not payload.poster_matches_cover
            else None
        )
        plot_paths = (
            [
                staged
                for idx, item in enumerate(payload.plot_bytes_list)
                if (staged := _stage_bytes(f"plot_{idx}", item)) is not None
            ]
            if plots_managed
            else []
        )

        with MovieImageService() as image_service:
            actors = (
                resolve_nfo_actors(parsed.actors, lookup=ActorLookupIndex())
                if actors_managed and parsed.actors
                else []
            )
            with (
                image_service.prepare_metadata_images(
                    movie_number,
                    cover_path,
                    plot_paths,
                    thin_cover=poster_path,
                    generate_thin_cover=False,
                ) as (cover_task, plot_tasks, thin),
                get_database().atomic(),
            ):
                locked = Movie.select().where(Movie.id == movie.id).for_update().get()
                locked_owners = locked.field_owners or {}
                old_cover = locked.cover_image
                old_thin_cover = locked.thin_cover_image
                old_plot_links = list(
                    MoviePlotImage.select(MoviePlotImage, Image)
                    .join(Image)
                    .where(MoviePlotImage.movie == locked.id)
                    .order_by(MoviePlotImage.id)
                )
                obsolete_by_id: dict[int, Image] = {}
                old_plot_image_ids: list[int] = []
                updated_relation_owners: list[str] = []

                base_fields = [Movie.metadata_source]
                locked.metadata_source = {
                    "source": "nfo",
                    "library_id": str(payload.library_id),
                }
                if parsed.release_date is not None:
                    locked.release_date = parsed.release_date
                    base_fields.append(Movie.release_date)
                if parsed.duration_minutes > 0:
                    locked.duration_minutes = parsed.duration_minutes
                    base_fields.append(Movie.duration_minutes)
                if parsed.series_name:
                    locked.series = Movie.resolve_series(parsed.series_name)
                    base_fields.append(Movie.series)
                locked.save(only=base_fields)

                if actors and locked_owners.get(MOVIE_ACTOR_LIST_FIELD) in allowed_owners:
                    MovieActor.delete().where(MovieActor.movie == locked.id).execute()
                    link_movie_actors(locked, actors)
                    updated_relation_owners.append(MOVIE_ACTOR_LIST_FIELD)

                if parsed.tags:
                    MovieTag.delete().where(MovieTag.movie == locked.id).execute()
                    link_movie_tags(locked, parsed.tags)

                images_changed = False
                explicit_thin_updated = False
                cover_unlocked = locked_owners.get("cover_image") in allowed_owners
                if cover_task is not None and cover_unlocked:
                    new_cover = image_service.persist_prepared_image(cover_task)
                    if new_cover is not None:
                        locked.cover_image = new_cover
                        locked.cover_image_search_index_status = (
                            Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING
                        )
                        save_fields = [
                            Movie.cover_image,
                            Movie.cover_image_search_index_status,
                        ]
                        if payload.poster_matches_cover:
                            locked.thin_cover_image = new_cover
                            save_fields.append(Movie.thin_cover_image)
                            explicit_thin_updated = True
                            if old_thin_cover is not None and old_thin_cover.id != new_cover.id:
                                obsolete_by_id[old_thin_cover.id] = old_thin_cover
                        locked.save(only=save_fields)
                        images_changed = True
                        updated_relation_owners.append("cover_image")
                        if old_cover is not None and old_cover.id != new_cover.id:
                            obsolete_by_id[old_cover.id] = old_cover

                if thin.generated_task is not None and cover_unlocked:
                    new_thin = image_service.persist_prepared_image(thin.generated_task)
                    if new_thin is not None:
                        locked.thin_cover_image = new_thin
                        locked.save(only=[Movie.thin_cover_image])
                        images_changed = True
                        explicit_thin_updated = True
                        updated_relation_owners.append("cover_image")
                        if old_thin_cover is not None and old_thin_cover.id != new_thin.id:
                            obsolete_by_id[old_thin_cover.id] = old_thin_cover

                if plot_tasks and locked_owners.get("plot_images") in allowed_owners:
                    MoviePlotImage.delete().where(
                        MoviePlotImage.movie == locked.id
                    ).execute()
                    attach_movie_plot_images(locked, image_service, plot_tasks)
                    images_changed = True
                    updated_relation_owners.append("plot_images")
                    for link in old_plot_links:
                        obsolete_by_id[link.image.id] = link.image
                    old_plot_image_ids = [link.id for link in old_plot_links]

                protected_fields: dict[str, str] = {}
                if parsed.title.strip():
                    protected_fields["title"] = parsed.title
                if parsed.summary.strip():
                    protected_fields["summary"] = parsed.summary
                if parsed.maker_name:
                    protected_fields["maker_name"] = parsed.maker_name
                if parsed.director_name:
                    protected_fields["director_name"] = parsed.director_name
                apply_movie_nfo_updates(
                    locked,
                    protected_fields,
                    relation_fields=updated_relation_owners,
                    lock_owner=payload.lock_nfo_metadata,
                )
                movie_translation_service.sync_refreshed_movie_source_text(
                    locked,
                    raw_title=parsed.title,
                    raw_summary=parsed.summary,
                )
                movie_collection_rule_service.evaluate_and_apply_for_movie(locked)

                for media_id, nfo_fp in payload.media_nfo_fingerprints:
                    Media.update(
                        nfo_fingerprint=nfo_fp,
                        updated_at=utc_now_for_db(),
                    ).where(Media.id == media_id).execute()

                movie_id = locked.id

            if images_changed:
                finalize_movie_image_updates(
                    movie_id,
                    movie_number,
                    image_service,
                    obsolete_images=list(obsolete_by_id.values()),
                    old_plot_image_ids=old_plot_image_ids,
                    refresh_thin_cover=(not explicit_thin_updated) and cover_unlocked,
                )

    logger.info(
        "Movie metadata refresh from local NFO finished movie_id={} movie_number={} library_id={}",
        movie_id,
        movie_number,
        payload.library_id,
    )
    return Movie.get_by_id(movie_id)


def _refresh_movie_records(
    movie: Movie,
    detail: PluginMovieMetadata,
    source: dict[str, str | None],
) -> Movie:
    movie_number = movie.movie_number
    owners = movie.field_owners or {}
    cover_managed = owners.get("cover_image") is None
    plots_managed = owners.get("plot_images") is None
    actors_managed = owners.get(MOVIE_ACTOR_LIST_FIELD) is None

    cover_path = detail.cover_image_path if cover_managed else None
    plot_paths = (
        list(detail.plot_image_paths)
        if plots_managed and detail.plot_image_paths
        else []
    )

    with MovieImageService() as image_service:
        # 先解析演员（可能触发远端头像下载），缩短新封面/剧照在资产目录暴露的窗口。
        actors = (
            actor_resolution_service.resolve_movie_actors(
                detail.actors, image_service=image_service
            )
            if actors_managed and detail.actors
            else []
        )
        with image_service.prepare_metadata_images(
            movie_number,
            cover_path,
            plot_paths,
            generate_thin_cover=False,
        ) as (cover_task, plot_tasks, _thin), get_database().atomic():
            locked = Movie.select().where(Movie.id == movie.id).for_update().get()
            locked_owners = locked.field_owners or {}
            old_cover = locked.cover_image
            old_plot_links = list(
                MoviePlotImage.select(MoviePlotImage, Image)
                .join(Image)
                .where(MoviePlotImage.movie == locked.id)
                .order_by(MoviePlotImage.id)
            )
            obsolete_images: list[Image] = []
            old_plot_image_ids: list[int] = []

            locked.release_date = detail.release_date
            locked.duration_minutes = detail.duration_minutes
            locked.metadata_source = source
            if detail.series_name:
                locked.series = Movie.resolve_series(detail.series_name)
            locked.save(
                only=[
                    Movie.release_date,
                    Movie.duration_minutes,
                    Movie.metadata_source,
                    *([Movie.series] if detail.series_name else []),
                ]
            )

            protected_fields = {"title": detail.title}
            if detail.summary.strip():
                protected_fields["summary"] = detail.summary
            if detail.maker_name:
                protected_fields["maker_name"] = detail.maker_name
            if detail.director_name:
                protected_fields["director_name"] = detail.director_name
            update_movie_host_unowned(locked.id, protected_fields)
            movie_translation_service.sync_refreshed_movie_source_text(
                locked,
                raw_title=detail.title,
                raw_summary=detail.summary,
            )

            if actors and locked_owners.get(MOVIE_ACTOR_LIST_FIELD) is None:
                MovieActor.delete().where(MovieActor.movie == locked.id).execute()
                link_movie_actors(locked, actors)

            if detail.tags:
                MovieTag.delete().where(MovieTag.movie == locked.id).execute()
                link_movie_tags(locked, detail.tags)
            movie_collection_rule_service.evaluate_and_apply_for_movie(locked)

            images_changed = False
            if cover_task is not None and locked_owners.get("cover_image") is None:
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
                    if old_cover is not None:
                        obsolete_images.append(old_cover)

            if plot_tasks and locked_owners.get("plot_images") is None:
                MoviePlotImage.delete().where(
                    MoviePlotImage.movie == locked.id
                ).execute()
                attach_movie_plot_images(locked, image_service, plot_tasks)
                images_changed = True
                obsolete_images.extend(link.image for link in old_plot_links)
                old_plot_image_ids = [link.id for link in old_plot_links]

            movie_id = locked.id
            cover_unlocked = locked_owners.get("cover_image") is None

        finalize_movie_image_updates(
            movie_id,
            movie_number,
            image_service,
            obsolete_images=obsolete_images,
            old_plot_image_ids=old_plot_image_ids,
            refresh_thin_cover=images_changed and cover_unlocked,
        )
    logger.info(
        "Movie metadata refresh finished movie_id={} movie_number={} source={}",
        movie_id,
        movie_number,
        source.get("plugin_id"),
    )
    return Movie.get_by_id(movie_id)
