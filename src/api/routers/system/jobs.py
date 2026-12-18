from fastapi import APIRouter, Depends, status

from src.api.routers.deps import db_deps, get_current_user
from src.scheduler.registry import JOB_REGISTRY, JOB_REGISTRY_BY_KEY
from src.schema.system.jobs import (
    JobMetadataResource,
    JobScheduleUpdateRequest,
    ManualJobTriggerResponse,
)
from src.service.system import job_service

router = APIRouter(
    tags=["jobs"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("/system/jobs", response_model=list[JobMetadataResource])
def list_jobs():
    return job_service.list_jobs(JOB_REGISTRY)


@router.patch("/system/jobs/{task_key}/schedule", response_model=JobMetadataResource)
def update_job_schedule(task_key: str, payload: JobScheduleUpdateRequest):
    return job_service.update_job_schedule(
        JOB_REGISTRY_BY_KEY.get(task_key),
        task_key=task_key,
        payload=payload,
    )


@router.post(
    "/system/jobs/{task_key}/runs",
    response_model=ManualJobTriggerResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_job(task_key: str, payload: dict | None = None):
    return job_service.trigger_job(
        JOB_REGISTRY_BY_KEY.get(task_key),
        task_key=task_key,
        payload=payload,
    )
