"""存储连接（StorageConnection）CRUD、登录会话、目录浏览与连接测试路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.playback.media_libraries import (
    MediaLibraryProviderLoginSessionCreateRequest,
    MediaLibraryProviderLoginSessionResource,
)
from src.schema.playback.storage_connections import (
    StorageConnectionBrowseRequest,
    StorageConnectionBrowseResponse,
    StorageConnectionCreateRequest,
    StorageConnectionResource,
    StorageConnectionTestResponse,
    StorageConnectionUpdateRequest,
    StorageProviderCatalogResource,
)
from src.service.playback import (
    media_library_login_service,
    storage_connection_service,
)

router = APIRouter(
    prefix="/storage-connections",
    tags=["storage-connections"],
    dependencies=[Depends(db_deps)],
)


@router.get("/providers", response_model=list[StorageProviderCatalogResource])
def list_storage_providers(current_user=Depends(get_current_user)):
    return storage_connection_service.list_provider_catalog()


@router.post(
    "/login-sessions",
    response_model=MediaLibraryProviderLoginSessionResource,
    status_code=status.HTTP_201_CREATED,
)
def create_storage_login_session(
    payload: MediaLibraryProviderLoginSessionCreateRequest,
    current_user=Depends(get_current_user),
):
    return media_library_login_service.create_login_session(payload)


@router.delete(
    "/login-sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_storage_login_session(
    session_id: str,
    current_user=Depends(get_current_user),
):
    media_library_login_service.delete_login_session(session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("", response_model=list[StorageConnectionResource])
def list_storage_connections(
    include_space_usage: bool = Query(default=False),
    current_user=Depends(get_current_user),
):
    return storage_connection_service.list_connections(
        include_space_usage=include_space_usage
    )


@router.get("/{connection_id}", response_model=StorageConnectionResource)
def get_storage_connection(
    connection_id: int,
    include_space_usage: bool = Query(default=True),
    current_user=Depends(get_current_user),
):
    return storage_connection_service.get_connection(
        connection_id, include_space_usage=include_space_usage
    )


@router.post(
    "",
    response_model=StorageConnectionResource,
    status_code=status.HTTP_201_CREATED,
)
def create_storage_connection(
    payload: StorageConnectionCreateRequest,
    current_user=Depends(get_current_user),
):
    return storage_connection_service.create_connection(payload)


@router.patch("/{connection_id}", response_model=StorageConnectionResource)
def update_storage_connection(
    connection_id: int,
    payload: StorageConnectionUpdateRequest,
    current_user=Depends(get_current_user),
):
    return storage_connection_service.update_connection(connection_id, payload)


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_storage_connection(
    connection_id: int,
    current_user=Depends(get_current_user),
):
    storage_connection_service.delete_connection(connection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connection_id}/test", response_model=StorageConnectionTestResponse)
def test_storage_connection(
    connection_id: int,
    current_user=Depends(get_current_user),
):
    return storage_connection_service.test_connection(connection_id)


@router.post("/{connection_id}/browse", response_model=StorageConnectionBrowseResponse)
def browse_storage_connection(
    connection_id: int,
    payload: StorageConnectionBrowseRequest,
    current_user=Depends(get_current_user),
):
    return storage_connection_service.browse_connection(connection_id, payload)
