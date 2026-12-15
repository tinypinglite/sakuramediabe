"""基于 BackgroundTaskRun 的持久任务队列内核。

pending 的 BackgroundTaskRun 行即队列元素，四个原语：

- ``enqueue``：建 pending 行并占 mutex。mutex_key 唯一索引保证同 task_key 最多一个
  pending/running 行，scheduled 触发的 coalesce（积压即丢弃）由此天然成立；
- ``claim_next``：``FOR UPDATE SKIP LOCKED`` 领取最早到期的 pending 行，置 running
  并发放租约；
- ``renew_leases``：执行中由 worker 周期续租；
- ``recover_expired_leases``：租约过期即回收。

所有 task_run 都是队列托管行；scheduled_at 记录进入队列的时间。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

from peewee import IntegrityError, fn

from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import BackgroundTaskRun
from src.model.base import get_database
from src.service.system.activity import task_runs

# 与 APS 现有互斥命名空间保持一致。
QUEUE_MUTEX_PREFIX = "aps:"
DEFAULT_LEASE_SECONDS = 300
LEASE_EXPIRED_ERROR_MESSAGE = "任务租约过期，执行进程已中断，任务按失败回收"
INTERRUPTED_ERROR_MESSAGE = "任务执行进程重启，执行已中断"


class LaneWakeup:
    """按 lane 维护单调版本号唤醒信号，避免多 worker 线程清空 Event 造成信号丢失。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._version = 0

    def snapshot(self) -> int:
        with self._cond:
            return self._version

    def notify(self) -> None:
        with self._cond:
            self._version += 1
            self._cond.notify_all()

    def wait_for_change(
        self,
        seen_version: int,
        *,
        timeout: float,
        stop_event: threading.Event,
    ) -> None:
        with self._cond:
            if self._version != seen_version or stop_event.is_set():
                return
            self._cond.wait(timeout=timeout)


_DEFAULT_LANE = "default"
_LANE_WAKEUPS_LOCK = threading.Lock()
_LANE_WAKEUPS: dict[str, LaneWakeup] = {}
_LANE_RESOLVER: Callable[[str], str] | None = None


def register_lane_resolver(resolver: Callable[[str], str]) -> None:
    """由调度注册表在启动期注入 task_key -> lane 解析器，避免 service 反向依赖 scheduler。"""
    global _LANE_RESOLVER
    _LANE_RESOLVER = resolver


def get_lane_wakeup(lane: str) -> LaneWakeup:
    with _LANE_WAKEUPS_LOCK:
        wakeup = _LANE_WAKEUPS.get(lane)
        if wakeup is None:
            wakeup = LaneWakeup()
            _LANE_WAKEUPS[lane] = wakeup
        return wakeup


def notify_lane_work(task_key: str) -> None:
    """唤醒负责该 task_key 的 worker 领取道；未注册解析器时默认唤醒 default 道。"""
    lane = _LANE_RESOLVER(task_key) if _LANE_RESOLVER is not None else _DEFAULT_LANE
    get_lane_wakeup(lane).notify()


def wake_all_lanes() -> None:
    """唤醒所有已创建的 lane（供 worker 停机快速退出使用）。"""
    with _LANE_WAKEUPS_LOCK:
        wakeups = tuple(_LANE_WAKEUPS.values())
    for wakeup in wakeups:
        wakeup.notify()


class TaskQueueConflictError(RuntimeError):
    """入队冲突：同 task_key 已有 pending/running 行持有 mutex。"""

    def __init__(
        self,
        task_key: str,
        blocking_task_run_id: int | None,
        *,
        blocking_task_run: BackgroundTaskRun | None = None,
    ):
        super().__init__(f"task_queue_conflict task_key={task_key}")
        self.task_key = task_key
        self.blocking_task_run_id = blocking_task_run_id
        self.blocking_task_run = blocking_task_run


def build_mutex_key(task_key: str) -> str:
    return f"{QUEUE_MUTEX_PREFIX}{task_key}"


def enqueue(
    *,
    task_key: str,
    trigger_type: str,
    task_name: str | None = None,
    scope_key: str | None = None,
    params: dict[str, Any] | None = None,
    conflict: str = "skip",
) -> BackgroundTaskRun | None:
    """入队一次执行。conflict="skip" 返回 None（scheduled 的 coalesce 语义），
    conflict="raise" 抛 TaskQueueConflictError 并带上阻塞方 run（manual 用）。"""
    if conflict not in ("skip", "raise"):
        raise ValueError(f"unsupported_conflict_policy: {conflict}")
    mutex_key = build_mutex_key(task_key)
    # 先按唯一索引做只读预检，避免定时任务重叠触发时反复制造 UniqueViolation 回滚与 PG 报错日志；
    # 并发竞态仍由下方唯一约束兜底。
    blocking = task_runs.find_task_run_by_mutex_key(mutex_key)
    if blocking is not None:
        if conflict == "skip":
            return None
        raise TaskQueueConflictError(
            task_key,
            blocking.id,
            blocking_task_run=blocking,
        )
    try:
        return task_runs.create_task_run(
            task_key=task_key,
            task_name=task_name,
            trigger_type=trigger_type,
            state="pending",
            mutex_key=mutex_key,
            scope_key=scope_key,
            params=params,
        )
    except IntegrityError:
        if conflict == "skip":
            return None
        blocking = task_runs.find_task_run_by_mutex_key(mutex_key)
        raise TaskQueueConflictError(
            task_key,
            blocking.id if blocking is not None else None,
            blocking_task_run=blocking,
        ) from None


def claim_next(
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    include_task_keys: set[str] | None = None,
    exclude_task_keys: set[str] | None = None,
) -> BackgroundTaskRun | None:
    """领取最早到期的队列行并置 running + 租约；无可领取行返回 None。

    SKIP LOCKED 保证多 worker 并发领取互不阻塞、也不会重复领取同一行。
    include/exclude 供并发道（lane）按 task_key 划分领取范围。
    带 ``scope_key`` 的行按 scope 串行：同 scope 已有 running 时保持 pending 排队，
    不同 scope 不受影响。
    """
    current = utc_now_for_db()
    conditions = [
        BackgroundTaskRun.state == "pending",
        BackgroundTaskRun.scheduled_at.is_null(False),
        BackgroundTaskRun.scheduled_at <= current,
    ]
    if include_task_keys is not None:
        if not include_task_keys:
            return None
        conditions.append(BackgroundTaskRun.task_key.in_(tuple(include_task_keys)))
    if exclude_task_keys:
        conditions.append(
            BackgroundTaskRun.task_key.not_in(tuple(exclude_task_keys))
        )
    # 同 scope 已有 running 行时，后续 pending 行保持排队；不同 scope 可继续领取。
    active_scope = BackgroundTaskRun.alias("active_scope")
    conditions.append(
        ~fn.EXISTS(
            active_scope.select(active_scope.id).where(
                (active_scope.state == "running")
                & (active_scope.scope_key == BackgroundTaskRun.scope_key)
            )
        )
    )
    candidate = (
        BackgroundTaskRun.select(BackgroundTaskRun.id)
        .where(*conditions)
        .order_by(BackgroundTaskRun.id.asc())
        .limit(1)
        .for_update("FOR UPDATE SKIP LOCKED")
    )
    try:
        with get_database().atomic():
            claimed = list(
                BackgroundTaskRun.update(
                    state="running",
                    started_at=fn.COALESCE(BackgroundTaskRun.started_at, current),
                    lease_expires_at=current + timedelta(seconds=lease_seconds),
                    updated_at=current,
                )
                .where(BackgroundTaskRun.id.in_(candidate))
                .returning(BackgroundTaskRun)
                .execute()
            )
    except IntegrityError:
        # 两个 worker 同时领取同一 scope 时，部分唯一索引只允许一个 running。
        # 落败者本轮放弃，下一轮会因 NOT EXISTS 过滤掉该行。
        return None
    if not claimed:
        return None
    return claimed[0]


def renew_leases(
    task_run_ids: Iterable[int],
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> int:
    run_ids = list(task_run_ids)
    if not run_ids:
        return 0
    current = utc_now_for_db()
    return (
        BackgroundTaskRun.update(
            lease_expires_at=current + timedelta(seconds=lease_seconds),
            updated_at=current,
        )
        .where(
            BackgroundTaskRun.id.in_(run_ids),
            BackgroundTaskRun.state == "running",
        )
        .execute()
    )


def recover_interrupted_runs() -> list[BackgroundTaskRun]:
    """单 APS 启动时回收旧进程遗留任务，必须在领取线程启动前调用。"""
    with get_database().atomic():
        interrupted = list(
            BackgroundTaskRun.select()
            .where(
                BackgroundTaskRun.state == "running",
                BackgroundTaskRun.scheduled_at.is_null(False),
            )
            .order_by(BackgroundTaskRun.id.asc())
            .for_update()
        )
        message = translate(
            "system.queue.interrupted_on_restart",
            default=INTERRUPTED_ERROR_MESSAGE,
        )
        for task_run in interrupted:
            task_runs.fail_locked_task_run(
                task_run,
                error_message=message,
            )
        return interrupted


def recover_expired_leases(
    *, error_message: str | None = None
) -> list[BackgroundTaskRun]:
    """在单个 PostgreSQL 事务内锁定并回收租约过期的 running 行。

    固定一次 ``now``，候选通过 ``FOR UPDATE SKIP LOCKED`` 领取（PG READ COMMITTED
    下若行在等锁期被更新会重检 WHERE）；heartbeat 先持锁/续租则本轮跳过，recovery
    先持锁则 heartbeat 的 state 条件更新为 0。领域侧联动仍由调用方处理。
    """
    message = error_message or translate(
        "system.queue.lease_expired",
        default=LEASE_EXPIRED_ERROR_MESSAGE,
    )
    current = utc_now_for_db()
    recovered: list[BackgroundTaskRun] = []
    with get_database().atomic():
        candidates = (
            BackgroundTaskRun.select()
            .where(
                BackgroundTaskRun.state == "running",
                BackgroundTaskRun.lease_expires_at.is_null(False),
                BackgroundTaskRun.lease_expires_at < current,
            )
            .order_by(BackgroundTaskRun.id.asc())
            .for_update("FOR UPDATE SKIP LOCKED")
        )
        for task_run in candidates:
            if task_runs.fail_locked_task_run(task_run, error_message=message):
                recovered.append(task_run)
    return recovered
