"""Download task ledger, resource blacklist queries, and host-side import handoff."""

from __future__ import annotations

from peewee import fn

from src.common.errors import ApiError
from src.common.media_import_status import (
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_RUNNING,
    IMPORT_STATUS_SKIPPED,
)
from src.common.movie_numbers import normalize_movie_number
from src.i18n import translate
from src.model import (
    DownloadResourceBlacklist,
    DownloadSubmissionRecord,
    DownloadTask,
    Movie,
)
from src.model.base import get_database
from src.plugins.provider_protocol import ProviderOperationError
from src.schema.common.pagination import PageResponse
from src.schema.transfers.downloads import (
    DownloadResourceBlacklistItemResource,
    DownloadResourceBlacklistQuery,
    DownloadResourceBlacklistSubmissionResource,
    DownloadTaskBatchImportResponse,
    DownloadTaskFileResource,
    DownloadTaskImportResponse,
    DownloadTaskResource,
)
from src.service.helpers import (
    load_movies_by_numbers,
    movie_number_in_expression,
    validate_page,
)
from src.service.playback.provider_helpers import provider_error, storage_provider
from src.service.transfers.downloads.common import (
    download_provider,
    is_download_complete,
    normalize_state_filters,
    require_task,
    resolve_task_sort,
)
from src.service.transfers.downloads.source_resolver import (
    canonical_info_hash,
    resolve_submission_resource_identity,
)
from src.service.transfers.imports import task_service as import_task_service

DEFAULT_IMPORTABLE_STATUSES = {
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_SKIPPED,
}


def list_blacklist_items(
    query: DownloadResourceBlacklistQuery,
) -> PageResponse[DownloadResourceBlacklistItemResource]:
    """下载资源黑名单只读查询。"""
    total = DownloadResourceBlacklist.select().count()
    rows = list(
        DownloadResourceBlacklist.select()
        .order_by(
            DownloadResourceBlacklist.created_at.desc(),
            DownloadResourceBlacklist.id.desc(),
        )
        .paginate(query.page, query.page_size)
    )
    keys = [row.resource_key for row in rows]
    hashes = [row.info_hash for row in rows if row.info_hash]
    latest_submissions: dict[str, DownloadSubmissionRecord] = {}
    if keys:
        for record in (
            DownloadSubmissionRecord.select()
            .where(DownloadSubmissionRecord.resource_key.in_(keys))
            .order_by(DownloadSubmissionRecord.id.desc())
        ):
            if record.resource_key:
                latest_submissions.setdefault(record.resource_key, record)
    missing_hashes = [
        info_hash.lower()
        for info_hash in hashes
        if f"bt:{info_hash.lower()}" not in latest_submissions
    ]
    if missing_hashes:
        for record in (
            DownloadSubmissionRecord.select()
            .where(fn.LOWER(DownloadSubmissionRecord.info_hash).in_(missing_hashes))
            .order_by(DownloadSubmissionRecord.id.desc())
        ):
            if record.info_hash:
                latest_submissions.setdefault(
                    f"bt:{record.info_hash.lower()}", record
                )

    items: list[DownloadResourceBlacklistItemResource] = []
    for row in rows:
        record = latest_submissions.get(row.resource_key)
        latest_submission = (
            DownloadResourceBlacklistSubmissionResource(
                movie_number=record.movie_number,
                indexer_name=record.indexer_name,
                title=record.title,
                client_id=record.client_id,
                task_id=record.task_id,
                submitted_at=record.created_at,
            )
            if record is not None
            else None
        )
        items.append(
            DownloadResourceBlacklistItemResource(
                resource_key=row.resource_key,
                info_hash=row.info_hash,
                blacklisted_at=row.created_at,
                latest_submission=latest_submission,
            )
        )
    return PageResponse[DownloadResourceBlacklistItemResource](
        items=items,
        page=query.page,
        page_size=query.page_size,
        total=total,
    )


def _load_movies_for_tasks(tasks) -> dict[str, Movie]:
    numbers = list({task.movie for task in tasks if task.movie})
    if not numbers:
        return {}
    movies_by_key = load_movies_by_numbers(numbers, with_card_relations=True)
    resolved: dict[str, Movie] = {}
    for number in numbers:
        key = normalize_movie_number(number) or number
        movie = movies_by_key.get(key)
        if movie is not None:
            resolved[number] = movie
    return resolved


def _load_blacklistable_task_ids(tasks) -> set[int]:
    task_ids = [
        task.id
        for task in tasks
        if task.import_status in {IMPORT_STATUS_FAILED, IMPORT_STATUS_SKIPPED}
    ]
    if not task_ids:
        return set()
    latest_records: dict[int, DownloadSubmissionRecord] = {}
    for record in (
        DownloadSubmissionRecord.select(
            DownloadSubmissionRecord.task_id,
            DownloadSubmissionRecord.resource_key,
            DownloadSubmissionRecord.info_hash,
        )
        .where(DownloadSubmissionRecord.task_id.in_(task_ids))
        .order_by(DownloadSubmissionRecord.id.desc())
    ):
        if record.task_id is not None:
            latest_records.setdefault(record.task_id, record)
    return {
        task_id
        for task_id, record in latest_records.items()
        if resolve_submission_resource_identity(
            resource_key=record.resource_key,
            info_hash=record.info_hash,
        )
        is not None
    }


def list_tasks(
    *,
    page: int = 1,
    page_size: int = 20,
    client_id: int | None = None,
    movie_number: str | None = None,
    state: list[str] | None = None,
    sort: str | None = None,
) -> PageResponse[DownloadTaskResource]:
    validate_page(page, page_size, error_code="invalid_download_task_filter")
    query = DownloadTask.select()
    if client_id is not None:
        query = query.where(DownloadTask.client == client_id)
    if movie_number and movie_number.strip():
        query = query.where(
            movie_number_in_expression(DownloadTask.movie, [movie_number])
        )
    normalized_states = normalize_state_filters(state, field_name="state")
    if normalized_states is not None:
        query = query.where(DownloadTask.state.in_(tuple(sorted(normalized_states))))
    total = query.count()
    tasks = list(query.order_by(*resolve_task_sort(sort)).paginate(page, page_size))
    return PageResponse[DownloadTaskResource](
        items=DownloadTaskResource.from_models(
            tasks,
            movies_by_number=_load_movies_for_tasks(tasks),
            blacklistable_task_ids=_load_blacklistable_task_ids(tasks),
        ),
        page=page,
        page_size=page_size,
        total=total,
    )


def delete_task(task_id: int, *, delete_files: bool) -> dict:
    task = require_task(task_id)
    if task.import_status == IMPORT_STATUS_RUNNING:
        raise ApiError(
            409,
            "download_task_import_running",
            "Cannot delete a download task while importing media",
            {"task_id": task.id},
        )
    blacklist_identity: tuple[str, str | None] | None = None
    if task.import_status in {IMPORT_STATUS_FAILED, IMPORT_STATUS_SKIPPED}:
        record = (
            DownloadSubmissionRecord.select()
            .where(DownloadSubmissionRecord.task_id == task.id)
            .order_by(DownloadSubmissionRecord.id.desc())
            .first()
        )
        if record is not None:
            blacklist_identity = resolve_submission_resource_identity(
                resource_key=record.resource_key,
                info_hash=record.info_hash,
            )
        else:
            candidate = (task.remote_id or "").strip()
            if candidate:
                info_hash = canonical_info_hash(candidate)
                blacklist_identity = (f"bt:{info_hash}", info_hash)
    try:
        download_provider(task.client).delete_task(
            remote_id=task.remote_id, delete_files=delete_files
        )
    except ProviderOperationError as exc:
        if exc.code != "source_not_found":
            raise provider_error(exc) from exc
    removed = {
        "task_id": task.id,
        "client_id": task.client_id,
        "movie_number": task.movie,
        "remote_id": task.remote_id,
    }
    with get_database().atomic():
        if blacklist_identity is not None:
            resource_key, info_hash = blacklist_identity
            DownloadResourceBlacklist.insert(
                resource_key=resource_key,
                info_hash=info_hash,
            ).on_conflict_ignore().execute()
        task.delete_instance()
    return removed


def trigger_import(
    task_id: int,
    *,
    allowed_statuses: set[str] | None = None,
    trigger_type: str = "manual",
) -> DownloadTaskImportResponse:
    task = require_task(task_id)
    if not is_download_complete(task.state) or task.completed_source_ref is None:
        raise ApiError(
            422,
            "invalid_download_task_import",
            "只有下载已完成且带导入来源的任务才能导入",
            {"task_id": task_id},
        )
    importable_statuses = allowed_statuses or DEFAULT_IMPORTABLE_STATUSES
    if task.import_status not in importable_statuses:
        raise ApiError(
            409,
            "download_task_import_conflict",
            "该任务的导入已完成或正在进行",
            {"task_id": task_id, "import_status": task.import_status},
        )
    request = import_task_service.build_download_import_request(task)
    accepted = import_task_service.enqueue(
        request,
        trigger_type=trigger_type,
        download_task_id=task.id,
        task_name=translate(
            "tasks.library_import.title.download_import",
            title=task.movie or task.display_name or task.name,
        ),
        allowed_download_statuses=importable_statuses,
    )
    return DownloadTaskImportResponse(
        task_id=task.id, task_run_id=accepted.task_run_id, status="accepted"
    )


def trigger_import_batch(task_ids: list[int]) -> DownloadTaskBatchImportResponse:
    retryable_statuses = {IMPORT_STATUS_FAILED, IMPORT_STATUS_SKIPPED}
    normalized_ids = list(dict.fromkeys(task_ids))
    tasks_by_id = {
        task.id: task
        for task in DownloadTask.select().where(DownloadTask.id.in_(normalized_ids))
    }
    skipped_task_ids: list[int] = []
    retryable_tasks: list[DownloadTask] = []
    for task_id in normalized_ids:
        task = tasks_by_id.get(task_id)
        if (
            task is None
            or not is_download_complete(task.state)
            or task.completed_source_ref is None
            or task.import_status not in retryable_statuses
        ):
            skipped_task_ids.append(task_id)
            continue
        retryable_tasks.append(task)
    if not retryable_tasks:
        return DownloadTaskBatchImportResponse(
            accepted_count=0, skipped_task_ids=skipped_task_ids
        )
    tasks_by_library: dict[int, list[DownloadTask]] = {}
    for task in retryable_tasks:
        tasks_by_library.setdefault(task.client.library_id, []).append(task)
    for library_tasks in tasks_by_library.values():
        import_task_service.enqueue_batch(
            library_tasks,
            trigger_type="manual",
            allowed_statuses=retryable_statuses,
        )
    return DownloadTaskBatchImportResponse(
        accepted_count=len(retryable_tasks), skipped_task_ids=skipped_task_ids
    )


def list_task_files(task_id: int) -> list[DownloadTaskFileResource]:
    task = require_task(task_id)
    if task.completed_source_ref is None:
        raise ApiError(
            422,
            "download_task_files_unavailable",
            "该下载任务没有可查看的文件",
            {"task_id": task.id},
        )
    storage = storage_provider(task.client.library)
    try:
        scanned = tuple(
            storage.scan_import_source(source_ref=task.completed_source_ref)
        )
    except ProviderOperationError as exc:
        raise provider_error(exc) from exc
    except Exception as exc:
        raise ApiError(
            502,
            "download_task_files_failed",
            "下载任务文件读取失败",
            {"task_id": task.id},
        ) from exc
    files = sorted(
        scanned, key=lambda item: (item.relative_path.casefold(), item.relative_path)
    )
    return [
        DownloadTaskFileResource(
            name=file.name,
            relative_path=file.relative_path,
            size_bytes=file.size_bytes,
            is_video=file.is_video,
        )
        for file in files
    ]
