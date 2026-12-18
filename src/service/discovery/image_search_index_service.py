"""图搜向量索引构建、嵌入空间兼容性维护、重建入队与健康探针。"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from src.common.errors import ApiError
from src.common.image_store import read_image_bytes, read_image_bytes_batch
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
# 有界流水线参数：提前预读与缓冲写库消除推理空闲期，同时把常驻内存控制在十余 MB 内。
_PREFETCH_BATCH_LIMIT = 3
_UPSERT_BUFFER_LIMIT = 3
_MAX_IN_FLIGHT_INFERENCE = 2
_PIPELINED_INFERENCE_MAX_CHUNK_SECONDS = 15.0
_SPACE_CHECK_INTERVAL_SECONDS = 30.0
# 全量重置按主键区间分批提交，避免千万行单事务锁表与 WAL 爆峰。
_RESET_BATCH_SIZE = 50_000
# 达到该待索引量或全量重置时临时暂停 Qdrant 后台建图，灌完后再恢复以压低合并写放大。
_BULK_INDEXING_THRESHOLD = 50_000
# 保存默认读图函数引用，便于在不破坏单测 monkeypatch 的前提下启用同 ZIP 批量读优化。
_DEFAULT_READ_IMAGE_BYTES = read_image_bytes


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


def has_pending_images() -> bool:
    """只读探测是否存在待索引的缩略图、剧情图或封面图；命中首行即停，供定时门控跳过空转。"""
    if (
        MediaThumbnail.select(MediaThumbnail.id)
        .join(Media)
        .where(
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
            Media.movie.is_null(False),
        )
        .exists()
    ):
        return True
    if (
        MoviePlotImage.select(MoviePlotImage.id)
        .where(
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING
        )
        .exists()
    ):
        return True
    return (
        Movie.select(Movie.id)
        .where(
            Movie.cover_image.is_null(False),
            Movie.cover_image_search_index_status
            == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
        )
        .exists()
    )


def _pending_image_count() -> int:
    # 仅统计待索引条数时避免 JOIN 千万行级 image 表：外键 NOT NULL + CASCADE 保证关联行存在，
    # 单表（缩略图仅连小表 media 过滤非 JAV）即可走索引计数，防止大表 Hash Join 溢写临时文件。
    pending_thumbnails = (
        MediaThumbnail.select()
        .join(Media)
        .where(
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
            Media.movie.is_null(False),
        )
        .count()
    )
    pending_plot_images = (
        MoviePlotImage.select()
        .where(
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING
        )
        .count()
    )
    pending_cover_images = (
        Movie.select()
        .where(
            Movie.cover_image.is_null(False),
            Movie.cover_image_search_index_status
            == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
        )
        .count()
    )
    return int(pending_thumbnails + pending_plot_images + pending_cover_images)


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


@dataclass(frozen=True)
class _ImageSnapshot:
    item_id: int
    origin: str
    meta: Any


@dataclass
class _IndexQueue:
    key: str
    label: str
    store: Any
    model: Any
    id_field: Any
    status_field: Any
    success_status: int
    failed_status: int
    query_factory: Callable[[], Any]
    snapshot_builder: Callable[[object], _ImageSnapshot]
    record_builder: Callable[[Any, list[float]], Any]
    last_id: int = 0
    exhausted: bool = False


@dataclass
class _PreparedBatch:
    queue: _IndexQueue
    total_count: int
    remaining_chunks: int
    failed_ids: list[int]
    records: list[Any] = field(default_factory=list)
    successful_ids: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class _InFlightChunk:
    batch: _PreparedBatch
    snapshots: list[_ImageSnapshot]
    future: Future[list[Sequence[float] | None]]
    submitted_at: float


@dataclass(frozen=True)
class _PendingUpsert:
    batch: _PreparedBatch
    future: Future[None] | None


def _load_snapshot_batch(
    snapshots: Sequence[_ImageSnapshot],
    *,
    label: str,
) -> tuple[list[tuple[_ImageSnapshot, bytes]], list[int]]:
    # 生产环境走同 ZIP 单次打开批量读；若测试替换了 read_image_bytes 则尊重替换函数。
    if read_image_bytes is _DEFAULT_READ_IMAGE_BYTES:
        raw_results = read_image_bytes_batch([item.origin for item in snapshots])
    else:
        raw_results = []
        for item in snapshots:
            try:
                raw_results.append((read_image_bytes(item.origin), None))
            except Exception as exc:
                raw_results.append((None, exc))

    valid_pairs: list[tuple[_ImageSnapshot, bytes]] = []
    failed_ids: list[int] = []
    for item, (raw_bytes, exc) in zip(snapshots, raw_results):
        if exc is None and raw_bytes is not None:
            try:
                valid_pairs.append((item, _normalize_image_payload(raw_bytes)))
                continue
            except Exception as norm_exc:
                exc = norm_exc
        # 单张图读取/解码失败只跳过该图，不能中断整批索引。
        logger.warning(
            "{} is unavailable id={} origin={} detail={}",
            label,
            item.item_id,
            item.origin,
            exc,
        )
        failed_ids.append(item.item_id)
    return valid_pairs, failed_ids


def _batched_reset_by_id_range(
    model,
    id_field,
    *,
    build_update: Callable[[int, int], Any],
    batch_size: int = _RESET_BATCH_SIZE,
) -> int:
    from peewee import fn

    bounds = model.select(fn.MIN(id_field), fn.MAX(id_field)).tuples().first()
    if not bounds or bounds[0] is None or bounds[1] is None:
        return 0
    cursor = int(bounds[0])
    max_id = int(bounds[1])
    total_reset = 0
    while cursor <= max_id:
        upper = min(cursor + batch_size - 1, max_id)
        with get_database().atomic():
            total_reset += int(build_update(cursor, upper).execute())
        cursor = upper + 1
    return total_reset


def _reset_for_rebuild(*, store, plot_store, cover_store, embedder) -> dict[str, int]:
    space = embedder.describe()
    with get_database().atomic():
        sessions_deleted = ImageSearchSession.delete().execute()
        # 先清除已索引空间标记：若清空向量库或分批重置中途中断，剩余 SUCCESS 行会触发
        # REBUILD_REQUIRED，避免系统误判为已就绪并永久漏索引未重置图片。
        ImageSearchIndexState.delete().execute()

    store.clear()
    plot_store.clear()
    cover_store.clear()

    thumbnails_reset = _batched_reset_by_id_range(
        MediaThumbnail,
        MediaThumbnail.id,
        build_update=lambda low, high: (
            MediaThumbnail.update(
                image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING
            )
            .from_(Media)
            .where(
                MediaThumbnail.media == Media.id,
                Media.movie.is_null(False),
                MediaThumbnail.id >= low,
                MediaThumbnail.id <= high,
                MediaThumbnail.image_search_index_status
                != MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
            )
        ),
    )
    plot_images_reset = _batched_reset_by_id_range(
        MoviePlotImage,
        MoviePlotImage.id,
        build_update=lambda low, high: (
            MoviePlotImage.update(
                image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING
            ).where(
                MoviePlotImage.id >= low,
                MoviePlotImage.id <= high,
                MoviePlotImage.image_search_index_status
                != MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING,
            )
        ),
    )
    cover_images_reset = _batched_reset_by_id_range(
        Movie,
        Movie.id,
        build_update=lambda low, high: (
            Movie.update(
                cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING
            ).where(
                Movie.id >= low,
                Movie.id <= high,
                Movie.cover_image.is_null(False),
                Movie.cover_image_search_index_status
                != Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
            )
        ),
    )
    with get_database().atomic():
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
    cancel_check=None,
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
    bulk_mode_stores: list[Any] = []
    use_bulk_indexing = bool(reset)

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
        if use_bulk_indexing and callable(
            getattr(target_store, "set_bulk_indexing_mode", None)
        ):
            target_store.set_bulk_indexing_mode(True)
            bulk_mode_stores.append(target_store)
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

    if not reset and not has_pending_images():
        # 正常空转已被定时门控拦在入队前；走到这里通常是异常中断后的核销或手动触发，
        # 顺手校准一次运行参数，避免大批量中断把 Qdrant 留在 indexing_threshold=0。
        for target_store in (thumbnail_store, resolved_plot_store, resolved_cover_store):
            restore = getattr(target_store, "restore_runtime_config", None)
            if callable(restore):
                restore()
        logger.debug("Image search index skipped: no pending images")
        return build_summary(0)

    remaining_pending = 0
    next_progress_at = 0.0
    next_log_at = 0.0
    if progress_callback is not None:
        emit_progress(
            progress_callback,
            current=0,
            total=0,
            text_key="tasks.image_search_index.progress.counting_pending",
            text_params={"stage": stage_count, "stages": stage_count},
        )
        pending_images = _pending_image_count()
        remaining_pending = pending_images
        if pending_images >= _BULK_INDEXING_THRESHOLD:
            use_bulk_indexing = True
        logger.info("Image search index started pending_images={}", pending_images)
        emit_index_progress(pending_images)
        next_progress_at = time.monotonic() + 2
        next_log_at = time.monotonic() + 30
    elif not use_bulk_indexing:
        if _pending_image_count() >= _BULK_INDEXING_THRESHOLD:
            use_bulk_indexing = True

    queues = [
        _IndexQueue(
            key="thumbnails",
            label="Image search thumbnail",
            store=thumbnail_store,
            model=MediaThumbnail,
            id_field=MediaThumbnail.id,
            status_field=MediaThumbnail.image_search_index_status,
            success_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
            failed_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED,
            query_factory=_pending_thumbnail_query,
            snapshot_builder=lambda item: _ImageSnapshot(
                item_id=item.id,
                origin=item.image.origin,
                meta=(item.id, item.media_id, item.media.movie.id, item.offset),
            ),
            record_builder=lambda meta, vector: ThumbnailVectorRecord(
                thumbnail_id=meta[0],
                media_id=meta[1],
                movie_id=meta[2],
                offset_seconds=meta[3],
                vector=vector,
            ),
        ),
        _IndexQueue(
            key="plot_images",
            label="Plot image",
            store=resolved_plot_store,
            model=MoviePlotImage,
            id_field=MoviePlotImage.id,
            status_field=MoviePlotImage.image_search_index_status,
            success_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
            failed_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_FAILED,
            query_factory=_pending_plot_image_query,
            snapshot_builder=lambda item: _ImageSnapshot(
                item_id=item.id,
                origin=item.image.origin,
                meta=(item.id, item.movie_id),
            ),
            record_builder=lambda meta, vector: PlotImageVectorRecord(
                plot_image_id=meta[0],
                movie_id=meta[1],
                vector=vector,
            ),
        ),
        _IndexQueue(
            key="cover_images",
            label="Cover image",
            store=resolved_cover_store,
            model=Movie,
            id_field=Movie.id,
            status_field=Movie.cover_image_search_index_status,
            success_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
            failed_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED,
            query_factory=_pending_cover_image_query,
            snapshot_builder=lambda item: _ImageSnapshot(
                item_id=item.id,
                origin=item.cover_image.origin,
                meta=item.id,
            ),
            record_builder=lambda meta, vector: CoverImageVectorRecord(
                movie_id=meta,
                vector=vector,
            ),
        ),
    ]

    vector_size: int | None = None
    next_space_check_at = 0.0
    queue_cursor = 0
    max_in_flight = 1
    pipelined_inference_threshold = min(
        _PIPELINED_INFERENCE_MAX_CHUNK_SECONDS,
        float(settings.image_search.inference_timeout_seconds) / 4.0,
    )
    prefetch_queue: deque[
        tuple[_IndexQueue, int, Future[tuple[list[tuple[_ImageSnapshot, bytes]], list[int]]]]
    ] = deque()
    ready_chunks: deque[tuple[_PreparedBatch, list[_ImageSnapshot], list[bytes]]] = deque()
    in_flight_chunks: deque[_InFlightChunk] = deque()
    pending_upserts: deque[_PendingUpsert] = deque()

    def verify_space(*, force: bool = False) -> int:
        nonlocal vector_size, next_space_check_at
        now = time.monotonic()
        if vector_size is not None and not force and now < next_space_check_at:
            return vector_size
        # 长任务按时间节流校验嵌入空间，既防止中途切换同维模型静默混写，又避免每批多一次往返。
        space = resolved_embedder.describe()
        prepare_for_indexing(space.space_id)
        resolved_dim = int(space.dimension)
        if resolved_dim <= 0:
            raise RuntimeError("embedding service dimension is invalid")
        vector_size = resolved_dim
        next_space_check_at = now + _SPACE_CHECK_INTERVAL_SECONDS
        return vector_size

    def fill_prefetch(read_executor: ThreadPoolExecutor) -> None:
        nonlocal queue_cursor
        while len(prefetch_queue) < _PREFETCH_BATCH_LIMIT:
            fetched = False
            for offset in range(len(queues)):
                index = (queue_cursor + offset) % len(queues)
                queue = queues[index]
                if queue.exhausted:
                    continue
                rows = list(
                    queue.query_factory()
                    .where(queue.id_field > queue.last_id)
                    .order_by(queue.id_field.asc())
                    .limit(work_batch_size)
                )
                queue_cursor = (index + 1) % len(queues)
                if len(rows) < work_batch_size:
                    queue.exhausted = True
                if not rows:
                    continue
                queue.last_id = rows[-1].id
                # 先在主线程提取轻量快照，避免工作线程触发 Peewee 延迟查询。
                snapshots = [queue.snapshot_builder(row) for row in rows]
                dim = verify_space(force=vector_size is None)
                ensure_store_ready(queue.store, dim)
                future = read_executor.submit(
                    _load_snapshot_batch, snapshots, label=queue.label
                )
                prefetch_queue.append((queue, len(snapshots), future))
                fetched = True
                break
            if not fetched:
                break

    def drain_completed_upserts(
        *, block_if_full: bool = False, drain_all: bool = False
    ) -> None:
        nonlocal remaining_pending, next_progress_at, next_log_at
        while pending_upserts:
            head = pending_upserts[0]
            should_wait = (
                drain_all
                or head.future is None
                or head.future.done()
                or (block_if_full and len(pending_upserts) >= _UPSERT_BUFFER_LIMIT)
            )
            if not should_wait:
                break
            pending_upserts.popleft()
            if head.future is not None:
                head.future.result()
            batch = head.batch
            queue = batch.queue
            successful, failed = _commit_statuses(
                queue.model,
                batch.successful_ids,
                batch.failed_ids,
                success_status=queue.success_status,
                failed_status=queue.failed_status,
                status_field=queue.status_field,
            )
            stats[f"processed_{queue.key}"] += batch.total_count
            stats[f"successful_{queue.key}"] += successful
            stats[f"failed_{queue.key}"] += failed
            remaining_pending = max(0, remaining_pending - batch.total_count)

            now = time.monotonic()
            if progress_callback is not None and now >= next_progress_at:
                progress_summary = emit_index_progress(remaining_pending)
                next_progress_at = now + 2
                if now >= next_log_at:
                    logger.info(
                        "Image search index progress processed={} succeeded={} failed={} pending={}",
                        progress_summary["processed"],
                        progress_summary["succeeded"],
                        progress_summary["failed"],
                        progress_summary["pending"],
                    )
                    next_log_at = now + 30

    def prepare_next_ready_batch() -> None:
        queue, total_count, read_future = prefetch_queue.popleft()
        valid_pairs, failed_ids = read_future.result()
        verify_space()
        if not valid_pairs:
            empty_batch = _PreparedBatch(
                queue=queue,
                total_count=total_count,
                remaining_chunks=0,
                failed_ids=failed_ids,
            )
            pending_upserts.append(_PendingUpsert(batch=empty_batch, future=None))
            return

        chunk_slices = [
            valid_pairs[start : start + inference_batch_size]
            for start in range(0, len(valid_pairs), inference_batch_size)
        ]
        batch = _PreparedBatch(
            queue=queue,
            total_count=total_count,
            remaining_chunks=len(chunk_slices),
            failed_ids=failed_ids,
        )
        for chunk in chunk_slices:
            ready_chunks.append(
                (
                    batch,
                    [snapshot for snapshot, _ in chunk],
                    [payload for _, payload in chunk],
                )
            )

    def submit_inference_chunks(
        read_executor: ThreadPoolExecutor,
        infer_executor: ThreadPoolExecutor,
    ) -> None:
        while (
            len(in_flight_chunks) < max_in_flight
            and len(pending_upserts) < _UPSERT_BUFFER_LIMIT
        ):
            if not ready_chunks:
                if not prefetch_queue:
                    fill_prefetch(read_executor)
                if not prefetch_queue:
                    break
                if in_flight_chunks and not prefetch_queue[0][2].done():
                    break
                prepare_next_ready_batch()
                continue
            batch, chunk_snapshots, chunk_payloads = ready_chunks.popleft()
            future = infer_executor.submit(
                _embed_image_payloads, resolved_embedder, chunk_payloads
            )
            in_flight_chunks.append(
                _InFlightChunk(
                    batch=batch,
                    snapshots=chunk_snapshots,
                    future=future,
                    submitted_at=time.monotonic(),
                )
            )

    read_executor = ThreadPoolExecutor(max_workers=_PREFETCH_BATCH_LIMIT)
    infer_executor = ThreadPoolExecutor(max_workers=_MAX_IN_FLIGHT_INFERENCE)
    upsert_executor = ThreadPoolExecutor(max_workers=1)
    try:
        while True:
            drain_completed_upserts(block_if_full=False)
            # 在途 HTTP 推理受 inference_timeout_seconds 限制，仅在批边界协作检查取消。
            if callable(cancel_check):
                cancel_check()
            drain_completed_upserts(block_if_full=True)
            fill_prefetch(read_executor)
            submit_inference_chunks(read_executor, infer_executor)

            if not in_flight_chunks:
                if ready_chunks or prefetch_queue:
                    continue
                break

            chunk = in_flight_chunks.popleft()
            vectors = chunk.future.result()
            # 推理较快时自动维持 2 个在途请求消除块间空隙；慢 CPU 退回单并发避免排队超时。
            chunk_elapsed = time.monotonic() - chunk.submitted_at
            max_in_flight = (
                _MAX_IN_FLIGHT_INFERENCE
                if chunk_elapsed < pipelined_inference_threshold
                else 1
            )

            batch = chunk.batch
            for snapshot, vector in zip(chunk.snapshots, vectors):
                if vector is None:
                    logger.warning(
                        "Embedding service rejected {} id={}",
                        batch.queue.label,
                        snapshot.item_id,
                    )
                    batch.failed_ids.append(snapshot.item_id)
                    continue
                batch.records.append(
                    batch.queue.record_builder(
                        snapshot.meta, [float(v) for v in vector]
                    )
                )
                batch.successful_ids.append(snapshot.item_id)

            batch.remaining_chunks -= 1
            if batch.remaining_chunks == 0:
                upsert_future = (
                    upsert_executor.submit(
                        batch.queue.store.upsert_records, batch.records
                    )
                    if batch.records
                    else None
                )
                pending_upserts.append(
                    _PendingUpsert(batch=batch, future=upsert_future)
                )

        drain_completed_upserts(drain_all=True)
    finally:
        read_executor.shutdown(wait=True, cancel_futures=True)
        infer_executor.shutdown(wait=True, cancel_futures=True)
        upsert_executor.shutdown(wait=True, cancel_futures=True)
        for target_store in bulk_mode_stores:
            target_store.set_bulk_indexing_mode(False)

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
