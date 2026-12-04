from typing import Literal

from fastapi import APIRouter, Depends, Query, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.common.pagination import PageResponse
from src.schema.transfers.media_import import (
    ImportAcceptedResponse,
    ImportBrowseRequest,
    ImportBrowseResponse,
    ImportFailedItemResource,
    ImportFailedItemRetryRequest,
    ImportMetadataSearchResponse,
    ImportRequest,
    ImportTaskRunResource,
)
from src.service.transfers.imports import provider_browse_service
from src.service.transfers.imports import task_service as import_task_service

router = APIRouter(
    tags=["media-import"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.post("/import-sources/browse", response_model=ImportBrowseResponse)
def browse_import_sources(payload: ImportBrowseRequest):
    return provider_browse_service.browse(payload)


@router.get("/imports", response_model=PageResponse[ImportTaskRunResource])
def list_imports(
    page: int = Query(default=1),
    page_size: int = Query(default=20),
    media_kind: Literal["jav", "video"] | None = Query(default=None),
):
    return import_task_service.list_manual_imports(
        page=page,
        page_size=page_size,
        media_kind=media_kind,
    )


@router.post(
    "/imports",
    response_model=ImportAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_import(payload: ImportRequest):
    return import_task_service.enqueue(payload)


@router.get(
    "/imports/{task_run_id}/failed-items",
    response_model=list[ImportFailedItemResource],
)
def list_import_failed_items(task_run_id: int):
    return import_task_service.list_failed_items(task_run_id)


@router.get(
    "/imports/{task_run_id}/failed-items/{item_id}/metadata-candidates",
    response_model=ImportMetadataSearchResponse,
)
def list_import_metadata_candidates(
    task_run_id: int,
    item_id: str,
    movie_number: str = Query(min_length=1, max_length=255),
):
    return import_task_service.search_failed_item(
        task_run_id,
        item_id,
        movie_number,
    )


@router.post(
    "/imports/{task_run_id}/failed-items/{item_id}/retry",
    response_model=ImportAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_import_failed_item(
    task_run_id: int,
    item_id: str,
    payload: ImportFailedItemRetryRequest,
):
    return import_task_service.enqueue_failed_item_retry(
        task_run_id,
        item_id,
        payload.candidate_id,
    )
