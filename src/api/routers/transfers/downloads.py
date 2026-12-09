from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from src.api.exception.errors import ApiError
from src.api.routers.deps import db_deps, get_current_user
from src.schema.common.pagination import PageResponse
from src.schema.transfers.downloads import (
    DownloadCandidateResource,
    DownloadCandidatesQuery,
    DownloadClientCreateRequest,
    DownloadClientDiagnosticResource,
    DownloadClientResource,
    DownloadClientTestRequest,
    DownloadClientUpdateRequest,
    DownloadManualRequest,
    DownloadRequestCreateRequest,
    DownloadRequestCreateResponse,
    DownloadResourceBatchRedownloadRequest,
    DownloadResourceBatchRedownloadResponse,
    DownloadResourceBlacklistItemResource,
    DownloadResourceBlacklistQuery,
    DownloadResourcePageResponse,
    DownloadResourceRedownloadRequest,
    DownloadTaskBatchImportRequest,
    DownloadTaskBatchImportResponse,
    DownloadTaskFileResource,
    DownloadTaskImportResponse,
    DownloadTaskResource,
    DownloadTasksQuery,
)
from src.service.transfers.downloads import (
    client_config_service,
    request_service,
    resource_library_service,
    search_service,
    selection_policy_service,
    task_service,
)
from src.service.transfers.downloads.source_resolver import MAX_TORRENT_BYTES

router = APIRouter(tags=["downloads"], dependencies=[Depends(db_deps)])


@router.get("/download-clients", response_model=list[DownloadClientResource])
def list_download_clients(current_user=Depends(get_current_user)):
    return client_config_service.list_clients()


@router.post(
    "/download-clients",
    response_model=DownloadClientResource,
    status_code=status.HTTP_201_CREATED,
)
def create_download_client(
    payload: DownloadClientCreateRequest,
    current_user=Depends(get_current_user),
):
    return client_config_service.create_client(payload)


@router.post(
    "/download-clients/test",
    response_model=DownloadClientDiagnosticResource,
)
def test_download_client(
    payload: DownloadClientTestRequest,
    current_user=Depends(get_current_user),
):
    return client_config_service.test_client(payload)


@router.patch("/download-clients/{client_id}", response_model=DownloadClientResource)
def update_download_client(
    client_id: int,
    payload: DownloadClientUpdateRequest,
    current_user=Depends(get_current_user),
):
    return client_config_service.update_client(client_id, payload)


@router.delete("/download-clients/{client_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_download_client(client_id: int, current_user=Depends(get_current_user)):
    client_config_service.delete_client(client_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/download-candidates", response_model=list[DownloadCandidateResource])
def list_download_candidates(
    query: DownloadCandidatesQuery = Depends(),
    current_user=Depends(get_current_user),
):
    candidates = search_service.search_candidates(
        movie_number=query.movie_number,
        indexer_kind=query.indexer_kind,
    )
    return selection_policy_service.evaluate_for_manual(candidates)


@router.get(
    "/download-resource-blacklist",
    response_model=PageResponse[DownloadResourceBlacklistItemResource],
)
def list_download_resource_blacklist(
    query: DownloadResourceBlacklistQuery = Depends(),
    current_user=Depends(get_current_user),
):
    return task_service.list_blacklist_items(query)


@router.post("/download-requests", response_model=DownloadRequestCreateResponse)
def create_download_request(
    payload: DownloadRequestCreateRequest,
    current_user=Depends(get_current_user),
):
    result = request_service.create_request(payload)
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return JSONResponse(status_code=status_code, content=jsonable_encoder(result))


@router.post(
    "/download-requests/manual",
    response_model=DownloadRequestCreateResponse,
)
def create_manual_download_request(
    payload: DownloadManualRequest,
    current_user=Depends(get_current_user),
):
    result = request_service.create_manual_request(
        client_id=payload.client_id,
        media_kind=payload.media_kind,
        source_uri=payload.source_uri,
        source_kind=payload.source_kind,
        movie_number=payload.movie_number,
        collection_id=payload.collection_id,
        display_name=payload.display_name,
        delete_source_after_import=payload.delete_source_after_import,
    )
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return JSONResponse(status_code=status_code, content=jsonable_encoder(result))


@router.post(
    "/download-requests/manual/torrent",
    response_model=DownloadRequestCreateResponse,
)
async def create_manual_torrent_download_request(
    client_id: int = Form(..., gt=0),
    media_kind: Literal["jav", "video"] = Form(...),
    movie_number: str | None = Form(default=None),
    collection_id: int | None = Form(default=None),
    display_name: str | None = Form(default=None),
    delete_source_after_import: bool = Form(default=False),
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
):
    payload_bytes = await file.read(MAX_TORRENT_BYTES + 1)
    result = request_service.create_manual_request(
        client_id=client_id,
        media_kind=media_kind,
        torrent_bytes=payload_bytes,
        movie_number=movie_number,
        collection_id=collection_id,
        display_name=display_name,
        delete_source_after_import=delete_source_after_import,
    )
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return JSONResponse(status_code=status_code, content=jsonable_encoder(result))


@router.get("/download-tasks", response_model=PageResponse[DownloadTaskResource])
def list_download_tasks(
    query: DownloadTasksQuery = Depends(),
    state: list[str] | None = Query(default=None),
    current_user=Depends(get_current_user),
):
    return task_service.list_tasks(
        page=query.page,
        page_size=query.page_size,
        client_id=query.client_id,
        movie_number=query.movie_number,
        state=state,
        sort=query.sort,
    )


@router.delete("/download-tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_download_task(
    task_id: int,
    delete_files: bool = Query(default=False),
    confirm_delete_files: bool = Query(default=False),
    current_user=Depends(get_current_user),
):
    if delete_files and not confirm_delete_files:
        raise ApiError(
            422,
            "download_task_delete_confirmation_required",
            "Deleting downloaded files requires explicit confirmation",
            {"task_id": task_id},
        )
    task_service.delete_task(task_id, delete_files=delete_files)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/download-tasks/{task_id}/files",
    response_model=list[DownloadTaskFileResource],
)
def list_download_task_files(
    task_id: int,
    current_user=Depends(get_current_user),
):
    return task_service.list_task_files(task_id)


@router.post(
    "/download-tasks/imports",
    response_model=DownloadTaskBatchImportResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_download_task_batch_import(
    payload: DownloadTaskBatchImportRequest,
    current_user=Depends(get_current_user),
):
    return task_service.trigger_import_batch(payload.task_ids)


@router.post(
    "/download-tasks/{task_id}/import",
    response_model=DownloadTaskImportResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_download_task_import(
    task_id: int,
    current_user=Depends(get_current_user),
):
    return task_service.trigger_import(task_id)


@router.get("/download-resources", response_model=DownloadResourcePageResponse)
def list_download_resources(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    protocol: list[str] | None = Query(default=None),
    client_id: int | None = Query(default=None, gt=0),
    deleted_client_only: bool = Query(default=False),
    indexer_name: str | None = Query(default=None),
    availability: str | None = Query(default=None),
    search: str | None = Query(default=None),
    include_blacklisted: bool = Query(default=False),
    include_failed_only: bool = Query(default=False),
    current_user=Depends(get_current_user),
):
    return resource_library_service.list_resources(
        page=page,
        page_size=page_size,
        protocols=protocol,
        client_id=client_id,
        deleted_client_only=deleted_client_only,
        indexer_name=indexer_name,
        availability=availability,
        search=search,
        include_blacklisted=include_blacklisted,
        include_failed_only=include_failed_only,
    )


@router.post(
    "/download-resources/redownload-batch",
    response_model=DownloadResourceBatchRedownloadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def batch_redownload_resources(
    payload: DownloadResourceBatchRedownloadRequest,
    current_user=Depends(get_current_user),
):
    return resource_library_service.enqueue_batch_redownload(payload)


@router.post(
    "/download-resources/{record_id}/redownload",
    response_model=DownloadRequestCreateResponse,
)
def redownload_resource(
    record_id: int,
    payload: DownloadResourceRedownloadRequest,
    current_user=Depends(get_current_user),
):
    result = resource_library_service.redownload_resource(
        record_id,
        client_id=payload.client_id,
    )
    status_code = status.HTTP_201_CREATED if result.created else status.HTTP_200_OK
    return JSONResponse(status_code=status_code, content=jsonable_encoder(result))
