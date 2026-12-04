from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    UploadFile,
)

from src.api.routers._utils import parse_csv_positive_ints
from src.api.routers.deps import db_deps, get_current_user
from src.config.optional_services import require_image_search
from src.schema.discovery import (
    ImageSearchSessionPageResource,
    MovieCoverImageSearchSessionPageResource,
    MoviePlotImageSearchSessionPageResource,
)
from src.service.discovery import (
    get_image_search_service,
    get_movie_cover_image_search_service,
    get_movie_plot_image_search_service,
    normalize_image_search_query,
)

router = APIRouter(
    prefix="/image-search",
    tags=["image-search"],
    dependencies=[Depends(db_deps), Depends(get_current_user), Depends(require_image_search)],
)


async def _read_image_search_query(file: UploadFile) -> bytes:
    image_bytes = await file.read()
    if not image_bytes:
        raise ValueError("Uploaded file is empty")
    return normalize_image_search_query(image_bytes)


def _search_filter_kwargs(
    page_size: int | None,
    movie_ids: str | None,
    exclude_movie_ids: str | None,
    score_threshold: float | None,
) -> dict:
    return {
        "page_size": page_size,
        "movie_ids": parse_csv_positive_ints(
            movie_ids, "movie_ids", error_code="invalid_image_search_filter"
        ),
        "exclude_movie_ids": parse_csv_positive_ints(
            exclude_movie_ids,
            "exclude_movie_ids",
            error_code="invalid_image_search_filter",
        ),
        "score_threshold": score_threshold,
    }


async def _run_image_session(
    service, file: UploadFile, page_size, movie_ids, exclude_movie_ids, score_threshold
):
    try:
        image_bytes = await _read_image_search_query(file)
        return service.create_session_and_first_page(
            image_bytes=image_bytes,
            **_search_filter_kwargs(page_size, movie_ids, exclude_movie_ids, score_threshold),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _run_text_session(
    service, text: str, page_size, movie_ids, exclude_movie_ids, score_threshold
):
    try:
        return service.create_text_session_and_first_page(
            text=text,
            **_search_filter_kwargs(page_size, movie_ids, exclude_movie_ids, score_threshold),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _list_session_results(service, session_id: str, cursor: str | None):
    try:
        return service.list_results(session_id, cursor=cursor)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/sessions", response_model=ImageSearchSessionPageResource)
async def create_image_search_session(
    file: Annotated[UploadFile, File(...)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return await _run_image_session(
        get_image_search_service(), file, page_size, movie_ids, exclude_movie_ids, score_threshold
    )


@router.get("/sessions/{session_id}/results", response_model=ImageSearchSessionPageResource)
def get_image_search_results(
    session_id: Annotated[str, Path(min_length=1)],
    cursor: Annotated[str | None, Query(min_length=1)] = None,
):
    return _list_session_results(get_image_search_service(), session_id, cursor)


@router.post("/text-sessions", response_model=ImageSearchSessionPageResource)
def create_text_image_search_session(
    text: Annotated[str, Form(min_length=1)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return _run_text_session(
        get_image_search_service(), text, page_size, movie_ids, exclude_movie_ids, score_threshold
    )


@router.post("/plot-sessions", response_model=MoviePlotImageSearchSessionPageResource)
async def create_plot_image_search_session(
    file: Annotated[UploadFile, File(...)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return await _run_image_session(
        get_movie_plot_image_search_service(),
        file, page_size, movie_ids, exclude_movie_ids, score_threshold,
    )


@router.get(
    "/plot-sessions/{session_id}/results",
    response_model=MoviePlotImageSearchSessionPageResource,
)
def get_plot_image_search_results(
    session_id: Annotated[str, Path(min_length=1)],
    cursor: Annotated[str | None, Query(min_length=1)] = None,
):
    return _list_session_results(get_movie_plot_image_search_service(), session_id, cursor)


@router.post("/plot-text-sessions", response_model=MoviePlotImageSearchSessionPageResource)
def create_plot_text_search_session(
    text: Annotated[str, Form(min_length=1)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return _run_text_session(
        get_movie_plot_image_search_service(),
        text, page_size, movie_ids, exclude_movie_ids, score_threshold,
    )


@router.post("/cover-sessions", response_model=MovieCoverImageSearchSessionPageResource)
async def create_cover_image_search_session(
    file: Annotated[UploadFile, File(...)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return await _run_image_session(
        get_movie_cover_image_search_service(),
        file, page_size, movie_ids, exclude_movie_ids, score_threshold,
    )


@router.get(
    "/cover-sessions/{session_id}/results",
    response_model=MovieCoverImageSearchSessionPageResource,
)
def get_cover_image_search_results(
    session_id: Annotated[str, Path(min_length=1)],
    cursor: Annotated[str | None, Query(min_length=1)] = None,
):
    return _list_session_results(get_movie_cover_image_search_service(), session_id, cursor)


@router.post("/cover-text-sessions", response_model=MovieCoverImageSearchSessionPageResource)
def create_cover_text_search_session(
    text: Annotated[str, Form(min_length=1)],
    page_size: Annotated[int | None, Form()] = None,
    movie_ids: Annotated[str | None, Form()] = None,
    exclude_movie_ids: Annotated[str | None, Form()] = None,
    score_threshold: Annotated[float | None, Form()] = None,
):
    return _run_text_session(
        get_movie_cover_image_search_service(),
        text, page_size, movie_ids, exclude_movie_ids, score_threshold,
    )
