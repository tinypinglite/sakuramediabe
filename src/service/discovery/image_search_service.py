"""以图搜图与以文搜图服务（媒体缩略图、剧情图与封面图共用会话翻页逻辑）。"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from io import BytesIO
from typing import Any

import pillow_heif
from loguru import logger
from peewee import JOIN
from PIL import Image as PillowImage
from PIL import ImageOps, UnidentifiedImageError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.i18n import translate
from src.model import (
    Image,
    ImageSearchIndexState,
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
    MovieCoverImageSearchResultItemResource,
    MovieCoverImageSearchSessionPageResource,
    MoviePlotImageSearchResultItemResource,
    MoviePlotImageSearchSessionPageResource,
)
from src.service import helpers
from src.service.discovery.embedding_client import (
    EmbeddingClientError,
    get_embedding_client,
)
from src.service.discovery.image_search_index_service import (
    IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE,
    ImageSearchIndexRebuildRequiredError,
    ensure_search_ready,
)
from src.service.discovery.qdrant_base import QdrantStoreError
from src.service.discovery.qdrant_cover_image_store import (
    CoverImageVectorSearchHit,
    get_qdrant_cover_image_store,
)
from src.service.discovery.qdrant_plot_image_store import (
    PlotImageVectorSearchHit,
    get_qdrant_plot_image_store,
)
from src.service.discovery.qdrant_thumbnail_store import (
    ThumbnailVectorSearchHit,
    get_qdrant_thumbnail_store,
)

# 让 Pillow 直接解码 iOS 相册上传的 HEIC/HEIF。
pillow_heif.register_heif_opener()

_CURSOR_VERSION = 1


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


@dataclass(frozen=True, slots=True)
class _SearchTargetSpec:
    session_not_found_message: str
    page_resource_cls: type
    hit_record_id: Callable[[Any], int]
    load_records: Callable[[Sequence[int]], dict[int, Any]]
    build_item: Callable[[Any, Any, float | None], Any]


def _build_thumbnail_item(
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
    return ImageSearchResultItemResource(
        thumbnail_id=thumbnail.id,
        media_id=media.id,
        movie_id=movie.id,
        movie_number=movie.movie_number,
        offset_seconds=thumbnail.offset,
        score=hit.score,
        image=ImageResource.from_attributes_model(thumbnail.image),
    )


def _get_plot_image_links(plot_image_ids: Sequence[int]) -> dict[int, MoviePlotImage]:
    if not plot_image_ids:
        return {}
    query = (
        MoviePlotImage.select(MoviePlotImage, Image, Movie)
        .join(Image)
        .switch(MoviePlotImage)
        .join(Movie, JOIN.INNER)
        .where(
            MoviePlotImage.id.in_([int(item) for item in dict.fromkeys(plot_image_ids)]),
            Movie.is_blacklisted == False,
        )
    )
    return {link.id: link for link in query}


def _build_plot_image_item(
    hit: PlotImageVectorSearchHit,
    link: MoviePlotImage | None,
    score_threshold: float | None,
) -> MoviePlotImageSearchResultItemResource | None:
    if score_threshold is not None and hit.score < float(score_threshold):
        return None
    if link is None:
        logger.warning("Plot image search hit not found plot_image_id={}", hit.plot_image_id)
        return None
    return MoviePlotImageSearchResultItemResource(
        plot_image_id=link.id,
        movie_id=link.movie_id,
        movie_number=link.movie.movie_number,
        score=hit.score,
        image=ImageResource.from_attributes_model(link.image),
    )


def _get_cover_movies(movie_ids: Sequence[int]) -> dict[int, Movie]:
    if not movie_ids:
        return {}
    query = (
        Movie.select(Movie, Image)
        .join(Image, JOIN.INNER, on=(Movie.cover_image == Image.id))
        .where(
            Movie.id.in_([int(item) for item in dict.fromkeys(movie_ids)]),
            Movie.cover_image.is_null(False),
            Movie.is_blacklisted == False,
        )
    )
    return {movie.id: movie for movie in query}


def _build_cover_image_item(
    hit: CoverImageVectorSearchHit,
    movie: Movie | None,
    score_threshold: float | None,
) -> MovieCoverImageSearchResultItemResource | None:
    if score_threshold is not None and hit.score < float(score_threshold):
        return None
    if movie is None or movie.cover_image is None:
        logger.warning("Cover image search hit not found movie_id={}", hit.movie_id)
        return None
    return MovieCoverImageSearchResultItemResource(
        movie_id=movie.id,
        movie_number=movie.movie_number,
        score=hit.score,
        image=ImageResource.from_attributes_model(movie.cover_image),
    )


_THUMBNAIL_SPEC = _SearchTargetSpec(
    session_not_found_message="image search session not found or expired",
    page_resource_cls=ImageSearchSessionPageResource,
    hit_record_id=lambda hit: hit.thumbnail_id,
    load_records=helpers.load_valid_thumbnails_by_ids,
    build_item=_build_thumbnail_item,
)

_PLOT_IMAGE_SPEC = _SearchTargetSpec(
    session_not_found_message="plot image search session not found or expired",
    page_resource_cls=MoviePlotImageSearchSessionPageResource,
    hit_record_id=lambda hit: hit.plot_image_id,
    load_records=_get_plot_image_links,
    build_item=_build_plot_image_item,
)

_COVER_IMAGE_SPEC = _SearchTargetSpec(
    session_not_found_message="cover image search session not found or expired",
    page_resource_cls=MovieCoverImageSearchSessionPageResource,
    hit_record_id=lambda hit: hit.movie_id,
    load_records=_get_cover_movies,
    build_item=_build_cover_image_item,
)


def _normalize_ids(ids: Sequence[int] | None) -> list[int] | None:
    return [int(item) for item in dict.fromkeys(ids)] if ids else None


def _encode_cursor(offset: int) -> str:
    if offset < 0:
        raise ValueError("offset must be non-negative")
    raw = json.dumps({"v": _CURSOR_VERSION, "offset": int(offset)}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("utf-8").rstrip("=")


def _decode_cursor(cursor: str) -> int:
    if not cursor:
        raise ValueError("cursor is required")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid cursor") from exc
    if not isinstance(payload, dict) or int(payload.get("v", -1)) != _CURSOR_VERSION:
        raise ValueError("invalid cursor")
    offset = payload.get("offset")
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("invalid cursor")
    return offset


def _normalize_page_size(page_size: int | None) -> int:
    if page_size is None:
        return settings.image_search.default_page_size
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    if page_size > settings.image_search.max_page_size:
        raise ValueError(f"page_size must be <= {settings.image_search.max_page_size}")
    return page_size


def _purge_expired_sessions() -> None:
    ImageSearchSession.delete().where(
        ImageSearchSession.expires_at <= utc_now_for_db()
    ).execute()


class ImageSearchService:
    """图搜会话创建、游标编码与 Qdrant 分页检索（支持缩略图与剧情图）。"""

    def __init__(self, spec: _SearchTargetSpec, *, store: Any, embedder=None) -> None:
        self._spec = spec
        self.store = store
        self.embedder = embedder or get_embedding_client()

    def _ensure_searchable_index(self) -> None:
        try:
            space = self.embedder.describe()
        except EmbeddingClientError as exc:
            raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
        try:
            ensure_search_ready(space.space_id)
        except ImageSearchIndexRebuildRequiredError as exc:
            raise ApiError(
                409,
                IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE,
                "Image search index must be rebuilt for the current embedding space",
                exc.details,
            ) from exc

    def _create_session_from_embed(
        self,
        embed_fn: Callable[[], Sequence[float]],
        *,
        page_size: int | None,
        movie_ids: Sequence[int] | None,
        exclude_movie_ids: Sequence[int] | None,
        score_threshold: float | None,
    ):
        normalized_page_size = _normalize_page_size(page_size)
        if score_threshold is not None and not 0 <= float(score_threshold) <= 1:
            raise ValueError("score_threshold must be between 0 and 1")
        self._ensure_searchable_index()
        try:
            # 远端推理不可用时直接中止建会话，避免写入无法使用的查询会话。
            vector = embed_fn()
        except EmbeddingClientError as exc:
            raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
        _purge_expired_sessions()
        now = utc_now_for_db()
        session = ImageSearchSession.create(
            session_id=uuid.uuid4().hex,
            status="ready",
            page_size=normalized_page_size,
            query_vector=[float(item) for item in vector],
            movie_ids=_normalize_ids(movie_ids),
            exclude_movie_ids=_normalize_ids(exclude_movie_ids),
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
        return self._create_session_from_embed(
            lambda: self.embedder.embed_images([image_bytes])[0],
            page_size=page_size,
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
        return self._create_session_from_embed(
            lambda: self.embedder.embed_texts([text])[0],
            page_size=page_size,
            movie_ids=movie_ids,
            exclude_movie_ids=exclude_movie_ids,
            score_threshold=score_threshold,
        )

    def list_results(self, session_id: str, cursor: str | None = None):
        self._ensure_searchable_index()
        _purge_expired_sessions()
        session = ImageSearchSession.get_or_none(
            ImageSearchSession.session_id == session_id
        )
        if session is None:
            raise LookupError(self._spec.session_not_found_message)
        offset = 0 if cursor is None else _decode_cursor(cursor)
        return self._search_page(session, offset=offset)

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

            records_by_id = self._spec.load_records(
                [self._spec.hit_record_id(hit) for hit in hits]
            )
            for index, hit in enumerate(hits, start=1):
                raw_offset += 1
                item = self._spec.build_item(
                    hit,
                    records_by_id.get(self._spec.hit_record_id(hit)),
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
                        next_cursor = _encode_cursor(raw_offset)
                    break

            if len(page_items) >= session.page_size or len(hits) < batch_size:
                break

        session.next_cursor = next_cursor
        session.updated_at = utc_now_for_db()
        session.save(only=[ImageSearchSession.next_cursor, ImageSearchSession.updated_at])
        return self._spec.page_resource_cls(
            session_id=session.session_id,
            status=session.status,
            page_size=session.page_size,
            next_cursor=next_cursor,
            expires_at=session.expires_at,
            items=page_items,
        )


def get_image_search_service(
    *, store=None, embedder=None
) -> ImageSearchService:
    return ImageSearchService(
        _THUMBNAIL_SPEC,
        store=store or get_qdrant_thumbnail_store(),
        embedder=embedder,
    )


def get_movie_plot_image_search_service(
    *, store=None, embedder=None
) -> ImageSearchService:
    return ImageSearchService(
        _PLOT_IMAGE_SPEC,
        store=store or get_qdrant_plot_image_store(),
        embedder=embedder,
    )


def get_movie_cover_image_search_service(
    *, store=None, embedder=None
) -> ImageSearchService:
    return ImageSearchService(
        _COVER_IMAGE_SPEC,
        store=store or get_qdrant_cover_image_store(),
        embedder=embedder,
    )


def find_plot_similar_thumbnails(*, media_id: int, image_id: int, limit: int = 8) -> list[ImageSearchResultItemResource]:
    """复用 Qdrant 中已索引的剧照向量，在指定媒体缩略图中召回前 N 个相似画面（20 秒去扎堆）。"""
    media = helpers.require_by_id(Media, media_id, "media", error_message="媒体不存在")
    movie = Movie.get_or_none(Movie.movie_number == media.movie_number) if media.movie_number else None
    if movie is None:
        raise ApiError(422, "media_movie_required", translate("errors.media_movie_required"), {"media_id": media.id})
    plot = helpers.require_record(
        MoviePlotImage, MoviePlotImage.movie == movie, MoviePlotImage.image == image_id,
        error_code="plot_image_not_found", error_message=translate("errors.plot_image_not_found"),
    )
    state = ImageSearchIndexState.get_or_none(ImageSearchIndexState.id == 1)
    if not media.valid or plot.image_search_index_status != MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS or not (state and (state.indexed_space_id or "").strip()):
        return []
    try:
        vector = get_qdrant_plot_image_store().retrieve_vectors([plot.id], raise_on_error=True).get(plot.id)
        if not vector:
            return []
        store, batch, offset, results = get_qdrant_thumbnail_store(), max(limit * 4, 40), 0, []
        while len(results) < limit and offset < max(limit * 30, 300):
            hits = store.search(vector, limit=batch, offset=offset, media_ids=[media.id], raise_on_error=True)
            offset += len(hits)
            thumbs = helpers.load_valid_thumbnails_by_ids([h.thumbnail_id for h in hits])
            for hit in hits:
                thumb = thumbs.get(hit.thumbnail_id)
                if thumb is None or thumb.media_id != media.id or any(abs(thumb.offset - r.offset_seconds) < 20 for r in results):
                    continue
                results.append(_build_thumbnail_item(hit, thumb, None))
                if len(results) >= limit:
                    break
            if len(hits) < batch:
                break
        return results
    except QdrantStoreError as exc:
        raise ApiError(503, "image_search_store_unavailable", translate("errors.image_search_store_unavailable")) from exc
