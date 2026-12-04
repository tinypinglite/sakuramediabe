"""影片封面图向量 Qdrant 存储。"""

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


class CoverImageVectorRecord(BaseModel):
    movie_id: int
    vector: list[float]


class CoverImageVectorSearchHit(BaseModel):
    movie_id: int
    score: float


class QdrantCoverImageStore(QdrantDenseVectorStore):
    COLLECTION_NAME = "movie_cover_image_vectors_siglip2_v1"
    PAYLOAD_INDEX_FIELDS = ("movie_id",)

    def upsert_records(self, records: Sequence[CoverImageVectorRecord]) -> None:
        if not records:
            return
        models = qdrant_models()
        points = [
            models.PointStruct(
                id=int(item.movie_id),
                vector=prepare_vector(item.vector),
                payload={"movie_id": int(item.movie_id)},
            )
            for item in records
        ]
        self._conn.upsert_points(points, collection_name=self.collection_name)

    def delete_by_movie_ids(self, movie_ids: Sequence[int]) -> None:
        self.delete_by_ids(movie_ids)

    def _parse_hit(self, point: Any) -> CoverImageVectorSearchHit:
        payload = point.payload or {}
        movie_id = payload.get("movie_id", point.id)
        return CoverImageVectorSearchHit(
            movie_id=int(movie_id),
            score=normalize_cosine_score(point.score),
        )


@lru_cache(maxsize=1)
def get_qdrant_cover_image_store() -> QdrantCoverImageStore:
    return QdrantCoverImageStore()


register_settings_reload_hook(get_qdrant_cover_image_store.cache_clear)
