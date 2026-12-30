"""Provider-neutral scan → stage → host write → finalize import pipeline."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from threading import RLock
from typing import Any
from uuid import uuid4

from loguru import logger
from pydantic import BaseModel

from src.common.errors import ApiError, ImageDownloadError
from src.common.media_formats import (
    is_supported_video_file_name,
    normalize_media_resolution,
)
from src.common.media_import_status import (
    FAILURE_REASON_ALREADY_INDEXED_PATH,
    FAILURE_REASON_FILE_TOO_SMALL,
    FAILURE_REASON_IMAGE_DOWNLOAD_FAILED,
    FAILURE_REASON_MEDIA_IMPORT_FAILED,
    FAILURE_REASON_METADATA_FETCH_FAILED,
    FAILURE_REASON_METADATA_UPSERT_FAILED,
    FAILURE_REASON_MOVIE_NUMBER_NOT_FOUND,
    FAILURE_REASON_TARGET_MOVIE_NUMBER_MISMATCH,
    FAILURE_REASON_UNSUPPORTED_FORMAT,
    make_failure_item,
)
from src.common.movie_numbers import (
    parse_movie_number_from_text,
    subtitle_matches_movie_number,
    text_matches_movie_number,
)
from src.common.utils import is_safe_file_name
from src.metadata.errors import MetadataProviderError
from src.model import (
    DownloadSubmissionRecord,
    DownloadTask,
    Media,
    MediaLibrary,
    Movie,
    Subtitle,
    VideoCollection,
    VideoItem,
    get_database,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ImportFile,
    ImportFileContent,
    ImportPlacement,
    ProviderOperationError,
    ProviderUnavailableError,
    StagedMedia,
    supports_import_source_validation,
)
from src.schema.catalog.subtitles import SubtitleImportStatus
from src.schema.transfers.media_import import ImportResult
from src.service.catalog import movie_subtitle_service
from src.service.catalog.movie_metadata_service import CatalogImportService
from src.service.helpers import emit_progress
from src.service.playback import media_tag_service, media_thumbnail_storage
from src.service.playback.media_tag_service import MediaTagRule
from src.service.playback.provider_helpers import (
    library_handle_for,
    media_handle_for,
    normalize_content_hashes,
    provider_error,
    storage_provider,
)
from src.service.videos import video_item_service

ImportProgressCallback = Callable[[dict[str, object]], None]


@dataclass(frozen=True, slots=True)
class MediaSourceSnapshot:
    release_title: str | None = None
    description: str | None = None
    indexer_name: str | None = None
    info_hash: str | None = None


@dataclass(frozen=True, slots=True)
class _ImportFailureContext:
    library_id: int
    media_kind: str
    source_disposition: str
    download_task_id: int | None = None

    def make_item(
        self, source: ImportFile, *, reason: str, detail: str = ""
    ) -> dict[str, Any]:
        item = make_failure_item(source.relative_path, reason, detail)
        item.update(
            {
                "id": uuid4().hex,
                "name": source.name,
                "relative_path": source.relative_path,
                "size_bytes": source.size_bytes,
                "is_video": source.is_video,
                "source_ref": dict(source.source_ref),
                "library_id": self.library_id,
                "media_kind": self.media_kind,
                "source_disposition": self.source_disposition,
                "download_task_id": self.download_task_id,
                "state": "pending",
                "retry_task_run_id": None,
                "resolved_movie_id": None,
                "resolved_media_id": None,
                "last_retry_error": None,
            }
        )
        return item


@dataclass(slots=True)
class _ImportRunContext:
    storage: Any
    library: MediaLibrary
    failure_ctx: _ImportFailureContext
    source_snapshot: MediaSourceSnapshot | None
    collection_id: int | None
    tag_rules: Sequence[MediaTagRule]
    metadata_futures: dict[str, Any]
    import_source_identities: dict[str, str]
    subtitle_sources: tuple[ImportFile, ...]
    failure_items: list[dict[str, Any]]
    imported_subtitle_paths: set[str] = field(default_factory=set)
    created_video_ids: list[int] = field(default_factory=list)
    new_playable_movies: list[dict[str, object]] = field(default_factory=list)


class MetadataImportResult(BaseModel):
    movie_number: str
    movie_id: int | None = None
    failure_reason: str | None = None
    failure_detail: str | None = None


def _failure_reason_and_detail(
    exc: Exception,
    *,
    override_reason: str | None = None,
    override_detail: str = "",
) -> tuple[str, str]:
    if isinstance(exc, ProviderOperationError):
        return override_reason or exc.code, override_detail or exc.safe_message
    return (
        override_reason or FAILURE_REASON_MEDIA_IMPORT_FAILED,
        override_detail or str(exc),
    )


def _validate_storage_source(
    storage: Any,
    *,
    source_ref: dict[str, Any],
    source_disposition: str,
) -> None:
    if not supports_import_source_validation(storage):
        return
    try:
        storage.validate_import_source(
            source_ref=source_ref,
            source_disposition=source_disposition,
        )
    except ProviderOperationError as exc:
        raise provider_error(exc) from exc
    except ApiError:
        raise
    except Exception as exc:
        logger.exception("Provider import source validation failed")
        raise ApiError(
            502, "provider_validation_failed", "媒体提供方校验导入源失败"
        ) from exc


def validate_import_source(
    library: MediaLibrary,
    *,
    source_ref: dict[str, Any],
    source_disposition: str,
) -> None:
    try:
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
    except ProviderUnavailableError:
        # 插件未安装：保持原有“入队后异步失败”的行为。
        logger.warning(
            "Import source validation skipped provider_key={} reason=provider_not_installed",
            library.provider_key,
        )
        return
    except ProviderOperationError as exc:
        raise provider_error(exc) from exc
    except Exception as exc:
        logger.exception("Build storage for import source validation failed")
        raise ApiError(
            502, "provider_validation_failed", "媒体提供方校验导入源失败"
        ) from exc
    _validate_storage_source(
        storage,
        source_ref=source_ref,
        source_disposition=source_disposition,
    )


def _validate_import_file(source: object) -> None:
    if not isinstance(source, ImportFile):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效文件")
    # 文件名会拼进 ImportPlacement，防路径穿越。
    if not is_safe_file_name(source.name):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了不安全文件名")
    if (
        isinstance(source.size_bytes, bool)
        or not isinstance(source.size_bytes, int)
        or source.size_bytes < 0
        or not isinstance(source.is_video, bool)
    ):
        raise ApiError(
            502, "provider_invalid_response", "媒体提供方返回了无效文件信息"
        )


def _abort_staged(storage, staged: object) -> None:
    if not isinstance(staged, StagedMedia):
        return
    try:
        storage.abort_import(receipt=staged.receipt)
    except Exception:
        logger.exception("Provider import abort failed")


def _subscribe_imported_movie(movie: Movie) -> None:
    """Finalize 成功后订阅；订阅失败不能回滚已成功的媒体导入。"""
    try:
        from src.service.catalog import movie_subscription_service

        movie_subscription_service.set_subscription(movie.movie_number, True)
    except Exception as exc:
        logger.warning(
            "Import subscription failed movie_number={} detail={}",
            movie.movie_number,
            exc,
        )


def _load_source_snapshot(
    download_task_id: int | None,
) -> MediaSourceSnapshot | None:
    if download_task_id is None:
        return None
    record = (
        DownloadSubmissionRecord.select()
        .where(
            DownloadSubmissionRecord.task_id == download_task_id,
            DownloadSubmissionRecord.state == "submitted",
        )
        .order_by(DownloadSubmissionRecord.id.desc())
        .first()
    )
    if record is None:
        return None
    description = (record.description or "").strip()
    return MediaSourceSnapshot(
        release_title=(record.release_title or "").strip() or None,
        description=description[:8000] or None,
        indexer_name=(record.indexer_name or "").strip() or None,
        info_hash=(record.info_hash or "").strip() or None,
    )


def _read_source_identity(
    storage: Any,
    source: ImportFile,
    *,
    library_id: int,
) -> str | None:
    get_identity = getattr(storage, "get_import_source_identity", None)
    if not callable(get_identity):
        return None
    try:
        identity = get_identity(source=source)
    except ProviderOperationError as exc:
        logger.warning(
            "Provider import source identity unavailable library_id={} source={} code={}",
            library_id,
            source.name,
            exc.code,
        )
        return None
    except Exception:
        logger.warning(
            "Provider import source identity failed library_id={} source={}",
            library_id,
            source.name,
            exc_info=True,
        )
        return None
    if identity is None:
        return None
    if not isinstance(identity, str) or not identity:
        logger.warning(
            "Provider returned invalid import source identity library_id={} source={}",
            library_id,
            source.name,
        )
        return None
    return identity


def _filter_target_movie_sources(
    scanned_files: tuple[ImportFile, ...],
    *,
    target_movie_number: str,
    minimum_video_file_size: int,
    failure_ctx: _ImportFailureContext,
    failure_items: list[dict[str, Any]],
) -> tuple[tuple[ImportFile, ...], int]:
    # 下载任务导入只认准目标番号：资源包里解析出的其它番号（合集/捆绑）一律忽略，
    # 避免把用户没有订阅的影片建库并强制订阅；解析不出番号的文件按目标番号导入。
    kept_sources: list[ImportFile] = []
    skipped_count = 0
    for source in scanned_files:
        parsed = parse_movie_number_from_text(f"{source.name} {source.relative_path}")
        if parsed and not text_matches_movie_number(
            parsed, target_movie_number, allow_unparsed=False
        ):
            logger.info(
                "Import source ignored; movie number differs from target "
                "library_id={} source={} parsed={} target={}",
                failure_ctx.library_id,
                source.name,
                parsed,
                target_movie_number,
            )
            if (
                is_supported_video_file_name(source.name)
                and source.size_bytes >= minimum_video_file_size
            ):
                skipped_count += 1
                failure_items.append(
                    failure_ctx.make_item(
                        source,
                        reason=FAILURE_REASON_TARGET_MOVIE_NUMBER_MISMATCH,
                        detail=f"文件名解析为 {parsed}，与目标 {target_movie_number} 不一致",
                    )
                )
            continue
        kept_sources.append(source)
    return tuple(kept_sources), skipped_count


def _dedup_source_identities(
    storage: Any,
    library: MediaLibrary,
    scanned_files: tuple[ImportFile, ...],
    *,
    minimum_video_file_size: int,
    failure_ctx: _ImportFailureContext,
    failure_items: list[dict[str, Any]],
) -> tuple[tuple[ImportFile, ...], dict[str, str], int]:
    if failure_ctx.source_disposition not in {"keep", "in_place"} or not callable(
        getattr(storage, "get_import_source_identity", None)
    ):
        return scanned_files, {}, 0
    identities: dict[str, str] = {}
    for source in scanned_files:
        if not is_supported_video_file_name(source.name):
            continue
        if failure_ctx.media_kind == "jav" and source.size_bytes < minimum_video_file_size:
            continue
        identity = _read_source_identity(storage, source, library_id=library.id)
        if identity is not None:
            identities[source.relative_path] = identity
    if not identities:
        return scanned_files, {}, 0
    existing_identities = {
        identity
        for (identity,) in (
            Media.select(Media.import_source_identity)
            .where(
                (Media.library == library)
                & Media.import_source_identity.in_(list(identities.values()))
            )
            .tuples()
        )
    }
    duplicate_paths = {
        relative_path
        for relative_path, identity in identities.items()
        if identity in existing_identities
    }
    for source in scanned_files:
        if source.relative_path in duplicate_paths:
            failure_items.append(
                failure_ctx.make_item(source, reason=FAILURE_REASON_ALREADY_INDEXED_PATH)
            )
    kept = tuple(
        source for source in scanned_files if source.relative_path not in duplicate_paths
    )
    return kept, identities, len(duplicate_paths)


def _create_media(
    *,
    storage,
    movie,
    video_item,
    library,
    source: ImportFile,
    staged: StagedMedia,
    source_snapshot: MediaSourceSnapshot | None = None,
    download_task_id: int | None = None,
    tag_rules: Sequence[MediaTagRule] = (),
) -> Media:
    content_hashes = normalize_content_hashes(staged)
    ignored_hash_attrs = [
        attr
        for attr in ("content_md5", "content_sha1", "content_gcid")
        if getattr(staged, attr, None) is not None and attr not in content_hashes
    ]
    if ignored_hash_attrs:
        logger.warning(
            "Ignored invalid staged content hashes library_id={} file={} fields={}",
            library.id,
            source.name,
            ignored_hash_attrs,
        )
    with get_database().atomic():
        media = Media.create(
            movie=movie,
            video_item=video_item,
            library=library,
            storage_ref=staged.storage_ref,
            file_name=source.name,
            file_size_bytes=staged.size_bytes,
            duration_seconds=max(0, staged.duration_seconds or 0),
            video_info=staged.video_info,
            resolution=normalize_media_resolution(staged.resolution),
            **content_hashes,
            valid=True,
            release_title=(
                source_snapshot.release_title if source_snapshot is not None else None
            ),
            release_description=(
                source_snapshot.description if source_snapshot is not None else None
            ),
            source_indexer=(
                source_snapshot.indexer_name if source_snapshot is not None else None
            ),
            info_hash=(
                source_snapshot.info_hash if source_snapshot is not None else None
            ),
            download_task_id=download_task_id,
        )
        file_hash = storage.compute_file_hash(media=media_handle_for(media))
        if not isinstance(file_hash, str) or not file_hash:
            raise ValueError("provider returned an invalid media file hash")
        media.file_hash = file_hash
        media.save(only=[Media.file_hash])
        if movie is not None:
            media_tag_service.attach_matching_tags(
                media,
                tag_rules,
                release_title=media.release_title,
                release_description=media.release_description,
            )
    try:
        # 同文件已在别处导入过时直接收养既有缩略图，省一次远端抽帧。
        # 收养只是优化：失败不能把已完成的媒体创建一起回滚。
        media_thumbnail_storage.adopt_for_media(media)
    except Exception:
        logger.exception(
            "Adopt imported media thumbnails failed media_id={}", media.id
        )
    return media


def _generate_video_cover(*, storage: Any, video: VideoItem, media: Media) -> None:
    open_cover_source = getattr(storage, "open_cover_source", None)
    if not callable(open_cover_source):
        logger.warning(
            "Video cover skipped because provider does not support cover source video_id={}",
            video.id,
        )
        return
    try:
        with open_cover_source(media=media_handle_for(media)) as source:
            video_item_service.generate_cover(video, source)
    except Exception as exc:
        logger.warning("Video cover skipped video_id={} detail={}", video.id, exc)


def _sync_download_task_movie_number(
    download_task_id: int | None,
    movie_number: str,
) -> None:
    """下载任务导入拿到规范番号后回写任务及提交历史，避免 FC2-* / FC2-PPV-* 长期漂移。"""
    if download_task_id is None or not movie_number:
        return
    try:
        with get_database().atomic():
            DownloadTask.update(movie=movie_number).where(
                DownloadTask.id == download_task_id,
                (DownloadTask.movie.is_null(True)) | (DownloadTask.movie != movie_number),
            ).execute()
            DownloadSubmissionRecord.update(movie_number=movie_number).where(
                DownloadSubmissionRecord.task_id == download_task_id,
                DownloadSubmissionRecord.movie_number != movie_number,
            ).execute()
    except Exception as exc:
        logger.warning(
            "Download task movie_number back-sync failed task_id={} movie_number={} detail={}",
            download_task_id,
            movie_number,
            exc,
        )


def _import_sidecar_subtitles(
    ctx: _ImportRunContext,
    *,
    video_source: ImportFile,
    movie_number: str,
) -> int:
    video_parent = PurePosixPath(video_source.relative_path).parent
    failed_count = 0
    for subtitle_source in ctx.subtitle_sources:
        if subtitle_source.relative_path in ctx.imported_subtitle_paths:
            continue
        if PurePosixPath(subtitle_source.relative_path).parent != video_parent:
            continue
        if not subtitle_matches_movie_number(subtitle_source.name, movie_number):
            continue
        ctx.imported_subtitle_paths.add(subtitle_source.relative_path)
        try:
            imported_file = ctx.storage.read_import_file(source=subtitle_source)
            if (
                not isinstance(imported_file, ImportFileContent)
                or not isinstance(imported_file.content, bytes)
                or not imported_file.deletion_receipt
            ):
                raise ValueError("provider returned invalid subtitle content")
            result = movie_subtitle_service.import_subtitle_content(
                movie_number,
                imported_file.content,
                subtitle_source.name,
                source_kind=Subtitle.SOURCE_KIND_IMPORT,
            )
            if result.status not in {
                SubtitleImportStatus.IMPORTED,
                SubtitleImportStatus.DUPLICATE,
            }:
                raise ValueError(f"subtitle import rejected: {result.status}")
            if ctx.failure_ctx.source_disposition == "delete_after_commit":
                ctx.storage.delete_import_file(receipt=imported_file.deletion_receipt)
        except Exception as exc:
            reason, detail = _failure_reason_and_detail(exc)
            logger.warning(
                "Import sidecar subtitle failed movie_number={} source={} detail={}",
                movie_number,
                subtitle_source.name,
                detail,
            )
            ctx.failure_items.append(
                ctx.failure_ctx.make_item(
                    subtitle_source, reason=reason, detail=detail
                )
            )
            failed_count += 1
    return failed_count


def _stage_and_create_jav_media(
    *,
    storage: Any,
    library: MediaLibrary,
    source: ImportFile,
    movie_number: str,
    source_disposition: str,
    operation_key: str,
    resolve_movie: Callable[[], Movie],
    source_snapshot: MediaSourceSnapshot | None,
    download_task_id: int | None,
    tag_rules: Sequence[MediaTagRule],
) -> tuple[StagedMedia, Movie, Media]:
    """公共两阶段 JAV 导入核心（暂存 → 解析影片 → 建媒体；任一步失败均回滚暂存）。"""
    staged: StagedMedia | None = None
    try:
        raw_staged = storage.stage_import_file(
            source=source,
            placement=ImportPlacement(relative_path=f"jav/{movie_number}/{source.name}"),
            source_disposition=source_disposition,
            operation_key=operation_key,
        )
        if not isinstance(raw_staged, StagedMedia):
            raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效暂存结果")
        staged = raw_staged
        movie = resolve_movie()
        media = _create_media(
            storage=storage,
            movie=movie,
            video_item=None,
            library=library,
            source=source,
            staged=staged,
            source_snapshot=source_snapshot,
            download_task_id=download_task_id,
            tag_rules=tag_rules,
        )
    except Exception:
        _abort_staged(storage, staged)
        raise
    return staged, movie, media


class MediaImportService:
    """Import opaque provider refs without reading provider paths in the host."""

    def __init__(
        self,
        provider: Any | None = None,
        image_downloader: Callable[[str, Any], None] | None = None,
        catalog_import_service: CatalogImportService | None = None,
    ):
        self._provider_override = provider
        self.image_downloader = image_downloader
        self._catalog_persist_lock = RLock()
        self._owns_catalog_import_service = catalog_import_service is None
        self.catalog_import_service = catalog_import_service or CatalogImportService(
            image_downloader=image_downloader,
            persist_lock=self._catalog_persist_lock,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_catalog_import_service:
            self.catalog_import_service.close()

    def _storage(self, library: MediaLibrary):
        if self._provider_override is not None:
            return self._provider_override
        return storage_provider(library)

    def _supports_in_place_import(self, library: MediaLibrary, storage: Any) -> bool:
        if self._provider_override is not None:
            return bool(getattr(storage, "supports_in_place_import", False))
        return MEDIA_PROVIDER_REGISTRY.supports_in_place_import(library.provider_key)

    def _metadata_max_workers(self, total_movies: int) -> int:
        from src.config.config import settings

        return min(max(1, settings.metadata.import_metadata_max_workers), total_movies)

    def _import_movie_metadata(self, movie_number: str) -> MetadataImportResult:
        database = get_database()
        if database.is_closed():
            database.connect()
        try:
            from src.service.catalog.plugin_sources import (
                MetadataSourceError,
                MetadataSourceService,
            )

            movie, _created = MetadataSourceService.import_by_number(
                movie_number, self.catalog_import_service
            )
        except (MetadataProviderError, MetadataSourceError) as exc:
            logger.warning(
                "Import metadata fetch failed movie_number={} detail={}",
                movie_number,
                exc,
            )
            return MetadataImportResult(
                movie_number=movie_number,
                failure_reason=FAILURE_REASON_METADATA_FETCH_FAILED,
                failure_detail=str(exc),
            )
        except ImageDownloadError as exc:
            return MetadataImportResult(
                movie_number=movie_number,
                failure_reason=FAILURE_REASON_IMAGE_DOWNLOAD_FAILED,
                failure_detail=str(exc),
            )
        except Exception as exc:
            logger.exception("Import metadata upsert failed movie_number={}", movie_number)
            return MetadataImportResult(
                movie_number=movie_number,
                failure_reason=FAILURE_REASON_METADATA_UPSERT_FAILED,
                failure_detail=str(exc),
            )
        return MetadataImportResult(movie_number=movie_number, movie_id=movie.id)

    @contextmanager
    def metadata_import_batch(
        self,
        movie_numbers: Sequence[str],
        *,
        thread_name_prefix: str = "import-metadata",
    ):
        if not movie_numbers:
            yield {}
            return
        reset_actor_lookup = getattr(
            self.catalog_import_service, "reset_actor_lookup", None
        )
        if callable(reset_actor_lookup):
            reset_actor_lookup()
        with ThreadPoolExecutor(
            max_workers=self._metadata_max_workers(len(movie_numbers)),
            thread_name_prefix=thread_name_prefix,
        ) as executor:
            yield {
                number: executor.submit(
                    copy_context().run, self._import_movie_metadata, number
                )
                for number in movie_numbers
            }

    def _resolve_library_and_storage(
        self,
        library_id: int,
        *,
        source_ref: dict[str, Any],
        source_disposition: str,
    ) -> tuple[MediaLibrary, Any]:
        library = MediaLibrary.get_or_none(MediaLibrary.id == library_id)
        if library is None:
            raise ApiError(404, "media_library_not_found", "媒体库不存在")
        storage = self._storage(library)
        if source_disposition == "in_place" and not self._supports_in_place_import(
            library, storage
        ):
            raise ApiError(422, "in_place_import_unsupported", "该媒体库不支持原地导入")
        _validate_storage_source(
            storage,
            source_ref=source_ref,
            source_disposition=source_disposition,
        )
        return library, storage

    def _scan_import_source(
        self,
        storage: Any,
        library_id: int,
        source_ref: dict[str, Any],
        progress_callback: ImportProgressCallback | None,
    ) -> tuple[ImportFile, ...]:
        try:
            kwargs = (
                {"progress_callback": progress_callback}
                if progress_callback is not None
                else {}
            )
            scanned_files = tuple(
                storage.scan_import_source(source_ref=source_ref, **kwargs)
            )
        except ProviderOperationError as exc:
            raise provider_error(exc) from exc
        except Exception as exc:
            logger.exception("Provider import scan failed library_id={}", library_id)
            raise ApiError(502, "provider_scan_failed", "媒体提供方扫描失败") from exc
        for source in scanned_files:
            _validate_import_file(source)
        return scanned_files

    def _import_single_video(
        self,
        ctx: _ImportRunContext,
        *,
        source: ImportFile,
        movie_number: str | None,
        operation_key: str,
    ) -> tuple[int, int, Exception | None]:
        """导入单个视频文件（暂存 → 建库 → finalize → 后置联动），返回 (imported_delta, failed_delta, finalize_error)。"""
        staged: StagedMedia | None = None
        video: VideoItem | None = None
        media: Media | None = None
        movie: Movie | None = None
        failure_reason: str | None = None
        failure_detail = ""
        try:
            if ctx.failure_ctx.media_kind == "jav":
                def _resolve_batch_movie() -> Movie:
                    nonlocal failure_reason, failure_detail
                    metadata = ctx.metadata_futures[movie_number].result()
                    if metadata.movie_id is None:
                        failure_reason = (
                            metadata.failure_reason or FAILURE_REASON_METADATA_UPSERT_FAILED
                        )
                        failure_detail = (
                            metadata.failure_detail
                            or metadata.failure_reason
                            or "metadata import failed"
                        )
                        raise RuntimeError(failure_detail)
                    return Movie.get_by_id(metadata.movie_id)

                staged, movie, media = _stage_and_create_jav_media(
                    storage=ctx.storage,
                    library=ctx.library,
                    source=source,
                    movie_number=movie_number,
                    source_disposition=ctx.failure_ctx.source_disposition,
                    operation_key=operation_key,
                    resolve_movie=_resolve_batch_movie,
                    source_snapshot=ctx.source_snapshot,
                    download_task_id=ctx.failure_ctx.download_task_id,
                    tag_rules=ctx.tag_rules,
                )
                ctx.new_playable_movies.append(
                    {"id": movie.id, "movie_number": movie.movie_number, "title": movie.title}
                )
            else:
                raw_staged = ctx.storage.stage_import_file(
                    source=source,
                    placement=ImportPlacement(relative_path=f"videos/{source.name}"),
                    source_disposition=ctx.failure_ctx.source_disposition,
                    operation_key=operation_key,
                )
                if not isinstance(raw_staged, StagedMedia):
                    raise ApiError(
                        502, "provider_invalid_response", "媒体提供方返回了无效暂存结果"
                    )
                staged = raw_staged
                with get_database().atomic():
                    title = (
                        source.name.rsplit(".", 1)[0]
                        if "." in source.name
                        else source.name
                    )
                    video = VideoItem.create(title=title)
                    media = _create_media(
                        storage=ctx.storage,
                        movie=None,
                        video_item=video,
                        library=ctx.library,
                        source=source,
                        staged=staged,
                        source_snapshot=ctx.source_snapshot,
                        download_task_id=ctx.failure_ctx.download_task_id,
                        tag_rules=ctx.tag_rules,
                    )
                    if ctx.collection_id is not None:
                        from src.service.videos import video_collection_service

                        video_collection_service.add_video(ctx.collection_id, video.id)
                ctx.created_video_ids.append(video.id)
        except Exception as exc:
            reason, detail = _failure_reason_and_detail(
                exc, override_reason=failure_reason, override_detail=failure_detail
            )
            ctx.failure_items.append(
                ctx.failure_ctx.make_item(source, reason=reason, detail=detail)
            )
            if ctx.failure_ctx.media_kind != "jav":
                _abort_staged(ctx.storage, staged)
            return 0, 1, None

        try:
            ctx.storage.finalize_import(receipt=staged.receipt)
        except Exception as exc:
            reason, detail = _failure_reason_and_detail(exc)
            ctx.failure_items.append(
                ctx.failure_ctx.make_item(source, reason=reason, detail=detail)
            )
            logger.exception(
                "Provider import finalize failed library_id={} source={}",
                ctx.library.id,
                source.name,
            )
            return 0, 1, exc

        identity = ctx.import_source_identities.get(source.relative_path)
        if identity is not None:
            media.import_source_identity = identity
            media.save(only=[Media.import_source_identity])

        failed_delta = 0
        if movie is not None:
            _sync_download_task_movie_number(
                ctx.failure_ctx.download_task_id, movie.movie_number
            )
            _subscribe_imported_movie(movie)
            failed_delta = _import_sidecar_subtitles(
                ctx,
                video_source=source,
                movie_number=movie.movie_number,
            )
        if video is not None:
            _generate_video_cover(storage=ctx.storage, video=video, media=media)
        return 1, failed_delta, None

    def import_from_source(
        self,
        source_ref: dict[str, Any],
        library_id: int,
        *,
        media_kind: str = "jav",
        source_disposition: str = "keep",
        collection_id: int | None = None,
        progress_callback: ImportProgressCallback | None = None,
        operation_namespace: str | None = None,
        target_movie_number: str | None = None,
        download_task_id: int | None = None,
    ) -> ImportResult:
        with self:
            library, storage = self._resolve_library_and_storage(
                library_id,
                source_ref=source_ref,
                source_disposition=source_disposition,
            )
            source_snapshot = _load_source_snapshot(download_task_id)
            if collection_id is not None and VideoCollection.get_or_none(
                VideoCollection.id == collection_id
            ) is None:
                # 合集可能在入队后、执行前被删除；忽略归集继续导入，避免整包视频回滚失败。
                logger.warning(
                    "Import collection missing; skip collection assignment library_id={} collection_id={}",
                    library_id,
                    collection_id,
                )
                collection_id = None

            scanned_files = self._scan_import_source(
                storage, library_id, source_ref, progress_callback
            )
            from src.config.config import settings

            minimum_video_file_size = settings.media.allowed_min_video_file_size
            failure_ctx = _ImportFailureContext(
                library_id=library_id,
                media_kind=media_kind,
                source_disposition=source_disposition,
                download_task_id=download_task_id,
            )
            failure_items: list[dict[str, Any]] = []
            imported_count = skipped_count = failed_count = 0
            if target_movie_number:
                scanned_files, target_skipped = _filter_target_movie_sources(
                    scanned_files,
                    target_movie_number=target_movie_number,
                    minimum_video_file_size=minimum_video_file_size,
                    failure_ctx=failure_ctx,
                    failure_items=failure_items,
                )
                skipped_count += target_skipped

            scanned_files, import_source_identities, dup_skipped = _dedup_source_identities(
                storage,
                library,
                scanned_files,
                minimum_video_file_size=minimum_video_file_size,
                failure_ctx=failure_ctx,
                failure_items=failure_items,
            )
            skipped_count += dup_skipped

            subtitle_sources = tuple(
                source for source in scanned_files if source.name.lower().endswith(".srt")
            )
            operation_namespace = operation_namespace or f"import:{uuid4().hex}"
            total = len(scanned_files)
            logger.info(
                "Media import scan finished library_id={} media_kind={} scanned_files={} skipped={}",
                library_id,
                media_kind,
                total,
                skipped_count,
            )
            step = max(total // 20, 1)
            emit_progress(
                progress_callback,
                event="scan_complete",
                current=0,
                total=total,
                text_key="tasks.library_import.progress.scan_completed",
                summary_patch={
                    "imported_count": 0,
                    "skipped_count": skipped_count,
                    "failed_count": 0,
                },
                force=True,
            )

            finalize_error: Exception | None = None
            processed_index = 0
            emitted_failed_files = False
            metadata_numbers = {
                number
                for item in scanned_files
                if media_kind == "jav"
                and is_supported_video_file_name(item.name)
                and item.size_bytes >= minimum_video_file_size
                and (
                    number := target_movie_number
                    or parse_movie_number_from_text(
                        f"{item.name} {item.relative_path}"
                    )
                )
            }
            try:
                with self.metadata_import_batch(sorted(metadata_numbers)) as metadata_futures:
                    tag_rules: tuple[MediaTagRule, ...] = (
                        media_tag_service.load_active_rules()
                        if media_kind == "jav" and scanned_files
                        else ()
                    )
                    ctx = _ImportRunContext(
                        storage=storage,
                        library=library,
                        failure_ctx=failure_ctx,
                        source_snapshot=source_snapshot,
                        collection_id=collection_id,
                        tag_rules=tag_rules,
                        metadata_futures=metadata_futures,
                        import_source_identities=import_source_identities,
                        subtitle_sources=subtitle_sources,
                        failure_items=failure_items,
                    )
                    for index, source in enumerate(scanned_files, start=1):
                        processed_index = index
                        if index == 1 or index % step == 0:
                            logger.info(
                                "Media import progress processed={}/{} imported={} skipped={} failed={}",
                                index,
                                total,
                                imported_count,
                                skipped_count,
                                failed_count,
                            )
                        if not is_supported_video_file_name(source.name):
                            if not source.name.lower().endswith(".srt"):
                                skipped_count += 1
                                failure_items.append(
                                    failure_ctx.make_item(
                                        source, reason=FAILURE_REASON_UNSUPPORTED_FORMAT
                                    )
                                )
                            continue
                        if media_kind == "jav" and source.size_bytes < minimum_video_file_size:
                            skipped_count += 1
                            failure_items.append(
                                failure_ctx.make_item(
                                    source, reason=FAILURE_REASON_FILE_TOO_SMALL
                                )
                            )
                            continue

                        movie_number: str | None = None
                        if media_kind == "jav":
                            movie_number = (
                                # 经 _filter_target_movie_sources 校验后，目标番号即权威身份，
                                # 直接沿用避免 300MIUM 等数字前缀被启发式解析剥离。
                                target_movie_number
                                or parse_movie_number_from_text(
                                    f"{source.name} {source.relative_path}"
                                )
                            )
                        if media_kind == "jav" and not movie_number:
                            failed_count += 1
                            failure_items.append(
                                failure_ctx.make_item(
                                    source,
                                    reason=FAILURE_REASON_MOVIE_NUMBER_NOT_FOUND,
                                    detail="无法从文件名识别番号",
                                )
                            )
                        else:
                            imported_delta, failed_delta, item_finalize_error = self._import_single_video(
                                ctx,
                                source=source,
                                movie_number=movie_number,
                                operation_key=f"{operation_namespace}:{index}",
                            )
                            imported_count += imported_delta
                            failed_count += failed_delta
                            if item_finalize_error is not None:
                                finalize_error = item_finalize_error

                        emit_progress(
                            progress_callback,
                            event="file_finished",
                            current=index,
                            total=total,
                            text_key="tasks.library_import.progress.file_processed",
                            text_params={"index": index, "total": total},
                            summary_patch={
                                "imported_count": imported_count,
                                "skipped_count": skipped_count,
                                "failed_count": failed_count,
                            },
                        )
                skipped_count += sum(
                    source.relative_path not in ctx.imported_subtitle_paths
                    for source in subtitle_sources
                )
                if finalize_error is not None:
                    emit_progress(
                        progress_callback,
                        event="import_failed",
                        current=total,
                        total=total,
                        summary_patch={
                            "imported_count": imported_count,
                            "skipped_count": skipped_count,
                            "failed_count": failed_count,
                            "failed_files": list(failure_items),
                        },
                        force=True,
                    )
                    emitted_failed_files = True
                    raise finalize_error
            except Exception:
                if not emitted_failed_files and failure_items:
                    emit_progress(
                        progress_callback,
                        event="import_failed",
                        current=processed_index,
                        total=total,
                        summary_patch={
                            "imported_count": imported_count,
                            "skipped_count": skipped_count,
                            "failed_count": failed_count,
                            "failed_files": list(failure_items),
                        },
                        force=True,
                    )
                raise
            return ImportResult(
                imported_count=imported_count,
                skipped_count=skipped_count,
                failed_count=failed_count,
                new_playable_movies=ctx.new_playable_movies,
                created_video_ids=ctx.created_video_ids,
                failed_files=failure_items,
            )

    def retry_failed_file(
        self,
        failure_item: dict[str, Any],
        candidate_id: str,
        *,
        operation_key: str,
    ) -> dict[str, Any]:
        """用人工选定的元数据，直接重试一个已扫描到的源文件。"""
        with self:
            source = ImportFile(
                source_ref=failure_item["source_ref"],
                name=failure_item["name"],
                relative_path=failure_item["relative_path"],
                size_bytes=failure_item["size_bytes"],
                is_video=True,
            )
            _validate_import_file(source)
            library_id = failure_item["library_id"]
            source_disposition = failure_item.get("source_disposition", "keep")
            library, storage = self._resolve_library_and_storage(
                library_id,
                source_ref=source.source_ref,
                source_disposition=source_disposition,
            )
            download_task_id = failure_item.get("download_task_id")
            source_snapshot = _load_source_snapshot(download_task_id)
            tag_rules = media_tag_service.load_active_rules()

            from src.service.transfers.imports import metadata_search_service

            with metadata_search_service.fetch_candidate(candidate_id) as (
                detail,
                metadata_source,
            ):
                try:
                    staged, movie, media = _stage_and_create_jav_media(
                        storage=storage,
                        library=library,
                        source=source,
                        movie_number=detail.movie_number,
                        source_disposition=source_disposition,
                        operation_key=operation_key,
                        resolve_movie=lambda: self.catalog_import_service.import_movie(
                            detail, metadata_source
                        )[0],
                        source_snapshot=source_snapshot,
                        download_task_id=download_task_id,
                        tag_rules=tag_rules,
                    )
                except ProviderOperationError as exc:
                    raise provider_error(exc) from exc

                try:
                    storage.finalize_import(receipt=staged.receipt)
                except ProviderOperationError as exc:
                    raise provider_error(exc) from exc

                _sync_download_task_movie_number(download_task_id, movie.movie_number)
                _subscribe_imported_movie(movie)
                if source_disposition in {"keep", "in_place"}:
                    identity = _read_source_identity(
                        storage, source, library_id=library_id
                    )
                    if identity is not None:
                        media.import_source_identity = identity
                        media.save(only=[Media.import_source_identity])

            return {
                "imported_count": 1,
                "skipped_count": 0,
                "failed_count": 0,
                "new_playable_movies": [
                    {
                        "id": movie.id,
                        "movie_number": movie.movie_number,
                        "title": movie.title,
                    }
                ],
                "created_video_ids": [],
                "movie_id": movie.id,
                "media_id": media.id,
            }
