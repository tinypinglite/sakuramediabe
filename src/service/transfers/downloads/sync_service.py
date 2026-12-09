"""Reconcile provider download snapshots into the host task ledger."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from loguru import logger

from src.common.errors import ApiError
from src.common.media_import_status import IMPORT_STATUS_PENDING, IMPORT_STATUS_RUNNING
from src.common.runtime_time import utc_now_for_db
from src.model import DownloadClient, DownloadTask
from src.plugins.provider_protocol import ProviderOperationError
from src.schema.transfers.downloads import DownloadClientSyncResponse
from src.service.playback.provider_helpers import provider_error
from src.service.transfers.downloads.common import (
    download_provider,
    require_client,
    validate_remote_download_task,
)
from src.service.transfers.imports import task_service as import_task_service

# 幽灵任务清理的保守判据（模块常量，暂不开放配置）。
# 单次远端快照缺席不足以判定任务已删除：分页漂移、任务注册可见性延迟、与提交
# 落库的时序竞态都会造成假阴性。从未出现过的任务先给注册宽限；出现过的任务必须
# 在非空快照中连续缺席超过确认窗（5 分钟）才允许删除。
REMOTE_MISS_CONFIRM_SECONDS = 5 * 60
UNSEEN_TASK_GRACE_SECONDS = 15 * 60
# 慢速下载进度落库最小变化幅度（1%）：避免 qB 浮点进度细微波动导致每分钟写盘。
PROGRESS_PERSIST_MIN_DELTA = 0.01
# 任务超过该时长仍未完成（远端仍报 queued / downloading）即判为失败。每次同步都
# 按 created_at 重新判定，远端状态无法把它覆盖回去；72 小时给慢速种子留足时间。
TASK_TIMEOUT_SECONDS = 72 * 60 * 60
_SYNCABLE_STATES = ("queued", "downloading")

# 反向缺席追踪：常态（任务在远端存在）零写盘；仅在非空快照中缺席时记录首次缺席时刻。
# 进程重启后清空相当于重置 5 分钟宽限，只会更保守而不会误删。
_REMOTE_MISSED_LOCK = Lock()
_REMOTE_MISSED_SINCE: dict[tuple[int, int], datetime] = {}


@dataclass(frozen=True)
class _ClientSyncOutcome:
    response: DownloadClientSyncResponse
    state_changed_count: int
    completed_count: int


def reset_remote_miss_tracker() -> None:
    """清空内存缺席追踪表（供测试隔离使用）。"""
    with _REMOTE_MISSED_LOCK:
        _REMOTE_MISSED_SINCE.clear()


def _clear_client_remote_misses(client_id: int) -> None:
    """远端返回空快照时清空该下载器的缺席计时，避免空快照结束后被单次缺席误删。"""
    with _REMOTE_MISSED_LOCK:
        for key in [key for key in _REMOTE_MISSED_SINCE if key[0] == client_id]:
            del _REMOTE_MISSED_SINCE[key]


def _should_persist_progress(previous: float, current: float) -> bool:
    if previous == current:
        return False
    if previous == 0.0 or current in (0.0, 1.0):
        return True
    return abs(current - previous) >= PROGRESS_PERSIST_MIN_DELTA


def _mark_remote_seen_once(task_ids: list[int], *, seen_at: datetime) -> None:
    """仅对从未在远端出现过的活跃任务补写一次 remote_seen_at，后续持续出现零写入。"""
    if not task_ids:
        return
    DownloadTask.update(remote_seen_at=seen_at).where(
        DownloadTask.id.in_(task_ids),
        DownloadTask.remote_seen_at.is_null(True),
    ).execute()


def _prune_ghost_tasks(
    client_id: int,
    remote_ids: set[str],
    *,
    now=None,
    missing_candidates: list[DownloadTask] | None = None,
) -> int:
    """删除确认已消失的非终态台账行，判据必须保守。

    只清理仍与远端生命周期绑定的 queued / downloading 行：completed / failed
    是宿主持久台账，由用户手动删除终结，远端快照无权裁决；导入在途
    （import_status=running）的行绝不删除。单次远端快照缺席不算数（分页漂移、
    注册延迟、抓取时序竞态都可能造成假阴性）：从未出现过且已过注册宽限，或
    出现过且在本进程连续缺席超过确认窗，才允许删除。
    """
    if not remote_ids:
        return 0
    current = now or utc_now_for_db()
    confirm_cutoff = current - timedelta(seconds=REMOTE_MISS_CONFIRM_SECONDS)
    unseen_cutoff = current - timedelta(seconds=UNSEEN_TASK_GRACE_SECONDS)
    if missing_candidates is None:
        missing_tasks = list(
            DownloadTask.select(
                DownloadTask.id,
                DownloadTask.created_at,
                DownloadTask.remote_seen_at,
            ).where(
                (DownloadTask.client == client_id)
                & DownloadTask.state.in_(_SYNCABLE_STATES)
                & (DownloadTask.import_status != IMPORT_STATUS_RUNNING)
                & DownloadTask.remote_id.not_in(tuple(sorted(remote_ids)))
            )
        )
    else:
        missing_tasks = missing_candidates
    missing_ids = {task.id for task in missing_tasks}
    prune_ids: list[int] = []
    with _REMOTE_MISSED_LOCK:
        # 清理本下载器已重新出现或已终态的残留键，避免字典长期增长。
        stale_keys = [
            key
            for key in _REMOTE_MISSED_SINCE
            if key[0] == client_id and key[1] not in missing_ids
        ]
        for key in stale_keys:
            del _REMOTE_MISSED_SINCE[key]

        for task in missing_tasks:
            if task.remote_seen_at is None:
                if task.created_at is not None and task.created_at < unseen_cutoff:
                    prune_ids.append(task.id)
                continue
            key = (client_id, task.id)
            first_missed = _REMOTE_MISSED_SINCE.setdefault(key, current)
            if first_missed < confirm_cutoff:
                prune_ids.append(task.id)
                _REMOTE_MISSED_SINCE.pop(key, None)

    if not prune_ids:
        return 0
    return DownloadTask.delete().where(DownloadTask.id.in_(prune_ids)).execute()


def _sync_client_detail(
    client_id: int, *, provider_factory=None
) -> _ClientSyncOutcome:
    client = require_client(client_id)
    provider = (
        provider_factory(client)
        if provider_factory is not None
        else download_provider(client)
    )
    try:
        remote_tasks = tuple(provider.list_tasks())
    except ProviderOperationError as exc:
        logger.warning(
            "Download task sync provider error client_id={} code={} detail={}",
            client_id,
            exc.code,
            exc.safe_message,
        )
        raise provider_error(exc) from exc
    except Exception as exc:
        logger.exception("Download task sync failed client_id={} detail={}", client_id, exc)
        raise ApiError(
            502,
            "download_task_sync_failed",
            "下载提供方同步失败",
            {"client_id": client_id},
        ) from exc

    synced_at = utc_now_for_db()
    timeout_cutoff = synced_at - timedelta(seconds=TASK_TIMEOUT_SECONDS)
    validated_tasks = [validate_remote_download_task(item) for item in remote_tasks]
    remote_ids: set[str] = {item.remote_id for item in validated_tasks}
    loaded_tasks = (
        list(
            DownloadTask.select().where(
                (DownloadTask.client == client)
                & (
                    DownloadTask.remote_id.in_(tuple(sorted(remote_ids)))
                    | DownloadTask.state.in_(_SYNCABLE_STATES)
                )
            )
        )
        if remote_ids
        else []
    )
    existing_by_remote_id = {
        task.remote_id: task for task in loaded_tasks if task.remote_id in remote_ids
    }
    missing_candidates = [
        task
        for task in loaded_tasks
        if task.remote_id not in remote_ids
        and task.state in _SYNCABLE_STATES
        and task.import_status != IMPORT_STATUS_RUNNING
    ]
    updated_count = unchanged_count = state_changed_count = completed_count = 0
    first_seen_ids: list[int] = []
    for remote_task in validated_tasks:
        task = existing_by_remote_id.get(remote_task.remote_id)
        if task is None:
            # 只跟踪宿主提交并已登记的任务，不把下载器里的外部任务带入自动导入链路。
            unchanged_count += 1
            continue
        previous_state = task.state
        state = remote_task.state
        if (
            state in _SYNCABLE_STATES
            and task.import_status != IMPORT_STATUS_RUNNING
            and task.created_at is not None
            and task.created_at < timeout_cutoff
        ):
            if task.state != "failed":
                logger.info(
                    "Download task timed out client_id={} task_id={} remote_id={} created_at={}",
                    client.id,
                    task.id,
                    task.remote_id,
                    task.created_at,
                )
            state = "failed"
        changed: list = []
        for field, value in (
            (DownloadTask.name, remote_task.name),
            (DownloadTask.state, state),
            (DownloadTask.completed_source_ref, remote_task.completed_source_ref),
        ):
            if getattr(task, field.name) != value:
                setattr(task, field.name, value)
                changed.append(field)
        if changed:
            if task.progress != remote_task.progress:
                task.progress = remote_task.progress
                changed.append(DownloadTask.progress)
        elif _should_persist_progress(task.progress, remote_task.progress):
            task.progress = remote_task.progress
            changed.append(DownloadTask.progress)

        if changed:
            if state in _SYNCABLE_STATES and task.remote_seen_at is None:
                task.remote_seen_at = synced_at
                changed.append(DownloadTask.remote_seen_at)
            task.save(only=changed)
            updated_count += 1
            if state != previous_state:
                state_changed_count += 1
                if state == "completed":
                    completed_count += 1
        else:
            unchanged_count += 1
            if state in _SYNCABLE_STATES and task.remote_seen_at is None:
                first_seen_ids.append(task.id)

    _mark_remote_seen_once(first_seen_ids, seen_at=synced_at)
    if remote_tasks:
        removed_count = _prune_ghost_tasks(
            client.id,
            remote_ids,
            now=synced_at,
            missing_candidates=missing_candidates,
        )
    else:
        _clear_client_remote_misses(client.id)
        removed_count = 0
        logger.warning(
            "Download provider returned an empty task snapshot; skip task pruning client_id={}",
            client.id,
        )
    response = DownloadClientSyncResponse(
        client_id=client.id,
        scanned_count=len(remote_tasks),
        created_count=0,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        removed_count=removed_count,
    )
    return _ClientSyncOutcome(
        response=response,
        state_changed_count=state_changed_count,
        completed_count=completed_count,
    )


def sync_client(client_id: int, *, provider_factory=None) -> DownloadClientSyncResponse:
    return _sync_client_detail(client_id, provider_factory=provider_factory).response


def has_syncable_download_tasks() -> bool:
    """只读探测是否存在活跃下载任务（queued / downloading），供定时门控跳过空转。"""
    return (
        DownloadTask.select(DownloadTask.id)
        .where(DownloadTask.state.in_(_SYNCABLE_STATES))
        .exists()
    )


def sync_all_clients(*, provider_factory=None) -> dict[str, object]:
    summary: dict[str, object] = {
        "total_clients": 0,
        "scanned_count": 0,
        "created_count": 0,
        "updated_count": 0,
        "unchanged_count": 0,
        "removed_count": 0,
        "state_changed_count": 0,
        "completed_count": 0,
        "failed_count": 0,
        "failed_client_ids": [],
    }
    syncable_client_ids = {
        client_id
        for (client_id,) in DownloadTask.select(DownloadTask.client)
        .where(DownloadTask.state.in_(_SYNCABLE_STATES))
        .distinct()
        .tuples()
    }
    clients = (
        list(
            DownloadClient.select()
            .where(DownloadClient.id.in_(tuple(sorted(syncable_client_ids))))
            .order_by(DownloadClient.id.asc())
        )
        if syncable_client_ids
        else []
    )
    logger.debug("Download task sync started clients={}", len(clients))
    for client in clients:
        summary["total_clients"] += 1
        try:
            outcome = _sync_client_detail(client.id, provider_factory=provider_factory)
        except Exception as exc:
            logger.warning(
                "Download task sync failed client_id={} detail={}", client.id, exc
            )
            summary["failed_count"] += 1
            summary["failed_client_ids"].append(client.id)
            continue
        result = outcome.response
        summary["state_changed_count"] += outcome.state_changed_count
        summary["completed_count"] += outcome.completed_count
        log_fn = (
            logger.info
            if outcome.state_changed_count or result.removed_count
            else logger.debug
        )
        log_fn(
            "Download task sync client finished client_id={} scanned={} updated={} "
            "state_changed={} removed={}",
            client.id,
            result.scanned_count,
            result.updated_count,
            outcome.state_changed_count,
            result.removed_count,
        )
        for key in (
            "scanned_count",
            "created_count",
            "updated_count",
            "unchanged_count",
            "removed_count",
        ):
            summary[key] += getattr(result, key)
    return summary


def _pending_auto_import_condition():
    return (
        (DownloadTask.state == "completed")
        & (DownloadTask.completed_source_ref.is_null(False))
        & (DownloadTask.import_status == IMPORT_STATUS_PENDING)
        # 普通视频没有番号，按 media_kind 进入导入；JAV 无番号只可能是历史外部任务，继续跳过。
        & ((DownloadTask.media_kind != "jav") | (DownloadTask.movie.is_null(False)))
    )


def has_pending_auto_imports() -> bool:
    """只读探测是否存在待自动导入或需恢复的下载任务，供定时门控跳过空转。"""
    if (
        DownloadTask.select(DownloadTask.id)
        .where(_pending_auto_import_condition())
        .exists()
    ):
        return True
    return import_task_service.has_interrupted_downloads()


def enqueue_auto_imports() -> dict[str, int]:
    recovered_count = import_task_service.recover_interrupted_downloads(
        include_failed_item_retries=False
    )
    queued_count = 0
    tasks_by_library: dict[int, list[DownloadTask]] = {}
    for task in (
        DownloadTask.select()
        .where(_pending_auto_import_condition())
        .order_by(DownloadTask.id.asc())
    ):
        tasks_by_library.setdefault(task.client.library_id, []).append(task)
    pending_total = sum(len(tasks) for tasks in tasks_by_library.values())
    log_fn = logger.info if pending_total or recovered_count else logger.debug
    log_fn(
        "Download task auto import started pending_tasks={} libraries={} recovered={}",
        pending_total,
        len(tasks_by_library),
        recovered_count,
    )
    for library_id, tasks in tasks_by_library.items():
        try:
            import_task_service.enqueue_batch(tasks)
            queued_count += len(tasks)
            logger.info(
                "Download task auto import enqueued library_id={} tasks={}",
                library_id,
                len(tasks),
            )
        except ApiError as exc:
            logger.warning(
                "Skip auto import task_ids={} code={} detail={}",
                [task.id for task in tasks],
                exc.code,
                exc.details,
            )
    return {"queued_count": queued_count, "recovered_count": recovered_count}
