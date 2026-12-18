"""任务队列 worker（任务架构 Wave 1）：领取并执行队列托管的 task_run。

跑在 APS 进程内：N 条领取线程 + 1 条 housekeeper 线程。
- 领取线程：``claim_next`` 拿到行后按统一 JobDefinition 解析 executor，
  经 ``run_task(task_run_id=...)`` 复用同一行执行；
- housekeeper：为在飞行的 run 续租；回收租约过期的队列行并联动业务恢复钩子。
"""

from __future__ import annotations

import threading
from contextlib import nullcontext

from loguru import logger

from src.config.config import settings
from src.config.optional_services import job_disabled_reason
from src.model import BackgroundTaskRun
from src.model.base import ensure_database_ready
from src.scheduler.contracts import JobExecutionError
from src.scheduler.registry import (
    LANE_CONCURRENCY,
    LANE_DEFAULT,
    all_task_definitions,
    get_task_definition,
    lane_task_keys,
    non_default_lane_task_keys,
    recover_business_states,
)
from src.service.system import job_service, task_queue_service
from src.service.system.activity import task_execution, task_runs
from src.service.system.task_queue_service import DEFAULT_LEASE_SECONDS

# 进程内新任务通过 LaneWakeup 毫秒级即时唤醒；此处 15s 仅作为跨进程 CLI 插队兜底。
CLAIM_POLL_INTERVAL_SECONDS = 15.0


class TaskWorker:
    def __init__(
        self,
        *,
        lanes: dict[str, int] | None = None,
        poll_interval: float = CLAIM_POLL_INTERVAL_SECONDS,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ):
        configured_lanes = dict(LANE_CONCURRENCY)
        configured_lanes[LANE_DEFAULT] = settings.scheduler.worker_default_concurrency
        self._lanes = dict(lanes or configured_lanes)
        self._poll_interval = poll_interval
        self._lease_seconds = lease_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # run_id -> task_key，housekeeper 按这份注册表续租。
        self._in_flight: dict[int, str] = {}

    def start(self) -> None:
        interrupted = task_queue_service.recover_interrupted_runs()
        recoverable_task_keys = {
            definition.task_key
            for definition in all_task_definitions()
            if definition.business_recovery is not None
        }
        recoverable_task_keys.update(run.task_key for run in interrupted)
        if recoverable_task_keys:
            self._run_business_recovery(recoverable_task_keys)
        for lane, concurrency in self._lanes.items():
            for index in range(concurrency):
                threading.Thread(
                    target=self._claim_loop,
                    args=(lane,),
                    name=f"task-worker-{lane}-{index}",
                    daemon=True,
                ).start()
        threading.Thread(
            target=self._housekeeping_loop,
            name="task-worker-housekeeper",
            daemon=True,
        ).start()
        logger.info(
            "Task worker started lanes={} lease_seconds={}",
            self._lanes,
            self._lease_seconds,
        )

    def stop(self) -> None:
        self._stop.set()
        task_queue_service.wake_all_lanes()

    # ------------------------------------------------------------------ claim

    def _claim_loop(self, lane: str = LANE_DEFAULT) -> None:
        ensure_database_ready()
        # default 道排除专属道任务；专属道只领取本道任务。
        include_task_keys = None if lane == LANE_DEFAULT else lane_task_keys(lane)
        exclude_task_keys = non_default_lane_task_keys() if lane == LANE_DEFAULT else None
        lane_wakeup = task_queue_service.get_lane_wakeup(lane)
        while not self._stop.is_set():
            wakeup_version = lane_wakeup.snapshot()
            try:
                task_run = task_queue_service.claim_next(
                    lease_seconds=self._lease_seconds,
                    include_task_keys=include_task_keys,
                    exclude_task_keys=exclude_task_keys,
                )
            except Exception:
                logger.exception("Task worker claim failed")
                self._stop.wait(min(self._poll_interval, 5.0))
                continue
            if task_run is None:
                lane_wakeup.wait_for_change(
                    wakeup_version,
                    timeout=self._poll_interval,
                    stop_event=self._stop,
                )
                continue
            self._execute(task_run)

    def _execute(self, task_run: BackgroundTaskRun) -> None:
        definition = get_task_definition(task_run.task_key)
        reason = job_disabled_reason(task_run.task_key)
        if reason:
            task_runs.complete_task_run(task_run.id, result_summary={"skipped": True, "reason": reason}, result_text=reason, notify_result=False)
            return
        try:
            if definition is None:
                raise JobExecutionError(f"task_key 未在注册表中: {task_run.task_key}")
            func = definition.build_executor(task_run.params)
        except JobExecutionError as exc:
            # 插件停用、持久参数与声明不匹配等情况明确失败，避免无限重领。
            task_runs.fail_task_run(
                task_run.id,
                error_message=str(exc),
            )
            return
        with self._lock:
            self._in_flight[task_run.id] = task_run.task_key
        poll_lock = (
            job_service.get_lightweight_poll_lock(definition.task_key)
            if definition.scheduled_mode == "lightweight_poll"
            else nullcontext()
        )
        try:
            with poll_lock:
                task_execution.run_task(
                    func=func,
                    task_run_id=task_run.id,
                    log_task_name=definition.log_name,
                    notify_result=definition.notify_result,
                )
        except task_execution.TaskRunFinalizedError as exc:
            if exc.task_run.state in ("cancelled", "completed"):
                logger.info(
                    "Task worker skipped finalized run task_key={} task_run_id={} state={}",
                    task_run.task_key,
                    task_run.id,
                    exc.task_run.state,
                )
                return
            logger.exception(
                "Task worker run crashed task_key={} task_run_id={}",
                task_run.task_key,
                task_run.id,
            )
            self._run_business_recovery({task_run.task_key})
        except Exception:
            # run_task 内部已把异常写入 task_run；这里只记 worker 层日志。
            logger.exception(
                "Task worker run crashed task_key={} task_run_id={}",
                task_run.task_key,
                task_run.id,
            )
            # 任务失败后立即收口领域状态，不等待下一次租约回收。
            self._run_business_recovery({task_run.task_key})
        finally:
            with self._lock:
                self._in_flight.pop(task_run.id, None)

    # ----------------------------------------------------------- housekeeping

    def _housekeeping_loop(self) -> None:
        ensure_database_ready()
        interval = max(self._lease_seconds // 3, 5)
        while not self._stop.wait(interval):
            try:
                self._renew_in_flight_leases()
                self._recover_expired_leases()
            except Exception:
                logger.exception("Task worker housekeeping failed")

    def _renew_in_flight_leases(self) -> None:
        with self._lock:
            in_flight_ids = list(self._in_flight)
        if in_flight_ids:
            task_queue_service.renew_leases(
                in_flight_ids, lease_seconds=self._lease_seconds
            )

    def _recover_expired_leases(self) -> None:
        recovered = task_queue_service.recover_expired_leases()
        if not recovered:
            return
        self._run_business_recovery({run.task_key for run in recovered})

    @staticmethod
    def _run_business_recovery(task_keys: set[str]) -> None:
        recover_business_states(task_keys)
