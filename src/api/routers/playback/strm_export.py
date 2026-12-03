from fastapi import APIRouter, Depends

from src.api.routers.deps import db_deps, get_current_user
from src.schema.playback.strm_export import (
    StrmExportSettingsResource,
    StrmExportSettingsUpdateRequest,
)
from src.service.playback import strm_export_settings_service

router = APIRouter(
    prefix="/strm-export",
    tags=["strm-export"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("", response_model=StrmExportSettingsResource)
def get_strm_export_settings():
    return strm_export_settings_service.get_resource()


@router.patch("", response_model=StrmExportSettingsResource)
def update_strm_export_settings(payload: StrmExportSettingsUpdateRequest):
    return strm_export_settings_service.update(payload)


@router.post("/secret/reset", response_model=StrmExportSettingsResource)
def reset_strm_export_secret():
    return strm_export_settings_service.reset_secret()
