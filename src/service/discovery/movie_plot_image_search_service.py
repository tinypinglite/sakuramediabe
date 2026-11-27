from collections.abc import Sequence
from functools import lru_cache

from loguru import logger
from peewee import JOIN

from src.model import Image, Movie, MoviePlotImage
from src.schema.catalog.actors import ImageResource
from src.schema.discovery.image_search import (
    MoviePlotImageSearchResultItemResource,
    MoviePlotImageSearchSessionPageResource,
)

from .image_search_service import _BaseImageSearchService
from .qdrant_plot_image_store import (
    PlotImageVectorSearchHit,
    QdrantPlotImageStore,
    get_qdrant_plot_image_store,
)


class MoviePlotImageSearchService(_BaseImageSearchService):
    SESSION_NOT_FOUND_MESSAGE = "plot image search session not found or expired"
    PAGE_RESOURCE_CLASS = MoviePlotImageSearchSessionPageResource

    def __init__(
        self, store: QdrantPlotImageStore | None = None, embedder=None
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
def get_movie_plot_image_search_service() -> MoviePlotImageSearchService:
    return MoviePlotImageSearchService()
