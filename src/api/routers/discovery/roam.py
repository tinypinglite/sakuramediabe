from fastapi import APIRouter, Body, Depends

from src.api.routers.deps import db_deps, get_current_user
from src.schema.discovery import (
    RoamRequest,
    RoamResponseResource,
    RoamShelfRefreshRequest,
    RoamShelfResource,
)
from src.service.discovery import roam_service

router = APIRouter(
    prefix="/discovery/roam",
    tags=["discovery-roam"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.post("", response_model=RoamResponseResource)
def get_roam_shelves(payload: RoamRequest | None = Body(default=None)):
    return roam_service.build_roam(payload or RoamRequest())


@router.post("/shelf", response_model=RoamShelfResource)
def refresh_roam_shelf(payload: RoamShelfRefreshRequest):
    return roam_service.refresh_shelf(payload)
