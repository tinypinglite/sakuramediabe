"""外部扫描媒体库目录浏览、目录元数据与未匹配池路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.common.pagination import PageResponse
from src.schema.playback.library_browse import (
    LibraryFolderBrowseResource,
    LibraryFolderMetaResource,
    LibraryFolderMetaUpsertRequest,
    UnmatchedCreateMovieRequest,
    UnmatchedMediaMatchRequest,
    UnmatchedMediaMatchResponse,
    UnmatchedMediaResource,
    UnmatchedMetadataSearchRequest,
    UnmatchedRetryRequest,
    UnmatchedStatusUpdateRequest,
    UnmatchedStatusUpdateResponse,
)
from src.schema.playback.media_libraries import MediaLibraryScanAcceptedResponse
from src.schema.transfers.media_import import ImportMetadataSearchResponse
from src.service.playback import (
    media_library_browse_service,
    unmatched_media_service,
)

router = APIRouter(
    prefix="/media-libraries",
    tags=["media-libraries"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("/{library_id}/folders", response_model=LibraryFolderBrowseResource)
def browse_library_folders(
    library_id: int,
    path: str = Query(default=""),
    include_descendant_items: bool | None = Query(default=None),
    subfolder: str | None = Query(default=None),
    query: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=40, ge=1, le=200),
):
    return media_library_browse_service.browse_folders(
        library_id,
        path=path,
        include_descendant_items=include_descendant_items,
        subfolder=subfolder,
        query=query,
        sort=sort,
        page=page,
        page_size=page_size,
    )


@router.put("/{library_id}/folder-meta", response_model=LibraryFolderMetaResource)
def upsert_library_folder_meta(
    library_id: int,
    payload: LibraryFolderMetaUpsertRequest,
):
    return media_library_browse_service.upsert_folder_meta(library_id, payload)


@router.delete(
    "/{library_id}/folder-meta", status_code=status.HTTP_204_NO_CONTENT
)
def delete_library_folder_meta(
    library_id: int,
    path: str = Query(..., min_length=1),
):
    media_library_browse_service.delete_folder_meta(library_id, folder_path=path)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{library_id}/unmatched", response_model=PageResponse[UnmatchedMediaResource]
)
def list_library_unmatched(
    library_id: int,
    status_filter: str = Query(default="unmatched", alias="status"),
    reason: str | None = Query(default=None),
    search: str | None = Query(default=None),
    valid_only: bool = Query(default=True),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
):
    return unmatched_media_service.list_unmatched(
        library_id,
        status=status_filter,
        reason=reason,
        search=search,
        valid_only=valid_only,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/{library_id}/unmatched/{media_id}/metadata-search",
    response_model=ImportMetadataSearchResponse,
)
def search_unmatched_metadata(
    library_id: int,
    media_id: int,
    payload: UnmatchedMetadataSearchRequest,
):
    return unmatched_media_service.search_metadata(
        library_id, media_id, movie_number=payload.movie_number
    )


@router.post(
    "/{library_id}/unmatched/{media_id}/match",
    response_model=UnmatchedMediaMatchResponse,
)
def match_unmatched_media(
    library_id: int,
    media_id: int,
    payload: UnmatchedMediaMatchRequest,
):
    return unmatched_media_service.match_media(library_id, media_id, payload)


@router.post(
    "/{library_id}/unmatched/{media_id}/create-movie",
    response_model=UnmatchedMediaMatchResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_movie_for_unmatched(
    library_id: int,
    media_id: int,
    payload: UnmatchedCreateMovieRequest,
):
    return unmatched_media_service.create_movie_for_unmatched(
        library_id, media_id, payload
    )


@router.post(
    "/{library_id}/unmatched/retry",
    response_model=MediaLibraryScanAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_unmatched_media(
    library_id: int,
    payload: UnmatchedRetryRequest | None = None,
):
    return unmatched_media_service.enqueue_retry(
        library_id, media_ids=payload.media_ids if payload is not None else None
    )


@router.patch(
    "/{library_id}/unmatched/status",
    response_model=UnmatchedStatusUpdateResponse,
)
def update_unmatched_status(
    library_id: int,
    payload: UnmatchedStatusUpdateRequest,
):
    return unmatched_media_service.update_status(
        library_id,
        media_ids=payload.media_ids,
        match_status=payload.match_status,
    )
