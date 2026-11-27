"""插件管理 API：zip 上传安装、启停、移除、绑定、测试与状态查询。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, Request, UploadFile

from src.api.routers.deps import db_deps, get_current_user
from src.schema.system.plugins import (
    PluginBindingResource,
    PluginBindingUpdateRequest,
    PluginBindingUpdateResource,
    PluginDetailResource,
    PluginInstallResponse,
    PluginSettingsResource,
    PluginSettingsUpdateResource,
    PluginSummaryResource,
    PluginTestRequest,
    PluginTestResultResource,
)
from src.service.system import plugin_admin_service

router = APIRouter(
    prefix="/system/plugins",
    tags=["plugins"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("", response_model=list[PluginSummaryResource])
def list_plugins():
    return plugin_admin_service.list_plugins()


@router.post("/apply", status_code=202)
def apply_changes():
    return plugin_admin_service.apply_changes()


@router.get("/bindings", response_model=PluginBindingResource)
def get_plugin_bindings():
    return plugin_admin_service.get_bindings()


@router.put("/bindings", response_model=PluginBindingUpdateResource)
def update_plugin_bindings(payload: PluginBindingUpdateRequest):
    return plugin_admin_service.update_bindings(
        stats_source=payload.stats_source,
        review_source=payload.review_source,
    )


@router.get("/{plugin_id}", response_model=PluginDetailResource)
def get_plugin(plugin_id: str):
    return plugin_admin_service.get_plugin(plugin_id)


@router.post("/{plugin_id}/test", response_model=PluginTestResultResource)
def test_plugin(plugin_id: str, payload: PluginTestRequest):
    return plugin_admin_service.test_plugin(plugin_id, payload.capability)


@router.get(
    "/{plugin_id}/settings",
    response_model=PluginSettingsResource,
    response_model_exclude_none=True,
)
def get_plugin_settings(plugin_id: str):
    return plugin_admin_service.get_plugin_settings(plugin_id)


@router.put(
    "/{plugin_id}/settings",
    response_model=PluginSettingsUpdateResource,
    response_model_exclude_none=True,
)
def update_plugin_settings(plugin_id: str, payload: dict[str, Any] = Body(...)):
    return plugin_admin_service.update_plugin_settings(plugin_id, payload)


@router.post("", response_model=PluginInstallResponse, status_code=201)
def install_plugin(
    request: Request,
    file: UploadFile = File(...),
    sha256: str | None = Form(default=None),
    enable: bool = Form(default=True),
):
    return plugin_admin_service.install_uploaded_zip(
        file.file,
        content_length=request.headers.get("content-length"),
        sha256=sha256,
        enable=enable,
    )


@router.post("/{plugin_id}/upgrade", response_model=PluginInstallResponse)
def upgrade_plugin(
    plugin_id: str,
    request: Request,
    file: UploadFile = File(...),
    sha256: str | None = Form(default=None),
):
    return plugin_admin_service.upgrade_uploaded_zip(
        plugin_id,
        file.file,
        content_length=request.headers.get("content-length"),
        sha256=sha256,
    )


@router.patch("/{plugin_id}", response_model=PluginSummaryResource)
def set_plugin_enabled(plugin_id: str, enabled: bool):
    return plugin_admin_service.set_plugin_enabled(plugin_id, enabled)


@router.delete("/{plugin_id}", response_model=PluginInstallResponse)
def remove_plugin(plugin_id: str):
    return plugin_admin_service.remove_plugin(plugin_id)
