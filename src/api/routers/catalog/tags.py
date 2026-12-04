
from fastapi import APIRouter, Depends, Query

from src.api.routers._utils import (
    parse_csv_positive_ints,
    parse_optional_exact_text,
)
from src.api.routers.deps import db_deps, get_current_user
from src.schema.catalog.movies import (
    MovieCollectionType,
    MovieListItemResource,
    MovieListStatus,
    TagListItemResource,
)
from src.schema.common.pagination import PageResponse
from src.service.catalog import tag_service

router = APIRouter(
    prefix="/tags",
    tags=["tags"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("", response_model=list[TagListItemResource], response_model_by_alias=False)
def list_tags(
    query: str | None = Query(default=None),
    sort: str | None = Query(default=None),
):
    return tag_service.list_tags(query=query, sort=sort)


@router.get("/{tag_id}", response_model=TagListItemResource, response_model_by_alias=False)
def get_tag(tag_id: int):
    return tag_service.get_tag(tag_id)


@router.get("/{tag_id}/movies", response_model=PageResponse[MovieListItemResource])
def list_tag_movies(
    tag_id: int,
    year: str | None = Query(default=None),
    status: MovieListStatus = MovieListStatus.ALL,
    collection_type: MovieCollectionType = MovieCollectionType.ALL,
    sort: str | None = Query(default=None),
    director_name: str | None = Query(default=None),
    maker_name: str | None = Query(default=None),
    heat_min: int | None = Query(default=None, ge=0),
    heat_max: int | None = Query(default=None, ge=0),
    cover_appeal_min: float | None = Query(default=None, ge=0, le=100),
    cover_appeal_max: float | None = Query(default=None, ge=0, le=100),
    media_appeal_min: float | None = Query(default=None, ge=0, le=100),
    media_appeal_max: float | None = Query(default=None, ge=0, le=100),
    page: int = 1,
    page_size: int = 20,
):
    return tag_service.list_tag_movies(
        tag_id=tag_id,
        years=parse_csv_positive_ints(year, "year", error_code="invalid_movie_filter"),
        status=status,
        collection_type=collection_type,
        sort=sort,
        director_name=parse_optional_exact_text(
            director_name, "director_name", error_code="invalid_movie_filter"
        ),
        maker_name=parse_optional_exact_text(
            maker_name, "maker_name", error_code="invalid_movie_filter"
        ),
        heat_min=heat_min,
        heat_max=heat_max,
        cover_appeal_min=cover_appeal_min,
        cover_appeal_max=cover_appeal_max,
        media_appeal_min=media_appeal_min,
        media_appeal_max=media_appeal_max,
        page=page,
        page_size=page_size,
    )
