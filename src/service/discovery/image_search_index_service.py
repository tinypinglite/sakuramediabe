"""图搜向量索引构建、嵌入空间兼容性维护、重建入队与健康探针。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass

from loguru import logger

from src.common.errors import ApiError
from src.common.image_store import read_image_bytes
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.config.optional_services import image_search_enabled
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
from src.service.discovery.qdrant_plot_image_store import (
    PlotImageVectorRecord,
    QdrantPlotImageStore,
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


class ImageSearchIndexSpaceService:
    """维护图搜索索引与当前嵌入服务之间的空间兼容性。"""

    @classmethod
    def get_status(cls, current_space_id: str | None) -> ImageSearchIndexSpaceStatus:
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
        if indexed_space_id is not None or cls._has_completed_index_records():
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

    @classmethod
    def ensure_search_ready(cls, current_space_id: str) -> None:
        status = cls.get_status(current_space_id)
        if status.state == INDEX_SPACE_STATE_REBUILD_REQUIRED:
            raise ImageSearchIndexRebuildRequiredError(status)

    @classmethod
    def prepare_for_indexing(cls, current_space_id: str) -> None:
        status = cls.get_status(current_space_id)
        if status.state == INDEX_SPACE_STATE_READY:
            return
        if status.state == INDEX_SPACE_STATE_UNINITIALIZED:
            ImageSearchIndexState.create(id=1, indexed_space_id=current_space_id)
            return
        raise ImageSearchIndexRebuildRequiredError(status)

    @classmethod
    def set_indexed_space(cls, current_space_id: str) -> None:
        state = ImageSearchIndexState.get_or_none(ImageSearchIndexState.id == 1)
        if state is None:
            ImageSearchIndexState.create(id=1, indexed_space_id=current_space_id)
            return
        if state.indexed_space_id != current_space_id:
            state.indexed_space_id = current_space_id
            state.save(only=[ImageSearchIndexState.indexed_space_id])

    @staticmethod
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
        )


class ImageSearchIndexService:
    def __init__(
        self,
        store: QdrantThumbnailStore | None = None,
        plot_store: QdrantPlotImageStore | None = None,
        embedder=None,
    ) -> None:
        self.store = store or get_qdrant_thumbnail_store()
        self.plot_store = plot_store or get_qdrant_plot_image_store()
        self.embedder = embedder or get_embedding_client()
        self._stores_ready = False

    def ensure_stores_ready(self, vector_size: int) -> None:
        if self._stores_ready:
            return
        if vector_size <= 0:
            raise RuntimeError("embedding service dimension is invalid")
        for store in (self.store, self.plot_store):
            store.ensure_table(vector_size)
            store.ensure_scalar_indices()
        self._stores_ready = True

    def index_pending_images(
        self, progress_callback=None, *, reset: bool = False
    ) -> dict[str, int]:
        stats = {
            "processed_thumbnails": 0,
            "successful_thumbnails": 0,
            "failed_thumbnails": 0,
            "processed_plot_images": 0,
            "successful_plot_images": 0,
            "failed_plot_images": 0,
        }
        started_at = time.monotonic()
        work_batch_size = max(1, int(settings.image_search.index_upsert_batch_size))
        inference_batch_size = max(1, int(settings.image_search.inference_batch_size))
        stage_count = 2 if reset else 1
        reset_stats: dict[str, int] = {}

        def build_summary(pending: int) -> dict[str, int]:
            processed = stats["processed_thumbnails"] + stats["processed_plot_images"]
            succeeded = stats["successful_thumbnails"] + stats["successful_plot_images"]
            failed = stats["failed_thumbnails"] + stats["failed_plot_images"]
            return {
                **reset_stats,
                **stats,
                "processed": processed,
                "succeeded": succeeded,
                "failed": failed,
                "pending": pending,
            }

        def emit_index_progress(
            pending: int, *, completed: bool = False
        ) -> dict[str, int]:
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
            reset_stats = self._reset_for_rebuild()
            if progress_callback is not None:
                emit_progress(
                    progress_callback,
                    current=0,
                    total=0,
                    text_key="tasks.image_search_index.progress.reset_completed",
                    text_params={
                        "thumbnails": reset_stats["thumbnails_reset"],
                        "plot_images": reset_stats["plot_images_reset"],
                    },
                    summary_patch=build_summary(self._pending_image_count()),
                )

        if progress_callback is not None:
            emit_progress(
                progress_callback,
                current=0,
                total=0,
                text_key="tasks.image_search_index.progress.counting_pending",
                text_params={"stage": stage_count, "stages": stage_count},
            )
            pending_images = self._pending_image_count()
            logger.info("Image search index started pending_images={}", pending_images)
            emit_index_progress(pending_images)
            next_progress_at = time.monotonic() + 2
            next_log_at = time.monotonic() + 30

        while True:
            thumbnails = self._pending_thumbnails(work_batch_size)
            plot_images = self._pending_plot_images(work_batch_size)
            if not thumbnails and not plot_images:
                break

            space = self._prepare_index_space()
            self.ensure_stores_ready(int(space.dimension))
            if thumbnails:
                successful, failed = self._index_thumbnail_batch(
                    thumbnails, inference_batch_size
                )
                stats["processed_thumbnails"] += len(thumbnails)
                stats["successful_thumbnails"] += successful
                stats["failed_thumbnails"] += failed
            if plot_images:
                successful, failed = self._index_plot_image_batch(
                    plot_images, inference_batch_size
                )
                stats["processed_plot_images"] += len(plot_images)
                stats["successful_plot_images"] += successful
                stats["failed_plot_images"] += failed

            if (
                progress_callback is not None
                and time.monotonic() >= next_progress_at
            ):
                progress_summary = emit_index_progress(self._pending_image_count())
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

        remaining = self._pending_image_count()
        summary = emit_index_progress(remaining, completed=True)
        logger.info(
            "Finished image search indexing processed_thumbnails={} successful_thumbnails={} "
            "failed_thumbnails={} processed_plot_images={} successful_plot_images={} "
            "failed_plot_images={} elapsed_ms={}",
            stats["processed_thumbnails"],
            stats["successful_thumbnails"],
            stats["failed_thumbnails"],
            stats["processed_plot_images"],
            stats["successful_plot_images"],
            stats["failed_plot_images"],
            int((time.monotonic() - started_at) * 1000),
        )
        return summary

    def _prepare_index_space(self):
        space = self.embedder.describe()
        ImageSearchIndexSpaceService.prepare_for_indexing(space.space_id)
        return space

    def _reset_for_rebuild(self) -> dict[str, int]:
        space = self.embedder.describe()
        self.store.clear()
        self.plot_store.clear()
        self._stores_ready = False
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
            ImageSearchIndexSpaceService.set_indexed_space(space.space_id)
        return {
            "sessions_deleted": int(sessions_deleted),
            "thumbnails_reset": int(thumbnails_reset),
            "plot_images_reset": int(plot_images_reset),
        }

    @staticmethod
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

    @staticmethod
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

    @staticmethod
    def _pending_image_count() -> int:
        return int(
            ImageSearchIndexService._pending_thumbnail_query().count()
            + ImageSearchIndexService._pending_plot_image_query().count()
        )

    @staticmethod
    def _pending_thumbnails(limit: int) -> list[MediaThumbnail]:
        return list(
            ImageSearchIndexService._pending_thumbnail_query()
            .order_by(MediaThumbnail.id.asc())
            .limit(limit)
        )

    @staticmethod
    def _pending_plot_images(limit: int) -> list[MoviePlotImage]:
        return list(
            ImageSearchIndexService._pending_plot_image_query()
            .order_by(MoviePlotImage.id.asc())
            .limit(limit)
        )

    def _index_image_batch(
        self,
        items: Sequence,
        inference_batch_size: int,
        *,
        label: str,
        store,
        model,
        record_builder,
        record_id_getter,
        success_status: int,
        failed_status: int,
    ) -> tuple[int, int]:
        records = []
        failed_ids: list[int] = []
        for start in range(0, len(items), inference_batch_size):
            batch = items[start : start + inference_batch_size]
            valid_items = []
            payloads: list[bytes] = []
            for item in batch:
                try:
                    payloads.append(
                        self._normalize_image_payload(
                            read_image_bytes(item.image.origin)
                        )
                    )
                except Exception as exc:
                    # 单张图读取/解码失败只跳过该图，不能中断整批索引。
                    logger.warning(
                        "{} is unavailable id={} origin={} detail={}",
                        label,
                        item.id,
                        item.image.origin,
                        exc,
                    )
                    failed_ids.append(item.id)
                    continue
                valid_items.append(item)

            for item, vector in zip(
                valid_items, self._embed_image_payloads(payloads)
            ):
                if vector is None:
                    logger.warning(
                        "Embedding service rejected {} id={}",
                        label,
                        item.id,
                    )
                    failed_ids.append(item.id)
                    continue
                records.append(record_builder(item, [float(v) for v in vector]))

        if records:
            store.upsert_records(records)
        successful_ids = [record_id_getter(record) for record in records]
        return self._commit_statuses(
            model,
            successful_ids,
            failed_ids,
            success_status=success_status,
            failed_status=failed_status,
        )

    def _index_thumbnail_batch(
        self,
        thumbnails: Sequence[MediaThumbnail],
        inference_batch_size: int,
    ) -> tuple[int, int]:
        return self._index_image_batch(
            thumbnails,
            inference_batch_size,
            label="Image search thumbnail",
            store=self.store,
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
        )

    def _index_plot_image_batch(
        self,
        plot_images: Sequence[MoviePlotImage],
        inference_batch_size: int,
    ) -> tuple[int, int]:
        return self._index_image_batch(
            plot_images,
            inference_batch_size,
            label="Plot image",
            store=self.plot_store,
            model=MoviePlotImage,
            record_builder=lambda item, vector: PlotImageVectorRecord(
                plot_image_id=item.id,
                movie_id=item.movie_id,
                vector=vector,
            ),
            record_id_getter=lambda record: record.plot_image_id,
            success_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
            failed_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_FAILED,
        )

    @staticmethod
    def _normalize_image_payload(payload: bytes) -> bytes:
        if payload.startswith(b"\xff\xd8\xff") or (
            payload.startswith(b"RIFF") and payload[8:12] == b"WEBP"
        ):
            return payload
        from src.service.discovery.image_search_service import (
            normalize_image_search_query,
        )

        return normalize_image_search_query(payload)

    def _embed_image_payloads(
        self, payloads: list[bytes]
    ) -> list[Sequence[float] | None]:
        if not payloads:
            return []
        try:
            vectors = self.embedder.embed_images(payloads)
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
            vectors = []
            for payload in payloads:
                try:
                    item_vectors = self.embedder.embed_images([payload])
                except EmbeddingClientError as item_exc:
                    if item_exc.status_code in (413, 422):
                        vectors.append(None)
                        continue
                    raise
                if len(item_vectors) != 1:
                    raise RuntimeError("embedding service returned invalid batch size")
                vectors.append(item_vectors[0])
            return vectors
        if len(vectors) != len(payloads):
            raise RuntimeError("embedding service returned invalid batch size")
        return vectors

    @staticmethod
    def _commit_statuses(
        model,
        successful_ids: Sequence[int],
        failed_ids: Sequence[int],
        *,
        success_status: int,
        failed_status: int,
    ) -> tuple[int, int]:
        with get_database().atomic():
            successful = ImageSearchIndexService._set_status(
                model, successful_ids, success_status
            )
            failed = ImageSearchIndexService._set_status(
                model, failed_ids, failed_status
            )
        return successful, failed

    @staticmethod
    def _set_status(model, record_ids: Sequence[int], status: int) -> int:
        normalized_ids = [int(item) for item in dict.fromkeys(record_ids)]
        if not normalized_ids:
            return 0
        return int(
            model.update(image_search_index_status=status)
            .where(model.id.in_(normalized_ids))
            .execute()
        )

    def delete_media_vectors(self, media_id: int) -> None:
        self.store.delete_by_media_id(media_id)

    @classmethod
    def get_status(cls) -> StatusImageSearchResource:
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
        embedding_service = cls._probe_embedding_service()
        vector_store = cls._probe_vector_store()
        index_space = ImageSearchIndexSpaceService.get_status(
            embedding_service.space_id if embedding_service.healthy else None
        )
        return StatusImageSearchResource(
            enabled=True,
            healthy=bool(embedding_service.healthy and vector_store.healthy),
            checked_at=utc_now_for_db(),
            embedding_service=embedding_service,
            image_search_vector_store=vector_store,
            indexing=cls._indexing_status(),
            index_space=StatusImageSearchIndexSpaceSummary(
                state=index_space.state,
                indexed_space_id=index_space.indexed_space_id,
                current_space_id=index_space.current_space_id,
                is_rebuilding=cls._is_rebuilding(),
            ),
        )

    @staticmethod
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

    @staticmethod
    def _probe_vector_store() -> StatusImageSearchVectorStoreSummary:
        try:
            store = get_qdrant_thumbnail_store()
            status = store.inspect_status()
            return StatusImageSearchVectorStoreSummary(
                healthy=bool(status.get("healthy", False)),
                url=str(status.get("url", getattr(store, "url", ""))),
                collection_name=str(
                    status.get("collection_name", getattr(store, "collection_name", ""))
                ),
                exists=bool(status.get("exists", False)),
                points_count=(
                    int(status["points_count"])
                    if status.get("points_count") is not None
                    else None
                ),
                vector_size=(
                    int(status["vector_size"])
                    if status.get("vector_size") is not None
                    else None
                ),
                vector_dtype=(
                    str(status["vector_dtype"])
                    if status.get("vector_dtype") is not None
                    else None
                ),
                collection_status=(
                    str(status["collection_status"])
                    if status.get("collection_status") is not None
                    else None
                ),
                error=str(status["error"]) if status.get("error") else None,
            )
        except Exception as exc:
            return StatusImageSearchVectorStoreSummary(
                healthy=False,
                url=str(settings.qdrant.url),
                collection_name=QdrantThumbnailStore.COLLECTION_NAME,
                exists=False,
                error=str(exc),
            )

    @staticmethod
    def _indexing_status() -> StatusImageSearchIndexingSummary:
        pending = (
            MediaThumbnail.select()
            .where(
                MediaThumbnail.image_search_index_status
                == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING
            )
            .count()
        )
        failed = (
            MediaThumbnail.select()
            .where(
                MediaThumbnail.image_search_index_status
                == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED
            )
            .count()
        )
        return StatusImageSearchIndexingSummary(
            pending_thumbnails=int(pending),
            failed_thumbnails=int(failed),
        )

    @staticmethod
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


class ImageSearchResetService:
    @classmethod
    def reset(cls) -> dict[str, int]:
        from src.config.optional_services import require_image_search
        from src.service.system.task_queue_service import (
            TaskQueueConflictError,
            TaskQueueService,
        )

        require_image_search()
        try:
            task_run = TaskQueueService.enqueue(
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
