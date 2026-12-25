"""媒体缩略图向量 Qdrant 存储。"""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from pydantic import BaseModel

from src.config.config import register_settings_reload_hook

from .qdrant_base import (
    QdrantDenseVectorStore,
    normalize_cosine_score,
    prepare_vector,
    qdrant_models,
)


class ThumbnailVectorRecord(BaseModel):
    thumbnail_id: int
    media_id: int
    movie_id: int
    offset_seconds: int
    vector: list[float]


class ThumbnailVectorSearchHit(BaseModel):
    thumbnail_id: int
    media_id: int
    movie_id: int
    offset_seconds: int
    score: float


class QdrantThumbnailStore(QdrantDenseVectorStore):
    # v0.5.3 的同名集合保存 JoyTag 向量；换名可避免把旧向量误当成 SigLIP2 数据复用。
    COLLECTION_NAME = "media_thumbnail_vectors_siglip2_v1"
    PAYLOAD_INDEX_FIELDS = ("movie_id", "media_id")

    def upsert_records(self, records: Sequence[ThumbnailVectorRecord]) -> None:
        if not records:
            return
        models = qdrant_models()
        points = [
            models.PointStruct(
                id=int(item.thumbnail_id),
                vector=prepare_vector(item.vector),
                payload={
                    "media_id": int(item.media_id),
                    "movie_id": int(item.movie_id),
                    "offset_seconds": int(item.offset_seconds),
                },
            )
            for item in records
        ]
        self._conn.upsert_points(points, collection_name=self.collection_name)

    def delete_by_thumbnail_ids(self, thumbnail_ids: Sequence[int]) -> None:
        self.delete_by_ids(thumbnail_ids)

    def delete_by_media_id(self, media_id: int) -> None:
        if not self._has_collection():
            return
        models = qdrant_models()
        self._conn.get_client().delete(
            collection_name=self.collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="media_id",
                            match=models.MatchValue(value=int(media_id)),
                        )
                    ]
                )
            ),
            wait=True,
        )

    def search(
        self, query_vector: Sequence[float], limit: int = 20, offset: int = 0,
        movie_ids: Sequence[int] | None = None, exclude_movie_ids: Sequence[int] | None = None,
        *, media_ids: Sequence[int] | None = None, raise_on_error: bool = False,
    ) -> list[ThumbnailVectorSearchHit]:
        extra_must = None
        if media_ids:
            models = qdrant_models()
            extra_must = [models.FieldCondition(key="media_id", match=models.MatchAny(any=[int(i) for i in dict.fromkeys(media_ids)]))]
        return super().search(query_vector, limit, offset, movie_ids, exclude_movie_ids, extra_must=extra_must, raise_on_error=raise_on_error)

    def _parse_hit(self, point: Any) -> ThumbnailVectorSearchHit:
        payload = point.payload or {}
        return ThumbnailVectorSearchHit(
            thumbnail_id=int(point.id),
            media_id=int(payload["media_id"]),
            movie_id=int(payload["movie_id"]),
            offset_seconds=int(payload["offset_seconds"]),
            score=normalize_cosine_score(point.score),
        )


@lru_cache(maxsize=1)
def get_qdrant_thumbnail_store() -> QdrantThumbnailStore:
    return QdrantThumbnailStore()


register_settings_reload_hook(get_qdrant_thumbnail_store.cache_clear)
