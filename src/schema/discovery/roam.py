from typing import Literal

from pydantic import BaseModel, Field

from src.schema.catalog.movies import MovieListItemResource

RoamScope = Literal["all", "playable"]


class RoamRequest(BaseModel):
    scope: RoamScope = "all"
    exclude_watched: bool = True
    prefer_new_faces: bool = True
    shelf_count: int = Field(default=5, ge=1, le=8)
    items_per_shelf: int = Field(default=12, ge=4, le=24)
    seed: int | None = None
    exclude_movie_ids: list[int] = Field(default_factory=list, max_length=1000)
    exclude_shelf_keys: list[str] = Field(default_factory=list, max_length=100)


class RoamShelfRefreshRequest(BaseModel):
    shelf_type: str
    shelf_key: str | None = None
    change_anchor: bool = False
    scope: RoamScope = "all"
    exclude_watched: bool = True
    prefer_new_faces: bool = True
    items_per_shelf: int = Field(default=12, ge=4, le=24)
    seed: int | None = None
    exclude_movie_ids: list[int] = Field(default_factory=list, max_length=1000)


class RoamShelfResource(BaseModel):
    shelf_key: str
    shelf_type: str
    title: str
    subtitle: str
    anchor_type: str | None = None
    anchor_id: int | None = None
    anchor_label: str | None = None
    items: list[MovieListItemResource]


class RoamResponseResource(BaseModel):
    seed: int
    scope: RoamScope
    exclude_watched: bool
    prefer_new_faces: bool
    shelves: list[RoamShelfResource]
