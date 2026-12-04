"""图搜向量索引构建、嵌入空间兼容性维护、重建入队与健康探针。"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from loguru import logger

from src.common.errors import ApiError
from src.common.image_store import read_image_bytes
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.config.optional_services import image_search_enabled, require_image_search
from src.model import (
    BackgroundTaskRun,
    Image,
    ImageSearchIndexState,
    ImageSearchSession,
    Media,
    MediaThumbnail,
    Movie,
    MoviePlotImage,
)
from src.model.base import get_database
from src.schema.system.status import (
    StatusEmbeddingServiceSummary,
    StatusImageSearchIndexingSummary,
    StatusImageSearchIndexSpaceSummary,
    StatusImageSearchResource,
    StatusImageSearchVectorStoreSummary,
)
from src.service.discovery.embedding_client import (
    EmbeddingClientError,
    get_embedding_client,
)
from src.service.discovery.qdrant_cover_image_store import (
    CoverImageVectorRecord,
    get_qdrant_cover_image_store,
)
from src.service.discovery.qdrant_plot_image_store import (
    PlotImageVectorRecord,
    get_qdrant_plot_image_store,
)
from src.service.discovery.qdrant_thumbnail_store import (
    QdrantThumbnailStore,
    ThumbnailVectorRecord,
    get_qdrant_thumbnail_store,
)
from src.service.helpers import emit_progress

INDEX_SPACE_STATE_READY = "ready"
INDEX_SPACE_STATE_REBUILD_REQUIRED = "rebuild_required"
INDEX_SPACE_STATE_UNINITIALIZED = "uninitialized"
INDEX_SPACE_STATE_UNAVAILABLE = "unavailable"
IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE = "image_search_index_rebuild_required"
# 读图并发保持克制默认值，兼顾机械盘 NCQ 吞吐与宿主机 IO 余量，不向用户暴露额外调参。
_IMAGE_READ_CONCURRENCY = 4


@dataclass(frozen=True)
class ImageSearchIndexSpaceStatus:
    state: str
    indexed_space_id: str | None
    current_space_id: str | None


class ImageSearchIndexRebuildRequiredError(RuntimeError):
    def __init__(self, status: ImageSearchIndexSpaceStatus) -> None:
        super().__init__(
            "Image search index must be rebuilt for the current embedding space"
        )
        self.status = status

    @property
    def details(self) -> dict[str, str | None]:
        return {
            "reason": (
                "space_id_changed"
                if self.status.indexed_space_id
                else "historical_space_unknown"
            ),
            "indexed_space_id": self.status.indexed_space_id,
            "current_space_id": self.status.current_space_id,
        }


def _has_completed_index_records() -> bool:
    return bool(
        MediaThumbnail.select()
        .where(
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        )
        .exists()
        or MoviePlotImage.select()
        .where(
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        )
        .exists()
        or Movie.select()
        .where(
            Movie.cover_image.is_null(False),
            Movie.cover_image_search_index_status
            == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        .exists()
    )


def get_index_space_status(current_space_id: str | None) -> ImageSearchIndexSpaceStatus:
    state = ImageSearchIndexState.get_or_none(ImageSearchIndexState.id == 1)
    indexed_space_id = state.indexed_space_id if state is not None else None
    normalized_current_space_id = (current_space_id or "").strip() or None

    if normalized_current_space_id is None:
        return ImageSearchIndexSpaceStatus(
            state=INDEX_SPACE_STATE_UNAVAILABLE,
            indexed_space_id=indexed_space_id,
            current_space_id=None,
        )
    if indexed_space_id == normalized_current_space_id:
        return ImageSearchIndexSpaceStatus(
            state=INDEX_SPACE_STATE_READY,
            indexed_space_id=indexed_space_id,
            current_space_id=normalized_current_space_id,
        )
    if indexed_space_id is not None or _has_completed_index_records():
        return ImageSearchIndexSpaceStatus(
            state=INDEX_SPACE_STATE_REBUILD_REQUIRED,
            indexed_space_id=indexed_space_id,
            current_space_id=normalized_current_space_id,
        )
    return ImageSearchIndexSpaceStatus(
        state=INDEX_SPACE_STATE_UNINITIALIZED,
        indexed_space_id=None,
        current_space_id=normalized_current_space_id,
    )


def ensure_search_ready(current_space_id: str) -> None:
    status = get_index_space_status(current_space_id)
    if status.state == INDEX_SPACE_STATE_REBUILD_REQUIRED:
        raise ImageSearchIndexRebuildRequiredError(status)


def prepare_for_indexing(current_space_id: str) -> None:
    status = get_index_space_status(current_space_id)
    if status.state == INDEX_SPACE_STATE_READY:
        return
    if status.state == INDEX_SPACE_STATE_UNINITIALIZED:
        ImageSearchIndexState.create(id=1, indexed_space_id=current_space_id)
        return
    raise ImageSearchIndexRebuildRequiredError(status)


def set_indexed_space(current_space_id: str) -> None:
    state = ImageSearchIndexState.get_or_none(ImageSearchIndexState.id == 1)
    if state is None:
        ImageSearchIndexState.create(id=1, indexed_space_id=current_space_id)
        return
    if state.indexed_space_id != current_space_id:
        state.indexed_space_id = current_space_id
        state.save(only=[ImageSearchIndexState.indexed_space_id])


def _pending_thumbnail_query():
    # 图像检索只覆盖归属 JAV 影片的缩略图。
    return (
        MediaThumbnail.select(MediaThumbnail, Image, Media, Movie)
        .join(Image)
        .switch(MediaThumbnail)
        .join(Media)
        .join(Movie, on=(Media.movie == Movie.movie_number))
        .where(
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
            Media.movie.is_null(False),
        )
    )


def _pending_plot_image_query():
    return (
        MoviePlotImage.select(MoviePlotImage, Image, Movie)
        .join(Image)
        .switch(MoviePlotImage)
        .join(Movie)
        .where(
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING
        )
    )


def _pending_cover_image_query():
    return (
        Movie.select(Movie, Image)
        .join(Image, on=(Movie.cover_image == Image.id))
        .where(
            Movie.cover_image.is_null(False),
            Movie.cover_image_search_index_status
            == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
        )
    )


def _pending_image_count() -> int:
    return int(
        _pending_thumbnail_query().count()
        + _pending_plot_image_query().count()
        + _pending_cover_image_query().count()
    )


def _normalize_image_payload(payload: bytes) -> bytes:
    if payload.startswith(b"\xff\xd8\xff") or (
        payload.startswith(b"RIFF") and payload[8:12] == b"WEBP"
    ):
        return payload
    from src.service.discovery.image_search_service import normalize_image_search_query

    return normalize_image_search_query(payload)


def _embed_image_payloads(
    embedder, payloads: list[bytes]
) -> list[Sequence[float] | None]:
    if not payloads:
        return []
    try:
        return embedder.embed_images(payloads)
    except EmbeddingClientError as exc:
        if exc.status_code not in (413, 422):
            raise
        if len(payloads) == 1:
            return [None]
        logger.warning(
            "Embedding service rejected an image batch; retrying images individually "
            "batch_size={} status_code={}",
            len(payloads),
            exc.status_code,
        )
        vectors: list[Sequence[float] | None] = []
        for payload in payloads:
            try:
                vectors.append(embedder.embed_images([payload])[0])
            except EmbeddingClientError as item_exc:
                if item_exc.status_code in (413, 422):
                    vectors.append(None)
                    continue
                raise
        return vectors


def _commit_statuses(
    model,
    successful_ids: Sequence[int],
    failed_ids: Sequence[int],
    *,
    success_status: int,
    failed_status: int,
    status_field=None,
) -> tuple[int, int]:
    target_field = status_field or model.image_search_index_status
    counts: list[int] = []
    with get_database().atomic():
        for record_ids, status in (
            (successful_ids, success_status),
            (failed_ids, failed_status),
        ):
            unique_ids = list(dict.fromkeys(record_ids))
            counts.append(
                model.update({target_field: status})
                .where(model.id.in_(unique_ids))
                .execute()
                if unique_ids
                else 0
            )
    return counts[0], counts[1]


def _read_and_normalize_image(origin: str) -> bytes:
    return _normalize_image_payload(read_image_bytes(origin))


def _load_batch_payloads(
    items: Sequence,
    *,
    origin_getter: Callable[[object], str],
    read_executor: ThreadPoolExecutor | None,
) -> list[tuple[object, str, bytes | None, Exception | None]]:
    # 先在主线程提取 origin，避免工作线程触发 Peewee 延迟查询。
    item_origins = [(item, origin_getter(item)) for item in items]
    if read_executor is None or len(item_origins) <= 1:
        results: list[tuple[object, str, bytes | None, Exception | None]] = []
        for item, origin in item_origins:
            try:
                results.append((item, origin, _read_and_normalize_image(origin), None))
            except Exception as exc:
                results.append((item, origin, None, exc))
        return results

    futures = [
        (item, origin, read_executor.submit(_read_and_normalize_image, origin))
        for item, origin in item_origins
    ]
    results = []
    for item, origin, future in futures:
        try:
            results.append((item, origin, future.result(), None))
        except Exception as exc:
            results.append((item, origin, None, exc))
    return results


def _index_image_batch(
    items: Sequence,
    inference_batch_size: int,
    *,
    embedder,
    label: str,
    store,
    model,
    record_builder,
    record_id_getter,
    success_status: int,
    failed_status: int,
    origin_getter: Callable[[object], str] = lambda item: item.image.origin,
    status_field=None,
    read_executor: ThreadPoolExecutor | None = None,
) -> tuple[int, int, list[int]]:
    loaded = _load_batch_payloads(
        items,
        origin_getter=origin_getter,
        read_executor=read_executor,
    )
    valid_pairs: list[tuple[object, bytes]] = []
    failed_ids: list[int] = []
    for item, origin, payload, exc in loaded:
        if exc is not None or payload is None:
            # 单张图读取/解码失败只跳过该图，不能中断整批索引。
            logger.warning(
                "{} is unavailable id={} origin={} detail={}",
                label,
                item.id,
                origin,
                exc,
            )
            failed_ids.append(item.id)
            continue
        valid_pairs.append((item, payload))

    records = []
    for start in range(0, len(valid_pairs), inference_batch_size):
        chunk = valid_pairs[start : start + inference_batch_size]
        valid_items = [item for item, _ in chunk]
        payloads = [payload for _, payload in chunk]
        for item, vector in zip(valid_items, _embed_image_payloads(embedder, payloads)):
            if vector is None:
                logger.warning("Embedding service rejected {} id={}", label, item.id)
                failed_ids.append(item.id)
                continue
            records.append(record_builder(item, [float(v) for v in vector]))

    if records:
        store.upsert_records(records)
    successful_ids = [record_id_getter(record) for record in records]
    successful_count, failed_count = _commit_statuses(
        model,
        successful_ids,
        failed_ids,
        success_status=success_status,
        failed_status=failed_status,
        status_field=status_field,
    )
    return successful_count, failed_count, successful_ids


def _reset_for_rebuild(*, store, plot_store, cover_store, embedder) -> dict[str, int]:
    space = embedder.describe()
    store.clear()
    plot_store.clear()
    cover_store.clear()
    with get_database().atomic():
        sessions_deleted = ImageSearchSession.delete().execute()
        thumbnails_reset = (
            MediaThumbnail.update(
                image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING
            )
            .from_(Media)
            .where(MediaThumbnail.media == Media.id, Media.movie.is_null(False))
            .execute()
        )
        plot_images_reset = MoviePlotImage.update(
            image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING
        ).execute()
        cover_images_reset = (
            Movie.update(
                cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING
            )
            .where(Movie.cover_image.is_null(False))
            .execute()
        )
        Movie.update(
            cover_appeal_version=None,
            media_appeal_version=None,
        ).execute()
        set_indexed_space(space.space_id)
    return {
        "sessions_deleted": int(sessions_deleted),
        "thumbnails_reset": int(thumbnails_reset),
        "plot_images_reset": int(plot_images_reset),
        "cover_images_reset": int(cover_images_reset),
    }


def index_pending_images(
    progress_callback=None,
    *,
    reset: bool = False,
    store=None,
    plot_store=None,
    cover_store=None,
    embedder=None,
) -> dict[str, int]:
    thumbnail_store = store or get_qdrant_thumbnail_store()
    resolved_plot_store = plot_store or get_qdrant_plot_image_store()
    resolved_cover_store = cover_store or get_qdrant_cover_image_store()
    resolved_embedder = embedder or get_embedding_client()
    ready_store_ids: set[int] = set()

    stats = {
        "processed_thumbnails": 0,
        "successful_thumbnails": 0,
        "failed_thumbnails": 0,
        "processed_plot_images": 0,
        "successful_plot_images": 0,
        "failed_plot_images": 0,
        "processed_cover_images": 0,
        "successful_cover_images": 0,
        "failed_cover_images": 0,
    }
    started_at = time.monotonic()
    work_batch_size = max(1, int(settings.image_search.index_upsert_batch_size))
    inference_batch_size = max(1, int(settings.image_search.inference_batch_size))
    stage_count = 2 if reset else 1
    reset_stats: dict[str, int] = {}

    def ensure_store_ready(target_store, vector_size: int) -> None:
        store_key = id(target_store)
        if store_key in ready_store_ids:
            return
        target_store.ensure_table(vector_size)
        target_store.ensure_scalar_indices()
        ready_store_ids.add(store_key)

    def build_summary(pending: int) -> dict[str, int]:
        processed = (
            stats["processed_thumbnails"]
            + stats["processed_plot_images"]
            + stats["processed_cover_images"]
        )
        succeeded = (
            stats["successful_thumbnails"]
            + stats["successful_plot_images"]
            + stats["successful_cover_images"]
        )
        failed = (
            stats["failed_thumbnails"]
            + stats["failed_plot_images"]
            + stats["failed_cover_images"]
        )
        return {
            **reset_stats,
            **stats,
            "processed": processed,
            "succeeded": succeeded,
            "failed": failed,
            "pending": pending,
        }

    def emit_index_progress(pending: int, *, completed: bool = False) -> dict[str, int]:
        summary = build_summary(pending)
        processed = summary["processed"]
        total = processed + pending
        emit_progress(
            progress_callback,
            current=processed,
            total=total,
            text_key=(
                "tasks.image_search_index.progress.building_completed"
                if completed
                else "tasks.image_search_index.progress.building"
            ),
            text_params={
                "stage": stage_count,
                "stages": stage_count,
                "processed": processed,
                "total": total,
                "succeeded": summary["succeeded"],
                "failed": summary["failed"],
                "pending": pending,
            },
            summary_patch=summary,
        )
        return summary

    if reset:
        emit_progress(
            progress_callback,
            current=0,
            total=0,
            text_key="tasks.image_search_index.progress.resetting",
        )
        reset_stats = _reset_for_rebuild(
            store=thumbnail_store,
            plot_store=resolved_plot_store,
            cover_store=resolved_cover_store,
            embedder=resolved_embedder,
        )
        if progress_callback is not None:
            emit_progress(
                progress_callback,
                current=0,
                total=0,
                text_key="tasks.image_search_index.progress.reset_completed",
                text_params={
                    "thumbnails": reset_stats["thumbnails_reset"],
                    "plot_images": reset_stats["plot_images_reset"],
                    "cover_images": reset_stats["cover_images_reset"],
                },
                summary_patch=build_summary(_pending_image_count()),
            )

    if progress_callback is not None:
        emit_progress(
            progress_callback,
            current=0,
            total=0,
            text_key="tasks.image_search_index.progress.counting_pending",
            text_params={"stage": stage_count, "stages": stage_count},
        )
        pending_images = _pending_image_count()
        logger.info("Image search index started pending_images={}", pending_images)
        emit_index_progress(pending_images)
        next_progress_at = time.monotonic() + 2
        next_log_at = time.monotonic() + 30

    with ThreadPoolExecutor(max_workers=_IMAGE_READ_CONCURRENCY) as read_executor:
        while True:
            thumbnails = list(
                _pending_thumbnail_query()
                .order_by(MediaThumbnail.id.asc())
                .limit(work_batch_size)
            )
            plot_images = list(
                _pending_plot_image_query()
                .order_by(MoviePlotImage.id.asc())
                .limit(work_batch_size)
            )
            cover_images = list(
                _pending_cover_image_query()
                .order_by(Movie.id.asc())
                .limit(work_batch_size)
            )
            if not thumbnails and not plot_images and not cover_images:
                break

            # 长任务每批校验嵌入空间，防止中途切换同维模型后向旧集合静默混写向量。
            space = resolved_embedder.describe()
            prepare_for_indexing(space.space_id)
            vector_size = int(space.dimension)
            if vector_size <= 0:
                raise RuntimeError("embedding service dimension is invalid")

            if thumbnails:
                ensure_store_ready(thumbnail_store, vector_size)
                successful, failed, successful_ids = _index_image_batch(
                    thumbnails,
                    inference_batch_size,
                    embedder=resolved_embedder,
                    label="Image search thumbnail",
                    store=thumbnail_store,
                    model=MediaThumbnail,
                    record_builder=lambda item, vector: ThumbnailVectorRecord(
                        thumbnail_id=item.id,
                        media_id=item.media_id,
                        movie_id=item.media.movie.id,
                        offset_seconds=item.offset,
                        vector=vector,
                    ),
                    record_id_getter=lambda record: record.thumbnail_id,
                    success_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
                    failed_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED,
                    read_executor=read_executor,
                )
                stats["processed_thumbnails"] += len(thumbnails)
                stats["successful_thumbnails"] += successful
                stats["failed_thumbnails"] += failed
                if successful_ids:
                    succeeded_set = set(successful_ids)
                    thumb_movie_ids = list(
                        {
                            item.media.movie.id
                            for item in thumbnails
                            if item.id in succeeded_set
                        }
                    )
                    if thumb_movie_ids:
                        Movie.update(media_appeal_version=None).where(
                            Movie.id.in_(thumb_movie_ids)
                        ).execute()

            if plot_images:
                ensure_store_ready(resolved_plot_store, vector_size)
                successful, failed, successful_ids = _index_image_batch(
                    plot_images,
                    inference_batch_size,
                    embedder=resolved_embedder,
                    label="Plot image",
                    store=resolved_plot_store,
                    model=MoviePlotImage,
                    record_builder=lambda item, vector: PlotImageVectorRecord(
                        plot_image_id=item.id,
                        movie_id=item.movie_id,
                        vector=vector,
                    ),
                    record_id_getter=lambda record: record.plot_image_id,
                    success_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
                    failed_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_FAILED,
                    read_executor=read_executor,
                )
                stats["processed_plot_images"] += len(plot_images)
                stats["successful_plot_images"] += successful
                stats["failed_plot_images"] += failed
                if successful_ids:
                    succeeded_set = set(successful_ids)
                    plot_movie_ids = list(
                        {
                            item.movie_id
                            for item in plot_images
                            if item.id in succeeded_set
                        }
                    )
                    if plot_movie_ids:
                        Movie.update(cover_appeal_version=None).where(
                            Movie.id.in_(plot_movie_ids)
                        ).execute()

            if cover_images:
                ensure_store_ready(resolved_cover_store, vector_size)
                successful, failed, successful_ids = _index_image_batch(
                    cover_images,
                    inference_batch_size,
                    embedder=resolved_embedder,
                    label="Cover image",
                    store=resolved_cover_store,
                    model=Movie,
                    record_builder=lambda item, vector: CoverImageVectorRecord(
                        movie_id=item.id,
                        vector=vector,
                    ),
                    record_id_getter=lambda record: record.movie_id,
                    success_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
                    failed_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED,
                    origin_getter=lambda item: item.cover_image.origin,
                    status_field=Movie.cover_image_search_index_status,
                    read_executor=read_executor,
                )
                stats["processed_cover_images"] += len(cover_images)
                stats["successful_cover_images"] += successful
                stats["failed_cover_images"] += failed
                if successful_ids:
                    Movie.update(cover_appeal_version=None).where(
                        Movie.id.in_(successful_ids)
                    ).execute()

            if progress_callback is not None and time.monotonic() >= next_progress_at:
                progress_summary = emit_index_progress(_pending_image_count())
                next_progress_at = time.monotonic() + 2
                if time.monotonic() >= next_log_at:
                    logger.info(
                        "Image search index progress processed={} succeeded={} failed={} pending={}",
                        progress_summary["processed"],
                        progress_summary["succeeded"],
                        progress_summary["failed"],
                        progress_summary["pending"],
                    )
                    next_log_at = time.monotonic() + 30

    summary = emit_index_progress(_pending_image_count(), completed=True)
    logger.info(
        "Finished image search indexing processed_thumbnails={} successful_thumbnails={} "
        "failed_thumbnails={} processed_plot_images={} successful_plot_images={} "
        "failed_plot_images={} processed_cover_images={} successful_cover_images={} "
        "failed_cover_images={} elapsed_ms={}",
        stats["processed_thumbnails"],
        stats["successful_thumbnails"],
        stats["failed_thumbnails"],
        stats["processed_plot_images"],
        stats["successful_plot_images"],
        stats["failed_plot_images"],
        stats["processed_cover_images"],
        stats["successful_cover_images"],
        stats["failed_cover_images"],
        int((time.monotonic() - started_at) * 1000),
    )
    return summary


def _probe_embedding_service() -> StatusEmbeddingServiceSummary:
    endpoint = str(settings.image_search.inference_base_url)
    try:
        space = get_embedding_client().describe()
    except EmbeddingClientError as exc:
        return StatusEmbeddingServiceSummary(
            healthy=False, endpoint=endpoint, error=exc.message
        )
    except Exception as exc:
        return StatusEmbeddingServiceSummary(
            healthy=False, endpoint=endpoint, error=str(exc)
        )
    return StatusEmbeddingServiceSummary(
        healthy=True,
        endpoint=endpoint,
        space_id=space.space_id,
        dimension=space.dimension,
        modalities=sorted(space.modalities),
    )


def _probe_vector_store() -> StatusImageSearchVectorStoreSummary:
    try:
        return StatusImageSearchVectorStoreSummary.model_validate(
            get_qdrant_thumbnail_store().inspect_status()
        )
    except Exception as exc:
        return StatusImageSearchVectorStoreSummary(
            healthy=False,
            url=str(settings.qdrant.url),
            collection_name=QdrantThumbnailStore.COLLECTION_NAME,
            exists=False,
            error=str(exc),
        )


def _indexing_status() -> StatusImageSearchIndexingSummary:
    from peewee import fn

    counts = dict(
        MediaThumbnail.select(
            MediaThumbnail.image_search_index_status,
            fn.COUNT(MediaThumbnail.id),
        )
        .where(
            MediaThumbnail.image_search_index_status.in_(
                (
                    MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
                    MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED,
                )
            )
        )
        .group_by(MediaThumbnail.image_search_index_status)
        .tuples()
    )
    return StatusImageSearchIndexingSummary(
        pending_thumbnails=int(
            counts.get(MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING, 0)
        ),
        failed_thumbnails=int(
            counts.get(MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED, 0)
        ),
    )


def _is_rebuilding() -> bool:
    task_run = (
        BackgroundTaskRun.select(BackgroundTaskRun.params)
        .where(
            BackgroundTaskRun.task_key == "image_search_index",
            BackgroundTaskRun.state.in_(("pending", "running")),
        )
        .first()
    )
    return task_run is not None and (task_run.params or {}).get("reset") is True


def get_image_search_status() -> StatusImageSearchResource:
    """探查图搜嵌入服务、Qdrant 集合、待索引统计与嵌入空间状态。"""
    if not image_search_enabled():
        return StatusImageSearchResource(
            enabled=False,
            healthy=False,
            checked_at=utc_now_for_db(),
            embedding_service=StatusEmbeddingServiceSummary(healthy=False),
            image_search_vector_store=StatusImageSearchVectorStoreSummary(
                healthy=False,
                url=settings.qdrant.url,
                collection_name=QdrantThumbnailStore.COLLECTION_NAME,
                exists=False,
            ),
            indexing=StatusImageSearchIndexingSummary(
                pending_thumbnails=0, failed_thumbnails=0
            ),
            index_space=StatusImageSearchIndexSpaceSummary(
                state=INDEX_SPACE_STATE_UNAVAILABLE
            ),
        )
    embedding_service = _probe_embedding_service()
    vector_store = _probe_vector_store()
    index_space = get_index_space_status(
        embedding_service.space_id if embedding_service.healthy else None
    )
    return StatusImageSearchResource(
        enabled=True,
        healthy=bool(embedding_service.healthy and vector_store.healthy),
        checked_at=utc_now_for_db(),
        embedding_service=embedding_service,
        image_search_vector_store=vector_store,
        indexing=_indexing_status(),
        index_space=StatusImageSearchIndexSpaceSummary(
            state=index_space.state,
            indexed_space_id=index_space.indexed_space_id,
            current_space_id=index_space.current_space_id,
            is_rebuilding=_is_rebuilding(),
        ),
    )


def reset_image_search() -> dict[str, int]:
    from src.service.system import task_queue_service
    from src.service.system.task_queue_service import TaskQueueConflictError

    require_image_search()
    try:
        task_run = task_queue_service.enqueue(
            task_key="image_search_index",
            trigger_type="manual",
            params={"reset": True},
            conflict="raise",
        )
    except TaskQueueConflictError as exc:
        raise ApiError(
            409,
            "image_search_reset_conflict",
            "Image search indexing is already running or queued",
            {"task_key": exc.task_key, "blocking_task_run_id": exc.blocking_task_run_id},
        ) from exc
    return {"task_run_id": int(task_run.id)}
