from fastapi import APIRouter, Depends, Response, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.playback.media_libraries import (
    MediaLibraryCreateRequest,
    MediaLibraryProviderLoginSessionCreateRequest,
    MediaLibraryProviderLoginSessionResource,
    MediaLibraryProviderResource,
    MediaLibraryResource,
    MediaLibraryUpdateRequest,
)
from src.service.playback import media_library_login_service, media_library_service

router = APIRouter(
    prefix="/media-libraries",
    tags=["media-libraries"],
    dependencies=[Depends(db_deps)],
)


@router.get("", response_model=list[MediaLibraryResource])
def list_media_libraries(current_user=Depends(get_current_user)):
    return media_library_service.list_libraries()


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
def delete_media_library(library_id: int, current_user=Depends(get_current_user)):
    media_library_service.delete_library(library_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
