from fastapi import APIRouter, Depends, Query, Response, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.playback.media_libraries import (
    MediaLibraryCreateRequest,
    MediaLibraryProviderLoginSessionCreateRequest,
    MediaLibraryProviderLoginSessionResource,
    MediaLibraryProviderResource,
    MediaLibraryResource,
    MediaLibraryScanAcceptedResponse,
    MediaLibraryScanTriggerRequest,
    MediaLibraryUpdateRequest,
)
from src.service.playback import (
    external_scan_service,
    media_library_login_service,
    media_library_service,
)

router = APIRouter(
    prefix="/media-libraries",
    tags=["media-libraries"],
    dependencies=[Depends(db_deps)],
)


@router.get("", response_model=list[MediaLibraryResource])
def list_media_libraries(
    mode: str | None = Query(default=None),
    content_kind: str | None = Query(default=None),
    include_stats: bool = Query(default=False),
    current_user=Depends(get_current_user),
):
    return media_library_service.list_libraries(
        mode=mode,
        content_kind=content_kind,
        include_stats=include_stats,
    )


@router.get("/providers", response_model=list[MediaLibraryProviderResource])
def list_media_library_providers(current_user=Depends(get_current_user)):
    return media_library_service.list_provider_catalog()


@router.post(
    "/provider-login-sessions",
    response_model=MediaLibraryProviderLoginSessionResource,
    status_code=status.HTTP_201_CREATED,
)
def create_media_library_provider_login_session(
    payload: MediaLibraryProviderLoginSessionCreateRequest,
    current_user=Depends(get_current_user),
):
    return media_library_login_service.create_login_session(payload)


@router.delete(
    "/provider-login-sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_media_library_provider_login_session(
    session_id: str,
    current_user=Depends(get_current_user),
):
    media_library_login_service.delete_login_session(session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{library_id}", response_model=MediaLibraryResource)
def get_media_library(
    library_id: int,
    include_stats: bool = Query(default=True),
    current_user=Depends(get_current_user),
):
    return media_library_service.get_library(library_id, include_stats=include_stats)


@router.post("", response_model=MediaLibraryResource, status_code=status.HTTP_201_CREATED)
def create_media_library(
    payload: MediaLibraryCreateRequest,
    current_user=Depends(get_current_user),
):
    return media_library_service.create_library(payload)


@router.patch("/{library_id}", response_model=MediaLibraryResource)
def update_media_library(
    library_id: int,
    payload: MediaLibraryUpdateRequest,
    current_user=Depends(get_current_user),
):
    return media_library_service.update_library(library_id, payload)


@router.delete("/{library_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_media_library(
    library_id: int,
    purge_index: bool = Query(default=False),
    current_user=Depends(get_current_user),
):
    media_library_service.delete_library(library_id, purge_index=purge_index)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{library_id}/scan",
    response_model=MediaLibraryScanAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_media_library_scan(
    library_id: int,
    payload: MediaLibraryScanTriggerRequest | None = None,
    current_user=Depends(get_current_user),
):
    return external_scan_service.enqueue_scan(
        library_id,
        trigger_type="manual",
        allow_empty_root=payload.allow_empty_root if payload is not None else False,
    )
