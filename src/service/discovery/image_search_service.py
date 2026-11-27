"""以图搜图与以文搜图服务（媒体缩略图与影片剧情图共用会话翻页骨架）。"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Sequence
from datetime import timedelta
from functools import lru_cache
from io import BytesIO
from typing import Any

import pillow_heif
from loguru import logger
from peewee import JOIN
from PIL import Image as PillowImage
from PIL import ImageOps, UnidentifiedImageError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import register_settings_reload_hook, settings
from src.model import (
    Image,
    ImageSearchSession,
    Media,
    MediaThumbnail,
    Movie,
    MoviePlotImage,
)
from src.schema.catalog.actors import ImageResource
from src.schema.discovery import (
    ImageSearchResultItemResource,
    ImageSearchSessionPageResource,
)
from src.schema.discovery.image_search import (
    MoviePlotImageSearchResultItemResource,
    MoviePlotImageSearchSessionPageResource,
)
from src.service.discovery.embedding_client import (
    EmbeddingClientError,
    get_embedding_client,
)
from src.service.discovery.image_search_index_service import (
    IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE,
    ImageSearchIndexRebuildRequiredError,
    ImageSearchIndexSpaceService,
)
from src.service.discovery.qdrant_plot_image_store import (
    PlotImageVectorSearchHit,
    QdrantPlotImageStore,
    get_qdrant_plot_image_store,
)
from src.service.discovery.qdrant_thumbnail_store import (
    QdrantThumbnailStore,
    ThumbnailVectorSearchHit,
    get_qdrant_thumbnail_store,
)

# 让 Pillow 直接解码 iOS 相册上传的 HEIC/HEIF。
pillow_heif.register_heif_opener()


def normalize_image_search_query(image_bytes: bytes) -> bytes:
    try:
        with PillowImage.open(BytesIO(image_bytes)) as image:
            image.seek(0)
            image.load()
            normalized = ImageOps.exif_transpose(image)
            if normalized.mode not in {"RGB", "RGBA"}:
                normalized = normalized.convert(
                    "RGBA" if "transparency" in normalized.info else "RGB"
                )
            output = BytesIO()
            normalized.save(output, format="WEBP", lossless=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError("uploaded image is invalid or unsupported") from exc


class _BaseImageSearchService:
    """缩略图搜图与剧情图搜图共用的会话、游标与 Qdrant 翻页逻辑。"""

    CURSOR_VERSION = 1
    SESSION_NOT_FOUND_MESSAGE = "image search session not found or expired"
    PAGE_RESOURCE_CLASS: type = ImageSearchSessionPageResource

    def __init__(self, store: Any, embedder=None) -> None:
        self.store = store
        self.embedder = embedder or get_embedding_client()

    @staticmethod
    def _normalize_ids(ids: Sequence[int] | None) -> list[int] | None:
        if not ids:
            return None
        return [int(item) for item in dict.fromkeys(ids)]

    @classmethod
    def _encode_cursor(cls, offset: int) -> str:
        if offset < 0:
            raise ValueError("offset must be non-negative")
        raw = json.dumps(
            {"v": cls.CURSOR_VERSION, "offset": int(offset)}, separators=(",", ":")
        )
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8").rstrip("=")

    @classmethod
    def _decode_cursor(cls, cursor: str) -> int:
        if not cursor:
            raise ValueError("cursor is required")
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            payload = json.loads(
                base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8")
            )
        except Exception as exc:
            raise ValueError("invalid cursor") from exc
        if not isinstance(payload, dict) or int(payload.get("v", -1)) != cls.CURSOR_VERSION:
            raise ValueError("invalid cursor")
        offset = payload.get("offset")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("invalid cursor")
        return offset

    @staticmethod
    def _normalize_page_size(page_size: int | None) -> int:
        if page_size is None:
            return settings.image_search.default_page_size
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        if page_size > settings.image_search.max_page_size:
            raise ValueError(f"page_size must be <= {settings.image_search.max_page_size}")
        return page_size

    @classmethod
    def _purge_expired_sessions(cls) -> None:
        ImageSearchSession.delete().where(
            ImageSearchSession.expires_at <= utc_now_for_db()
        ).execute()

    @classmethod
    def _get_session_model(cls, session_id: str) -> ImageSearchSession:
        cls._purge_expired_sessions()
        session = ImageSearchSession.get_or_none(
            ImageSearchSession.session_id == session_id
        )
        if session is None:
            raise LookupError(cls.SESSION_NOT_FOUND_MESSAGE)
        return session

    def _ensure_searchable_index(self) -> None:
        try:
            space = self.embedder.describe()
        except EmbeddingClientError as exc:
            raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
        try:
            ImageSearchIndexSpaceService.ensure_search_ready(space.space_id)
        except ImageSearchIndexRebuildRequiredError as exc:
            raise ApiError(
                409,
                IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE,
                "Image search index must be rebuilt for the current embedding space",
                exc.details,
            ) from exc

    def _create_session(
        self,
        *,
        vector: Sequence[float],
        page_size: int | None,
        movie_ids: Sequence[int] | None,
        exclude_movie_ids: Sequence[int] | None,
        score_threshold: float | None,
    ):
        self._purge_expired_sessions()
        now = utc_now_for_db()
        session = ImageSearchSession.create(
            session_id=uuid.uuid4().hex,
            status="ready",
            page_size=self._normalize_page_size(page_size),
            query_vector=[float(item) for item in vector],
            movie_ids=self._normalize_ids(movie_ids),
            exclude_movie_ids=self._normalize_ids(exclude_movie_ids),
            score_threshold=(
                float(score_threshold) if score_threshold is not None else None
            ),
            expires_at=now + timedelta(seconds=settings.image_search.session_ttl_seconds),
            created_at=now,
            updated_at=now,
        )
        return self._search_page(session, offset=0)

    def create_session_and_first_page(
        self,
        image_bytes: bytes,
        page_size: int | None = None,
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
        score_threshold: float | None = None,
    ):
        if not image_bytes:
            raise ValueError("image file is empty")
        normalized_page_size = self._normalize_page_size(page_size)
        if score_threshold is not None and not 0 <= float(score_threshold) <= 1:
            raise ValueError("score_threshold must be between 0 and 1")

        self._ensure_searchable_index()
        try:
            vector = self.embedder.embed_images([image_bytes])[0]
        except EmbeddingClientError as exc:
            # 远端推理不可用时直接中止建会话，避免写入无法使用的查询会话。
            raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
        return self._create_session(
            vector=vector,
            page_size=normalized_page_size,
            movie_ids=movie_ids,
            exclude_movie_ids=exclude_movie_ids,
            score_threshold=score_threshold,
        )

    def create_text_session_and_first_page(
        self,
        text: str,
        page_size: int | None = None,
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
        score_threshold: float | None = None,
    ):
        if score_threshold is not None and not 0 <= float(score_threshold) <= 1:
            raise ValueError("score_threshold must be between 0 and 1")
        normalized_page_size = self._normalize_page_size(page_size)
        self._ensure_searchable_index()
        try:
            vector = self.embedder.embed_texts([text])[0]
        except EmbeddingClientError as exc:
            raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
        return self._create_session(
            vector=vector,
            page_size=normalized_page_size,
            movie_ids=movie_ids,
            exclude_movie_ids=exclude_movie_ids,
            score_threshold=score_threshold,
        )

    def list_results(self, session_id: str, cursor: str | None = None):
        self._ensure_searchable_index()
        session = self._get_session_model(session_id)
        offset = 0 if cursor is None else self._decode_cursor(cursor)
        return self._search_page(session, offset=offset)

    def _hit_record_id(self, hit: Any) -> int:
        raise NotImplementedError

    def _load_records(self, record_ids: Sequence[int]) -> dict[int, Any]:
        raise NotImplementedError

    def _build_item(self, hit: Any, record: Any, score_threshold: float | None):
        raise NotImplementedError

    def _search_page(self, session: ImageSearchSession, offset: int):
        page_items: list[Any] = []
        next_cursor = None
        batch_size = max(session.page_size, settings.image_search.search_scan_batch_size)
        raw_offset = int(offset)

        while len(page_items) < session.page_size:
            hits = self.store.search(
                session.query_vector or [],
                batch_size,
                raw_offset,
                session.movie_ids,
                session.exclude_movie_ids,
            )
            if not hits:
                break

            records_by_id = self._load_records([self._hit_record_id(hit) for hit in hits])
            for index, hit in enumerate(hits, start=1):
                raw_offset += 1
                item = self._build_item(
                    hit,
                    records_by_id.get(self._hit_record_id(hit)),
                    session.score_threshold,
                )
                if item is None:
                    continue
                page_items.append(item)
                if len(page_items) >= session.page_size:
                    has_more = index < len(hits)
                    if not has_more and len(hits) >= batch_size:
                        has_more = bool(
                            self.store.search(
                                session.query_vector or [],
                                1,
                                raw_offset,
                                session.movie_ids,
                                session.exclude_movie_ids,
                            )
                        )
                    if has_more:
                        next_cursor = self._encode_cursor(raw_offset)
                    break

            if len(page_items) >= session.page_size or len(hits) < batch_size:
                break

        session.next_cursor = next_cursor
        session.updated_at = utc_now_for_db()
        session.save(only=[ImageSearchSession.next_cursor, ImageSearchSession.updated_at])
        return self.PAGE_RESOURCE_CLASS(
            session_id=session.session_id,
            status=session.status,
            page_size=session.page_size,
            next_cursor=next_cursor,
            expires_at=session.expires_at,
            items=page_items,
        )


class ImageSearchService(_BaseImageSearchService):
    SESSION_NOT_FOUND_MESSAGE = "image search session not found or expired"
    PAGE_RESOURCE_CLASS = ImageSearchSessionPageResource

    def __init__(
        self,
        store: QdrantThumbnailStore | None = None,
        embedder=None,
    ) -> None:
        super().__init__(store or get_qdrant_thumbnail_store(), embedder=embedder)

    @staticmethod
    def _hit_record_id(hit: ThumbnailVectorSearchHit) -> int:
        return hit.thumbnail_id

    def _load_records(self, record_ids: Sequence[int]) -> dict[int, MediaThumbnail]:
        return self._get_thumbnails_by_ids(record_ids)

    @staticmethod
    def _build_item(
        hit: ThumbnailVectorSearchHit,
        thumbnail: MediaThumbnail | None,
        score_threshold: float | None,
    ) -> ImageSearchResultItemResource | None:
        if score_threshold is not None and hit.score < float(score_threshold):
            return None
        if thumbnail is None:
            logger.warning("Image search hit thumbnail not found thumbnail_id={}", hit.thumbnail_id)
            return None
        media = thumbnail.media
        movie = media.movie
        if not media.valid:
            return None
        return ImageSearchResultItemResource(
            thumbnail_id=thumbnail.id,
            media_id=media.id,
            movie_id=movie.id,
            movie_number=movie.movie_number,
            offset_seconds=thumbnail.offset,
            score=hit.score,
            image=ImageResource.from_attributes_model(thumbnail.image),
        )

    @staticmethod
    def _get_thumbnails_by_ids(thumbnail_ids: Sequence[int]) -> dict[int, MediaThumbnail]:
        if not thumbnail_ids:
            return {}
        unique_ids = [int(item) for item in dict.fromkeys(thumbnail_ids)]
        query = (
            MediaThumbnail.select(MediaThumbnail, Image, Media, Movie)
            .join(Image)
            .switch(MediaThumbnail)
            .join(Media)
            .join(Movie, JOIN.INNER, on=(Media.movie == Movie.movie_number))
            # 对齐 moment 版：只检索有效 media，避免失效影片缩略图命中图搜
            .where(
                MediaThumbnail.id.in_(unique_ids),
                Media.valid == True,
                Movie.is_blacklisted == False,
            )
        )
        return {int(thumbnail.id): thumbnail for thumbnail in query}


class MoviePlotImageSearchService(_BaseImageSearchService):
    SESSION_NOT_FOUND_MESSAGE = "plot image search session not found or expired"
    PAGE_RESOURCE_CLASS = MoviePlotImageSearchSessionPageResource

    def __init__(
        self,
        store: QdrantPlotImageStore | None = None,
        embedder=None,
    ) -> None:
        super().__init__(store or get_qdrant_plot_image_store(), embedder=embedder)

    @staticmethod
    def _hit_record_id(hit: PlotImageVectorSearchHit) -> int:
        return hit.plot_image_id

    def _load_records(self, record_ids: Sequence[int]) -> dict[int, MoviePlotImage]:
        return self._get_links(record_ids)

    @staticmethod
    def _get_links(plot_image_ids: Sequence[int]) -> dict[int, MoviePlotImage]:
        if not plot_image_ids:
            return {}
        query = (
            MoviePlotImage.select(MoviePlotImage, Image, Movie)
            .join(Image)
            .switch(MoviePlotImage)
            .join(Movie, JOIN.INNER)
            .where(
                MoviePlotImage.id.in_(
                    [int(item) for item in dict.fromkeys(plot_image_ids)]
                ),
                Movie.is_blacklisted == False,
            )
        )
        return {link.id: link for link in query}

    @staticmethod
    def _build_item(
        hit: PlotImageVectorSearchHit,
        link: MoviePlotImage | None,
        score_threshold: float | None,
    ) -> MoviePlotImageSearchResultItemResource | None:
        if score_threshold is not None and hit.score < float(score_threshold):
            return None
        if link is None:
            logger.warning(
                "Plot image search hit not found plot_image_id={}", hit.plot_image_id
            )
            return None
        return MoviePlotImageSearchResultItemResource(
            plot_image_id=link.id,
            movie_id=link.movie_id,
            movie_number=link.movie.movie_number,
            score=hit.score,
            image=ImageResource.from_attributes_model(link.image),
        )


@lru_cache(maxsize=1)
def get_image_search_service() -> ImageSearchService:
    return ImageSearchService()


@lru_cache(maxsize=1)
def get_movie_plot_image_search_service() -> MoviePlotImageSearchService:
    return MoviePlotImageSearchService()


register_settings_reload_hook(get_image_search_service.cache_clear)
register_settings_reload_hook(get_movie_plot_image_search_service.cache_clear)
