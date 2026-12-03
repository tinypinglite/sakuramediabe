from typing import Literal

from pydantic import BaseModel, Field

from src.schema.catalog.movies import MovieListItemResource

RoamScope = Literal["all", "playable"]


class RoamRequest(BaseModel):
    scope: RoamScope = "all"
    limit: int = Field(default=24, ge=6, le=48)
    seed: int | None = None
    exclude_movie_ids: list[int] = Field(default_factory=list, max_length=1000)


class RoamMovieItemResource(MovieListItemResource):
    source_type: str


class RoamResponseResource(BaseModel):
    seed: int
    scope: RoamScope
    items: list[RoamMovieItemResource]
    has_more: bool
