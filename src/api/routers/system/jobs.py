from fastapi import APIRouter, Depends, status

from src.api.routers.deps import db_deps, get_current_user
from src.scheduler.registry import JOB_REGISTRY, JOB_REGISTRY_BY_KEY
from src.schema.system.jobs import JobMetadataResource, ManualJobTriggerResponse
from src.service.system.job_service import JobService

router = APIRouter(
    tags=["jobs"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("/system/jobs", response_model=list[JobMetadataResource])
def list_jobs():
    return JobService.list_jobs(JOB_REGISTRY)


@router.post(
    "/system/jobs/{task_key}/runs",
    response_model=ManualJobTriggerResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_job(task_key: str, payload: dict | None = None):
    return JobService.trigger_job(
        JOB_REGISTRY_BY_KEY.get(task_key),
        task_key=task_key,
        payload=payload,
    )
