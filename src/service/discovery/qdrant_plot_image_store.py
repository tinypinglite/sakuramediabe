"""影片剧情图向量 Qdrant 存储。"""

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


class PlotImageVectorRecord(BaseModel):
    plot_image_id: int
    movie_id: int
    vector: list[float]


class PlotImageVectorSearchHit(BaseModel):
    plot_image_id: int
    movie_id: int
    score: float


class QdrantPlotImageStore(QdrantDenseVectorStore):
    COLLECTION_NAME = "movie_plot_image_vectors_siglip2_v1"
    PAYLOAD_INDEX_FIELDS = ("movie_id",)

    def upsert_records(self, records: Sequence[PlotImageVectorRecord]) -> None:
        if not records:
            return
        models = qdrant_models()
        points = [
            models.PointStruct(
                id=int(item.plot_image_id),
                vector=prepare_vector(item.vector),
                payload={"movie_id": int(item.movie_id)},
            )
            for item in records
        ]
        self._conn.upsert_points(points, collection_name=self.collection_name)

    def delete_by_plot_image_ids(self, plot_image_ids: Sequence[int]) -> None:
        self.delete_by_ids(plot_image_ids)

    def _parse_hit(self, point: Any) -> PlotImageVectorSearchHit:
        payload = point.payload or {}
        return PlotImageVectorSearchHit(
            plot_image_id=int(point.id),
            movie_id=int(payload["movie_id"]),
            score=normalize_cosine_score(point.score),
        )


@lru_cache(maxsize=1)
def get_qdrant_plot_image_store() -> QdrantPlotImageStore:
    return QdrantPlotImageStore()


register_settings_reload_hook(get_qdrant_plot_image_store.cache_clear)
