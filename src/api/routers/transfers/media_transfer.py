from fastapi import APIRouter, Depends, status

from src.api.routers.deps import db_deps, get_current_user
from src.schema.transfers.media_transfer import (
    MediaStorageTransferAcceptedResponse,
    MediaStorageTransferCandidatesRequest,
    MediaStorageTransferCandidatesResponse,
    MediaStorageTransferFileResource,
    MediaStorageTransferRequest,
)
from src.service.transfers import media_transfer_service

router = APIRouter(
    tags=["media-transfer"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.post(
    "/media-transfers/candidates",
    response_model=MediaStorageTransferCandidatesResponse,
)
def list_media_transfer_candidates(payload: MediaStorageTransferCandidatesRequest):
    return media_transfer_service.list_candidates(payload)


@router.post(
    "/media-transfers",
    response_model=MediaStorageTransferAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_media_transfer(payload: MediaStorageTransferRequest):
    return media_transfer_service.enqueue(payload)


@router.get(
    "/media-transfers/{task_run_id}/files",
    response_model=list[MediaStorageTransferFileResource],
)
def list_media_transfer_files(task_run_id: int):
    return media_transfer_service.list_files(task_run_id)
