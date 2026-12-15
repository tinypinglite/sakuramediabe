"""Provider-neutral helpers shared by the downloads services."""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from src.common.errors import ApiError
from src.common.runtime_time import to_db_utc_naive, utc_now_for_db
from src.model import (
    DownloadClient,
    DownloadResourceBlacklist,
    DownloadTask,
    Indexer,
    IndexerDownloadClient,
    MediaLibrary,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    DownloadClientHandle,
    DownloadSourceKind,
    ProviderOperationError,
    ProviderUnavailableError,
    RemoteDownloadTask,
)
from src.service.helpers import require_by_id, resolve_sort
from src.service.playback.provider_helpers import library_handle_for, provider_error

DOWNLOAD_STATES = {"queued", "downloading", "completed", "failed"}
PROVIDER_QUOTA_EXCEEDED_CODE = "provider_quota_exceeded"
DEFAULT_QUOTA_COOLDOWN = timedelta(hours=1)
# 单次自动冷却上限 24 小时：按日重置精确对齐次日零点，按月配额耗尽后也允许每日复探或手动恢复。
MAX_QUOTA_COOLDOWN = timedelta(hours=24)
TASK_SORT_FIELDS = {
    "created_at:desc": (DownloadTask.created_at.desc(), DownloadTask.id.desc()),
    "created_at:asc": (DownloadTask.created_at.asc(), DownloadTask.id.asc()),
    "updated_at:desc": (DownloadTask.updated_at.desc(), DownloadTask.id.desc()),
    "updated_at:asc": (DownloadTask.updated_at.asc(), DownloadTask.id.asc()),
    "progress:desc": (DownloadTask.progress.desc(), DownloadTask.id.desc()),
    "progress:asc": (DownloadTask.progress.asc(), DownloadTask.id.asc()),
}


def require_client(client_id: int) -> DownloadClient:
    return require_by_id(
        DownloadClient,
        client_id,
        "download_client",
        error_message="Download client not found",
        error_details_key="client_id",
    )


def require_task(task_id: int) -> DownloadTask:
    return require_by_id(
        DownloadTask,
        task_id,
        "download_task",
        error_message="Download task not found",
        error_details_key="task_id",
    )


def download_client_handle(client: DownloadClient) -> DownloadClientHandle:
    return DownloadClientHandle(
        client_id=client.id,
        library=library_handle_for(client.library),
        provider_config=deepcopy(client.provider_config or {}),
    )


def download_provider(client: DownloadClient):
    try:
        return MEDIA_PROVIDER_REGISTRY.download_for(download_client_handle(client))
    except ProviderUnavailableError as exc:
        raise ApiError(
            503,
            "provider_not_installed",
            "媒体提供方未安装",
            {"provider_key": client.library.provider_key},
        ) from exc
    except ProviderOperationError as exc:
        raise provider_error(exc) from exc


def validate_non_empty(value: str, code: str, message: str) -> str:
    normalized = (value or "").strip()
    if not normalized:
        raise ApiError(422, code, message)
    return normalized


def validate_remote_download_task(remote_task: object) -> RemoteDownloadTask:
    if not isinstance(remote_task, RemoteDownloadTask):
        raise ApiError(502, "provider_invalid_response", "下载提供方返回了无效任务")
    if remote_task.state == "completed" and not remote_task.completed_source_ref:
        raise ApiError(502, "provider_invalid_response", "已完成下载缺少来源引用")
    return remote_task


def list_indexer_clients(indexer: Indexer) -> list[DownloadClient]:
    return [
        link.download_client
        for link in (
            IndexerDownloadClient.select(
                IndexerDownloadClient, DownloadClient, MediaLibrary
            )
            .join(DownloadClient)
            .join(MediaLibrary)
            .where(IndexerDownloadClient.indexer == indexer.id)
            .order_by(IndexerDownloadClient.id.asc())
        )
    ]


def resolve_preferred_client(clients: Sequence[DownloadClient]) -> DownloadClient:
    if not clients:
        raise ApiError(
            422,
            "download_request_client_resolution_failed",
            "Indexer has no bound download clients",
        )
    return clients[0]


def resolve_compatible_clients(
    clients: Sequence[DownloadClient],
    source_kind: DownloadSourceKind | None,
) -> tuple[bool, DownloadClient, list[DownloadClient]]:
    """按下载器声明的协议能力筛选兼容客户端；无兼容项时回退首选客户端以便展示原因。"""
    if source_kind is not None:
        compatible = [
            client
            for client in clients
            if source_kind
            in MEDIA_PROVIDER_REGISTRY.supported_source_kinds(
                client.library.provider_key
            )
        ]
        if compatible:
            return True, compatible[0], compatible
    return False, resolve_preferred_client(clients), list(clients)


def ensure_client_supports_source_kind(
    client: DownloadClient,
    source_kind: DownloadSourceKind,
) -> None:
    if source_kind not in MEDIA_PROVIDER_REGISTRY.supported_source_kinds(
        client.library.provider_key
    ):
        raise ApiError(
            422,
            "download_source_unsupported",
            "当前下载器不支持该来源类型",
            {"source_kind": source_kind},
        )


def ensure_source_not_blacklisted(resource_key: str | None) -> None:
    if (
        resource_key
        and DownloadResourceBlacklist.select()
        .where(DownloadResourceBlacklist.resource_key == resource_key)
        .exists()
    ):
        raise ApiError(422, "download_source_blacklisted", "该资源已被拉黑")


def require_indexer(indexer_name: str) -> Indexer:
    normalized = (indexer_name or "").strip()
    indexer = Indexer.get_or_none(Indexer.name == normalized) if normalized else None
    if indexer is None:
        raise ApiError(
            422,
            "download_request_indexer_not_found",
            "Indexer not found",
            {"indexer_name": normalized or indexer_name},
        )
    return indexer


def normalize_state_filters(
    values: list[str] | None,
    *,
    field_name: str,
    allowed_values: set[str] = DOWNLOAD_STATES,
) -> set[str] | None:
    if not values:
        return None
    normalized: set[str] = set()
    for value in values:
        item = (value or "").strip().lower()
        if not item:
            continue
        if item not in allowed_values:
            raise ApiError(
                422,
                "invalid_download_task_filter",
                f"Invalid {field_name}",
                {field_name: value},
            )
        normalized.add(item)
    return normalized or None


def resolve_task_sort(value: str | None) -> Sequence:
    return resolve_sort(
        value,
        TASK_SORT_FIELDS,
        default_key="created_at:desc",
        error_code="invalid_download_task_filter",
    )


def is_download_complete(state: str) -> bool:
    return state == "completed"


def resolve_quota_cooldown_until(
    reset_at: datetime | None,
    *,
    now: datetime | None = None,
) -> datetime:
    current = to_db_utc_naive(now) if now is not None else utc_now_for_db()
    if reset_at is not None:
        target = to_db_utc_naive(reset_at)
        if target > current:
            return min(target, current + MAX_QUOTA_COOLDOWN)
    return current + DEFAULT_QUOTA_COOLDOWN


def is_client_quota_exhausted(
    client: DownloadClient,
    *,
    now: datetime | None = None,
) -> bool:
    until = client.quota_exhausted_until
    if until is None:
        return False
    current = to_db_utc_naive(now) if now is not None else utc_now_for_db()
    return until > current


def mark_client_quota_exhausted(
    client: DownloadClient,
    *,
    reason: str | None = None,
    reset_at: datetime | None = None,
    now: datetime | None = None,
) -> datetime:
    until = resolve_quota_cooldown_until(reset_at, now=now)
    normalized_reason = ((reason or "").strip()[:255] or None)
    DownloadClient.update(
        quota_exhausted_until=until,
        quota_exhausted_reason=normalized_reason,
    ).where(DownloadClient.id == client.id).execute()
    client.quota_exhausted_until = until
    client.quota_exhausted_reason = normalized_reason
    return until


def clear_client_quota_exhausted(client: DownloadClient) -> None:
    if (
        client.quota_exhausted_until is not None
        or client.quota_exhausted_reason is not None
    ):
        DownloadClient.update(
            quota_exhausted_until=None,
            quota_exhausted_reason=None,
        ).where(DownloadClient.id == client.id).execute()
        client.quota_exhausted_until = None
        client.quota_exhausted_reason = None


def quota_exhausted_error(client: DownloadClient) -> ApiError:
    details: dict[str, object] = {"client_id": client.id}
    if client.quota_exhausted_until is not None:
        details["reset_at"] = client.quota_exhausted_until.replace(
            tzinfo=timezone.utc
        ).isoformat()
    return ApiError(
        429,
        PROVIDER_QUOTA_EXCEEDED_CODE,
        client.quota_exhausted_reason or "下载器离线配额已用尽，请稍后再试",
        details,
    )
