"""Submit a candidate through the download component of its provider bundle."""

from __future__ import annotations

from datetime import timezone

from src.common.errors import ApiError
from src.common.media_import_status import IMPORT_STATUS_PENDING
from src.common.movie_numbers import normalize_movie_number
from src.model import (
    DownloadSubmissionRecord,
    DownloadTask,
    Movie,
    VideoCollection,
)
from src.model.base import get_database
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    DownloadSourceKind,
    DownloadSubmission,
    ProviderOperationError,
    RemoteDownloadTask,
)
from src.schema.transfers.downloads import (
    DownloadRequestCreateRequest,
    DownloadRequestCreateResponse,
    DownloadTaskResource,
)
from src.service.helpers import find_movie_by_number, movie_number_in_expression
from src.service.playback.provider_helpers import provider_error
from src.service.transfers.downloads.common import (
    clear_client_quota_exhausted,
    download_provider,
    ensure_client_supports_source_kind,
    ensure_source_not_blacklisted,
    is_client_quota_exhausted,
    list_indexer_clients,
    mark_client_quota_exhausted,
    quota_exhausted_error,
    require_client,
    require_indexer,
    resolve_compatible_clients,
    resolve_preferred_client,
    validate_non_empty,
    validate_remote_download_task,
)
from src.service.transfers.downloads.source_resolver import (
    ResolvedDownloadSource,
    infer_candidate_source_kind,
    resolve_candidate_download_source,
    resolve_manual_download_source,
    resource_suffix,
)


def _submission_torrent_bytes(
    client, resolved: ResolvedDownloadSource
) -> bytes | None:
    if (
        resolved.kind == "torrent"
        and resolved.torrent_bytes is not None
        and MEDIA_PROVIDER_REGISTRY.supports_torrent_bytes(
            client.library.provider_key
        )
    ):
        return resolved.torrent_bytes
    return None


def _clear_media_replacement_pending(movie_number: str | None) -> None:
    if not movie_number:
        return
    Movie.update(media_replacement_pending=False).where(
        movie_number_in_expression(Movie.movie_number, [movie_number]),
        Movie.media_replacement_pending == True,
    ).execute()


def resolve_manual_movie_number(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ApiError(
            422,
            "invalid_download_request_movie_number",
            "JAV 手动下载必须填写番号",
        )
    movie = find_movie_by_number(raw)
    if movie is not None:
        return movie.movie_number
    normalized = normalize_movie_number(raw)
    if not normalized:
        raise ApiError(
            422,
            "invalid_download_request_movie_number",
            "JAV 手动下载必须填写番号",
        )
    return normalized


def _provider_display_name(base: str, suffix: str) -> str:
    suffix = suffix[:6]
    name = " ".join((base or "").split())[:248] or suffix
    if name.lower().endswith(f"-{suffix}"):
        return name
    return f"{name}-{suffix}"


def _resolve_client(
    payload: DownloadRequestCreateRequest,
    *,
    source_kind: DownloadSourceKind | None = None,
):
    indexer = require_indexer(payload.candidate.indexer_name)
    clients = list_indexer_clients(indexer)
    if payload.client_id is None:
        if source_kind is not None:
            _has_compatible, preferred, _exposed = resolve_compatible_clients(
                clients, source_kind
            )
            return preferred
        return resolve_preferred_client(clients)
    client = require_client(payload.client_id)
    if any(bound_client.id == client.id for bound_client in clients):
        return client
    raise ApiError(
        422,
        "download_request_client_not_bound_to_indexer",
        "Download client is not bound to candidate indexer",
        {"client_id": client.id, "indexer_name": indexer.name},
    )


def _submit_source(
    client,
    *,
    movie_number: str,
    indexer_name: str,
    title: str,
    release_title: str | None,
    description: str | None,
    source_uri: str,
    info_hash: str | None,
    source_kind: DownloadSourceKind,
    resource_key: str,
    display_name: str,
    torrent_bytes: bytes | None = None,
    record_source_kind: DownloadSourceKind | None = None,
) -> tuple[DownloadSubmissionRecord, RemoteDownloadTask]:
    record = DownloadSubmissionRecord.create(
        client_id=client.id,
        movie_number=movie_number,
        indexer_name=indexer_name,
        title=title,
        release_title=(release_title or "").strip() or None,
        description=(description or "").strip() or None,
        source_uri=source_uri,
        info_hash=info_hash or "",
        source_kind=record_source_kind or source_kind,
        resource_key=resource_key,
    )
    try:
        remote_task = download_provider(client).submit(
            submission=DownloadSubmission(
                source_uri=source_uri,
                display_name=display_name,
                torrent_bytes=torrent_bytes,
                source_kind=source_kind,
                resource_key=resource_key,
            )
        )
        remote_task = validate_remote_download_task(remote_task)
    except Exception as exc:
        record.state = "failed"
        record.error_code = (
            exc.code
            if isinstance(exc, (ApiError, ProviderOperationError))
            else type(exc).__name__
        )
        record.save()
        if isinstance(exc, ProviderOperationError):
            if exc.code == "quota_exceeded":
                until = mark_client_quota_exhausted(
                    client,
                    reason=exc.safe_message,
                    reset_at=exc.reset_at,
                )
                err = provider_error(exc)
                if err.details is not None:
                    err.details["reset_at"] = until.replace(
                        tzinfo=timezone.utc
                    ).isoformat()
                raise err from exc
            raise provider_error(exc) from exc
        raise
    record.state = "submitted"
    record.remote_id = remote_task.remote_id
    record.save()
    clear_client_quota_exhausted(client)
    return record, remote_task


def _persist_task(
    *,
    client,
    remote_task: RemoteDownloadTask,
    record: DownloadSubmissionRecord,
    task_fields: dict,
    clear_replacement_movie_number: str | None,
    reject_non_pending: bool = False,
    requested_display_name: str | None = None,
) -> DownloadRequestCreateResponse:
    conflict_task_id: int | None = None
    with get_database().atomic():
        task = DownloadTask.get_or_none(
            (DownloadTask.client == client)
            & (DownloadTask.remote_id == remote_task.remote_id)
        )
        if (
            reject_non_pending
            and task is not None
            and task.import_status != IMPORT_STATUS_PENDING
        ):
            conflict_task_id = task.id
        else:
            if task is None:
                create_fields = dict(task_fields)
                if requested_display_name is not None:
                    create_fields["display_name"] = requested_display_name or None
                task = DownloadTask.create(
                    client=client,
                    remote_id=remote_task.remote_id,
                    import_status=IMPORT_STATUS_PENDING,
                    **create_fields,
                )
                created = True
            else:
                update_fields = dict(task_fields)
                if requested_display_name is not None:
                    update_fields["display_name"] = (
                        requested_display_name or task.display_name
                    )
                for field, value in update_fields.items():
                    setattr(task, field, value)
                task.save(
                    only=[getattr(DownloadTask, field) for field in update_fields]
                )
                created = False
            record.task_id = task.id
            record.save(only=[DownloadSubmissionRecord.task_id])
            if created:
                _clear_media_replacement_pending(clear_replacement_movie_number)
    if conflict_task_id is not None:
        record.state = "failed"
        record.error_code = "download_task_already_imported"
        record.save(
            only=[
                DownloadSubmissionRecord.state,
                DownloadSubmissionRecord.error_code,
            ]
        )
        raise ApiError(
            409,
            "download_task_already_imported",
            "该资源已有下载任务且已进入导入流程",
            {"task_id": conflict_task_id},
        )
    return DownloadRequestCreateResponse(
        task=DownloadTaskResource.from_model(task),
        created=created,
    )


def create_request(
    payload: DownloadRequestCreateRequest,
    *,
    respect_quota_cooldown: bool = False,
) -> DownloadRequestCreateResponse:
    inferred_source_kind = infer_candidate_source_kind(payload.candidate.source_uri)
    client = _resolve_client(payload, source_kind=inferred_source_kind)
    movie_number = validate_non_empty(
        payload.movie_number,
        "invalid_download_request_movie_number",
        "movie_number cannot be empty",
    )
    existing_movie = find_movie_by_number(movie_number)
    if existing_movie is not None:
        movie_number = existing_movie.movie_number
    source_uri = validate_non_empty(
        payload.candidate.source_uri,
        "invalid_download_request_candidate",
        "candidate source_uri cannot be empty",
    )
    candidate_title = validate_non_empty(
        payload.candidate.title,
        "invalid_download_request_candidate",
        "candidate title cannot be empty",
    )
    resolved = resolve_candidate_download_source(source_uri)
    # 省略 client_id 且代理链接重定向后改变了实际协议（如 HTTP -> eD2k）时，按实际协议重选兼容下载器。
    if payload.client_id is None and resolved.kind != inferred_source_kind:
        client = _resolve_client(payload, source_kind=resolved.kind)
    ensure_client_supports_source_kind(client, resolved.kind)
    display_name = _provider_display_name(
        movie_number, resource_suffix(resolved.resource_key)
    )
    ensure_source_not_blacklisted(resolved.resource_key)
    if respect_quota_cooldown and is_client_quota_exhausted(client):
        raise quota_exhausted_error(client)
    record, remote_task = _submit_source(
        client,
        movie_number=movie_number,
        indexer_name=payload.candidate.indexer_name,
        title=candidate_title,
        release_title=payload.candidate.release_title,
        description=payload.candidate.description,
        source_uri=resolved.source_uri,
        info_hash=resolved.info_hash,
        source_kind=resolved.kind,
        resource_key=resolved.resource_key,
        display_name=display_name,
        torrent_bytes=_submission_torrent_bytes(client, resolved),
    )
    return _persist_task(
        client=client,
        remote_task=remote_task,
        record=record,
        task_fields={
            "movie": movie_number,
            "name": remote_task.name or display_name,
            "state": remote_task.state,
            "progress": remote_task.progress,
            "completed_source_ref": remote_task.completed_source_ref,
        },
        clear_replacement_movie_number=movie_number,
    )


def create_manual_request(
    *,
    client_id: int,
    media_kind: str,
    source_uri: str | None = None,
    source_kind: str | None = None,
    torrent_bytes: bytes | None = None,
    movie_number: str | None = None,
    collection_id: int | None = None,
    display_name: str | None = None,
    delete_source_after_import: bool = False,
    respect_quota_cooldown: bool = False,
    record_indexer_name: str | None = None,
    record_source_kind: DownloadSourceKind | None = None,
    record_release_title: str | None = None,
    record_description: str | None = None,
) -> DownloadRequestCreateResponse:
    """用户手动提交磁力链或上传种子；不经过索引器，下载器必选。"""
    if media_kind not in {"jav", "video"}:
        raise ApiError(422, "invalid_media_kind", "无效的媒体类型")
    movie_number = resolve_manual_movie_number(movie_number) if media_kind == "jav" else None
    client = require_client(client_id)
    if collection_id is not None:
        if media_kind != "video":
            raise ApiError(
                422, "invalid_collection", "jav import does not support collection_id"
            )
        if VideoCollection.get_or_none(VideoCollection.id == collection_id) is None:
            raise ApiError(
                404,
                "video_collection_not_found",
                "视频合集不存在",
                {"collection_id": collection_id},
            )

    resolved = resolve_manual_download_source(
        source_uri or "",
        source_kind=source_kind,
        torrent_bytes=torrent_bytes,
    )
    ensure_client_supports_source_kind(client, resolved.kind)
    ensure_source_not_blacklisted(resolved.resource_key)

    existing_task_id = (
        DownloadSubmissionRecord.select(DownloadSubmissionRecord.task_id)
        .where(
            (DownloadSubmissionRecord.client_id == client.id)
            & (DownloadSubmissionRecord.resource_key == resolved.resource_key)
            & (DownloadSubmissionRecord.task_id.is_null(False))
        )
        .order_by(DownloadSubmissionRecord.id.desc())
        .scalar()
    )
    if existing_task_id is not None:
        existing_task = DownloadTask.get_or_none(DownloadTask.id == existing_task_id)
        if (
            existing_task is not None
            and existing_task.import_status != IMPORT_STATUS_PENDING
        ):
            raise ApiError(
                409,
                "download_task_already_imported",
                "该资源已有下载任务且已进入导入流程",
                {"task_id": existing_task.id},
            )
    if respect_quota_cooldown and is_client_quota_exhausted(client):
        raise quota_exhausted_error(client)

    requested_name = (display_name or "").strip()[:255]
    base_name = (
        requested_name
        or resolved.display_name
        or movie_number
        or resource_suffix(resolved.resource_key)
    )
    provider_display_name = _provider_display_name(
        base_name, resource_suffix(resolved.resource_key)
    )
    record, remote_task = _submit_source(
        client,
        movie_number=movie_number or "",
        indexer_name=(record_indexer_name or "").strip() or "manual",
        title=base_name,
        release_title=record_release_title if record_release_title is not None else resolved.display_name,
        description=record_description,
        source_uri=resolved.source_uri,
        info_hash=resolved.info_hash,
        source_kind=resolved.kind,
        record_source_kind=record_source_kind,
        resource_key=resolved.resource_key,
        display_name=provider_display_name,
        torrent_bytes=_submission_torrent_bytes(client, resolved),
    )
    return _persist_task(
        client=client,
        remote_task=remote_task,
        record=record,
        task_fields={
            "movie": movie_number,
            "media_kind": media_kind,
            "collection_id": collection_id,
            "delete_source_after_import": bool(delete_source_after_import),
            "name": remote_task.name or provider_display_name,
            "state": remote_task.state,
            "progress": remote_task.progress,
            "completed_source_ref": remote_task.completed_source_ref,
        },
        clear_replacement_movie_number=movie_number if media_kind == "jav" else None,
        reject_non_pending=True,
        requested_display_name=requested_name,
    )
