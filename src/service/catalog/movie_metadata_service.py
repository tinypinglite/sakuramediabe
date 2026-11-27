"""影片元数据导入（新片入库、SSE 检索导入）与存量影片刷新。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, nullcontext
from pathlib import Path
from uuid import uuid4

from loguru import logger
from peewee import IntegrityError

from src.common import normalize_movie_number
from src.common.errors import ApiError, ImageDownloadError
from src.common.media_paths import movie_asset_relative_dir, normalize_asset_dir_name
from src.common.runtime_time import utc_now_for_db
from src.metadata.errors import MetadataNotFoundError
from src.model import (
    Actor,
    Image,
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
from src.service.catalog.actor_resolution_service import (
    ActorLookupIndex,
    ActorResolutionService,
)
from src.service.catalog.image_cleanup_service import ImageCleanupService
from src.service.catalog.image_pack_service import MovieAssetPackService
from src.service.catalog.movie_image_service import (
    ImagePersistTask,
    MovieImageService,
    PreparedImageFile,
    ThinCoverResolution,
    apply_thin_cover_resolution,
    delete_plot_image_vectors,
    refresh_movie_thin_cover,
)
from src.service.catalog.movie_query_service import (
    MovieQueryService,
    attach_movie_list_media,
)
from src.service.catalog.ownership_gateway import (
    MANUAL_MOVIE_FIELD_OWNER,
    MovieOwnershipGateway,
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
    "MovieMetadataImportService",
    "MovieMetadataRefreshService",
    "PreparedImageFile",
    "ThinCoverResolution",
]


def _movie_asset_dir(movie_number: str):
    return movie_asset_relative_dir(normalize_asset_dir_name(movie_number))


def _link_movie_actors(movie: Movie, actors: Sequence[Actor]) -> None:
    for actor in actors:
        MovieActor.get_or_create(movie=movie, actor=actor)


def _link_movie_tags(movie: Movie, tag_names: Sequence[str]) -> None:
    for name in dict.fromkeys(tag.strip() for tag in tag_names if tag and tag.strip()):
        tag, _ = Tag.get_or_create(name=resolve_tag_name(name))
        MovieTag.get_or_create(movie=movie, tag=tag)


def _attach_plot_images(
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

        actors = ActorResolutionService.resolve_movie_actors(
            detail.actors,
            image_service=self.image_service,
            lookup=self.actor_lookup,
        )
        with self.image_service.prepare_metadata_images(
            detail.movie_number,
            detail.cover_image_path,
            detail.plot_image_paths,
        ) as (cover, plots, thin):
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
                    _link_movie_actors(movie, actors)
                    _link_movie_tags(movie, detail.tags)
                    by_index = _attach_plot_images(movie, self.image_service, plots)
                    apply_thin_cover_resolution(
                        self.image_service, movie, None, thin, by_index
                    )
            except IntegrityError:
                existing = find_movie_by_number(detail.movie_number)
                if existing is None:
                    raise
                return existing, False
        MovieAssetPackService.rebuild_movie_asset_pack(
            _movie_asset_dir(movie.movie_number)
        )
        logger.info(
            "Catalog import finished movie_id={} movie_number={} source={}",
            movie.id,
            movie.movie_number,
            source.get("plugin_id"),
        )
        return movie, True


class MovieMetadataImportService:
    """按番号搜索元数据插件并导入影片，使用 SSE 输出进度。"""

    @staticmethod
    def _build_catalog_import_service() -> CatalogImportService:
        return CatalogImportService()

    @classmethod
    def stream_search_and_upsert_movie(
        cls, movie_number: str
    ) -> Iterator[tuple[str, dict]]:
        normalized_movie_number = normalize_movie_number(movie_number)
        yield "search_started", {"movie_number": normalized_movie_number}

        if not normalized_movie_number:
            yield "completed", {
                "success": False,
                "reason": "movie_number_not_found",
                "movies": [],
            }
            return

        existing = find_movie_by_number(movie_number)
        if existing is not None:
            movie = (
                MovieQueryService.movie_list_query().where(Movie.id == existing.id).get()
            )
            attach_movie_list_media([movie])
            yield "completed", {
                "success": True,
                "movies": [
                    MovieListItemResource.from_attributes_model(movie).model_dump(
                        exclude={"can_play"}
                    )
                ],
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
                imported_movies: list[MovieListItemResource] = []
                service = cls._build_catalog_import_service()
                try:
                    movie, created = service.import_movie(detail, source)
                    movie_with_cover = (
                        MovieQueryService.movie_list_query()
                        .where(Movie.id == movie.id)
                        .get_or_none()
                        or movie
                    )
                    attach_movie_list_media([movie_with_cover])
                    imported_movies.append(
                        MovieListItemResource.from_attributes_model(movie_with_cover)
                    )
                    stats[
                        "created_count" if created else "already_exists_count"
                    ] += 1
                except ImageDownloadError as exc:
                    stats["failed_count"] += 1
                    failed_items.append(
                        {
                            "movie_number": normalized_movie_number,
                            "reason": "image_download_failed",
                            "detail": str(exc),
                        }
                    )
                except Exception as exc:
                    stats["failed_count"] += 1
                    logger.exception(
                        "Movie metadata import failed movie_number={} detail={}",
                        normalized_movie_number,
                        exc,
                    )
                    failed_items.append(
                        {
                            "movie_number": normalized_movie_number,
                            "reason": "upsert_failed",
                            "detail": str(exc),
                        }
                    )
                finally:
                    service.close()

                yield "upsert_finished", stats
                if imported_movies:
                    yield "completed", {
                        "success": True,
                        "movies": [
                            item.model_dump(exclude={"can_play"})
                            for item in imported_movies
                        ],
                        "failed_items": failed_items,
                        "source_errors": source_errors,
                        "stats": stats,
                    }
                    return
                yield "completed", {
                    "success": False,
                    "reason": "internal_error",
                    "movies": [],
                    "failed_items": failed_items,
                    "source_errors": source_errors,
                    "stats": stats,
                }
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


class MovieMetadataRefreshService:
    """按当前元数据源顺序刷新已存在影片；人工/插件接管的字段和图片槽位保持原值。"""

    @classmethod
    def refresh_movie_metadata(cls, movie_number: str):
        from src.service.catalog.movie_service import MovieService

        movie, normalized_movie_number = MovieService.require_movie_by_normalized_number(
            movie_number
        )
        if not MetadataSourceService.enabled_plugin_sources():
            raise ApiError(
                503,
                "metadata_source_unavailable",
                "未启用任何元数据插件",
                {"movie_number": movie.movie_number},
            )

        try:
            with MetadataSourceService.fetch(normalized_movie_number) as outcome:
                refreshed = cls._refresh_records(movie, outcome.detail, outcome.source)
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
        except ImageDownloadError as exc:
            logger.warning(
                "Movie metadata refresh image failed movie_number={} detail={}",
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
        except ApiError:
            raise
        except Exception as exc:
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

        return MovieService.get_movie_detail(refreshed.movie_number)

    @classmethod
    def _refresh_records(
        cls,
        movie: Movie,
        detail: PluginMovieMetadata,
        source: dict[str, str | None],
    ) -> Movie:
        movie_number = movie.movie_number
        owners = movie.field_owners or {}
        cover_managed = owners.get("cover_image") is None
        plots_managed = owners.get("plot_images") is None
        actors_managed = (
            owners.get(MOVIE_ACTOR_LIST_FIELD) != MANUAL_MOVIE_FIELD_OWNER
        )

        cover_path = detail.cover_image_path if cover_managed else None
        plot_paths = (
            list(detail.plot_image_paths)
            if plots_managed and detail.plot_image_paths
            else []
        )

        with MovieImageService() as image_service:
            with ExitStack() as stack:
                cover_task, plot_tasks, _thin = stack.enter_context(
                    image_service.prepare_metadata_images(
                        movie_number,
                        cover_path,
                        plot_paths,
                        generate_thin_cover=False,
                    )
                )
                actors = (
                    ActorResolutionService.resolve_movie_actors(
                        detail.actors, image_service=image_service
                    )
                    if actors_managed and detail.actors
                    else []
                )
                stack.enter_context(get_database().atomic())

                locked = Movie.select().where(Movie.id == movie.id).for_update().get()
                locked_owners = locked.field_owners or {}
                old_cover = locked.cover_image
                old_plot_links = list(
                    MoviePlotImage.select(MoviePlotImage, Image)
                    .join(Image)
                    .where(MoviePlotImage.movie == locked.id)
                    .order_by(MoviePlotImage.id)
                )
                obsolete_images = [link.image for link in old_plot_links]
                old_plot_image_ids = [link.id for link in old_plot_links]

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
                MovieOwnershipGateway.update_host_unowned(locked.id, protected_fields)

                if (
                    actors
                    and locked_owners.get(MOVIE_ACTOR_LIST_FIELD)
                    != MANUAL_MOVIE_FIELD_OWNER
                ):
                    MovieActor.delete().where(MovieActor.movie == locked.id).execute()
                    _link_movie_actors(locked, actors)

                if detail.tags:
                    MovieTag.delete().where(MovieTag.movie == locked.id).execute()
                    _link_movie_tags(locked, detail.tags)

                images_changed = False
                if cover_task is not None and locked_owners.get("cover_image") is None:
                    new_cover = image_service.persist_prepared_image(cover_task)
                    if new_cover is not None:
                        locked.cover_image = new_cover
                        locked.save(only=[Movie.cover_image])
                        images_changed = True
                        if old_cover is not None:
                            obsolete_images.append(old_cover)

                if plot_tasks and locked_owners.get("plot_images") is None:
                    MoviePlotImage.delete().where(
                        MoviePlotImage.movie == locked.id
                    ).execute()
                    _attach_plot_images(locked, image_service, plot_tasks)
                    images_changed = True
                else:
                    old_plot_image_ids = []

                movie_id = locked.id

            obsolete_paths: set[str] = set()
            for image in obsolete_images:
                obsolete_paths.update(
                    ImageCleanupService.delete_image_record_if_unused(image)
                )
            if images_changed:
                refresh_movie_thin_cover(
                    movie_id,
                    image_service,
                    token=uuid4().hex,
                    rebuild_asset_pack=False,
                )
            delete_plot_image_vectors(old_plot_image_ids)
            ImageCleanupService.delete_obsolete_image_files(obsolete_paths)
            MovieAssetPackService.rebuild_movie_asset_pack(_movie_asset_dir(movie_number))
        logger.info(
            "Movie metadata refresh finished movie_id={} movie_number={} source={}",
            movie_id,
            movie_number,
            source.get("plugin_id"),
        )
        return Movie.get_by_id(movie_id)
