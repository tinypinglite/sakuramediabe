"""Reconcile provider download snapshots into the host task ledger."""

from __future__ import annotations

from datetime import timedelta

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
# 连续缺席超过确认窗（同步每分钟一轮，5 分钟即连续 5 轮）才允许删除。
REMOTE_MISS_CONFIRM_SECONDS = 5 * 60
UNSEEN_TASK_GRACE_SECONDS = 15 * 60
# 活跃任务的 remote_seen_at 刷新节流间隔：远小于 5 分钟确认窗（仍留足 ≥3 分钟缺席余量），
# 避免无变化的活跃任务每分钟都触发写盘。
REMOTE_SEEN_REFRESH_INTERVAL_SECONDS = 2 * 60
# 任务超过该时长仍未完成（远端仍报 queued / downloading）即判为失败。每次同步都
# 按 created_at 重新判定，远端状态无法把它覆盖回去；72 小时给慢速种子留足时间。
TASK_TIMEOUT_SECONDS = 72 * 60 * 60
_SYNCABLE_STATES = ("queued", "downloading")


def _mark_remote_seen(client_id: int, remote_ids: set[str], *, seen_at) -> None:
    """批量刷新本轮快照中活跃任务的 remote_seen_at。

    只更新仍参与幽灵任务对账的 queued / downloading 行，不触碰已终态行，
    并按节流窗跳过刚刷新过的行；同时不触碰 updated_at，保留"最近一次字段变化"语义。
    """
    if not remote_ids:
        return
    refresh_cutoff = seen_at - timedelta(seconds=REMOTE_SEEN_REFRESH_INTERVAL_SECONDS)
    DownloadTask.update(remote_seen_at=seen_at).where(
        (DownloadTask.client == client_id)
        & DownloadTask.state.in_(_SYNCABLE_STATES)
        & DownloadTask.remote_id.in_(tuple(sorted(remote_ids)))
        & (
            DownloadTask.remote_seen_at.is_null(True)
            | (DownloadTask.remote_seen_at <= refresh_cutoff)
        )
    ).execute()


def _prune_ghost_tasks(client_id: int, remote_ids: set[str], *, now=None) -> int:
    """删除确认已消失的非终态台账行，判据必须保守。

    只清理仍与远端生命周期绑定的 queued / downloading 行：completed / failed
    是宿主持久台账，由用户手动删除终结，远端快照无权裁决；导入在途
    （import_status=running）的行绝不删除。单次远端快照缺席不算数（分页漂移、
    注册延迟、抓取时序竞态都可能造成假阴性）：从未出现过且已过注册宽限，或
    出现过但连续缺席超过确认窗，才允许删除。
    """
    if not remote_ids:
        return 0
    current = now or utc_now_for_db()
    confirm_cutoff = current - timedelta(seconds=REMOTE_MISS_CONFIRM_SECONDS)
    unseen_cutoff = current - timedelta(seconds=UNSEEN_TASK_GRACE_SECONDS)
    query = DownloadTask.delete().where(
        (DownloadTask.client == client_id)
        & DownloadTask.state.in_(_SYNCABLE_STATES)
        & (DownloadTask.import_status != IMPORT_STATUS_RUNNING)
        & (
            (
                DownloadTask.remote_seen_at.is_null(True)
                & (DownloadTask.created_at < unseen_cutoff)
            )
            | (
                DownloadTask.remote_seen_at.is_null(False)
                & (DownloadTask.remote_seen_at < confirm_cutoff)
            )
        )
    )
    query = query.where(DownloadTask.remote_id.not_in(list(remote_ids)))
    return query.execute()


def sync_client(client_id: int, *, provider_factory=None) -> DownloadClientSyncResponse:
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
    existing_by_remote_id = (
        {
            task.remote_id: task
            for task in DownloadTask.select().where(
                (DownloadTask.client == client)
                & DownloadTask.remote_id.in_(tuple(sorted(remote_ids)))
            )
        }
        if remote_ids
        else {}
    )
    updated_count = unchanged_count = 0
    for remote_task in validated_tasks:
        task = existing_by_remote_id.get(remote_task.remote_id)
        if task is None:
            # 只跟踪宿主提交并已登记的任务，不把下载器里的外部任务带入自动导入链路。
            unchanged_count += 1
            continue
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
            (DownloadTask.progress, remote_task.progress),
            (DownloadTask.completed_source_ref, remote_task.completed_source_ref),
        ):
            if getattr(task, field.name) != value:
                setattr(task, field.name, value)
                changed.append(field)
        if changed:
            if state in _SYNCABLE_STATES:
                task.remote_seen_at = synced_at
                changed.append(DownloadTask.remote_seen_at)
            task.save(only=changed)
            updated_count += 1
        else:
            unchanged_count += 1

    _mark_remote_seen(client.id, remote_ids, seen_at=synced_at)
    if remote_tasks:
        removed_count = _prune_ghost_tasks(client.id, remote_ids, now=synced_at)
    else:
        removed_count = 0
        logger.warning(
            "Download provider returned an empty task snapshot; skip task pruning client_id={}",
            client.id,
        )
    return DownloadClientSyncResponse(
        client_id=client.id,
        scanned_count=len(remote_tasks),
        created_count=0,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        removed_count=removed_count,
    )


def sync_all_clients(*, provider_factory=None) -> dict[str, object]:
    summary: dict[str, object] = {
        "total_clients": 0,
        "scanned_count": 0,
        "created_count": 0,
        "updated_count": 0,
        "unchanged_count": 0,
        "removed_count": 0,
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
    logger.info("Download task sync started clients={}", len(clients))
    for client in clients:
        summary["total_clients"] += 1
        try:
            result = sync_client(client.id, provider_factory=provider_factory)
        except Exception as exc:
            logger.warning(
                "Download task sync failed client_id={} detail={}", client.id, exc
            )
            summary["failed_count"] += 1
            summary["failed_client_ids"].append(client.id)
            continue
        logger.info(
            "Download task sync client finished client_id={} scanned={} updated={} removed={}",
            client.id,
            result.scanned_count,
            result.updated_count,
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


def enqueue_auto_imports() -> dict[str, int]:
    recovered_count = import_task_service.recover_interrupted_downloads()
    queued_count = 0
    tasks_by_library: dict[int, list[DownloadTask]] = {}
    for task in DownloadTask.select().where(
        (DownloadTask.state == "completed")
        & (DownloadTask.completed_source_ref.is_null(False))
        & (DownloadTask.import_status == IMPORT_STATUS_PENDING)
        # 普通视频没有番号，按 media_kind 进入导入；JAV 无番号只可能是历史外部任务，继续跳过。
        & ((DownloadTask.media_kind != "jav") | (DownloadTask.movie.is_null(False)))
    ).order_by(DownloadTask.id.asc()):
        tasks_by_library.setdefault(task.client.library_id, []).append(task)
    logger.info(
        "Download task auto import started pending_tasks={} libraries={} recovered={}",
        sum(len(tasks) for tasks in tasks_by_library.values()),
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
