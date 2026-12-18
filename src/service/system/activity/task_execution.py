from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import nullcontext
from threading import Event
from typing import Any

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from src.common.logging import get_task_logger
from src.i18n import translate
from src.model import BackgroundTaskRun
from src.service.system.activity import task_runs
from src.service.system.activity.task_runs import merge_summary
from src.service.system.language_service import task_language_scope

DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS = 2.0


class TaskCancelledError(RuntimeError):
    """任务命中协作式取消信号后抛出，由 run_task 收口为 cancelled 终态。"""


def raise_if_task_cancelled(reporter: Any) -> None:
    """协作检查取消信号；兼容传 None 或仅实现 emit 的测试替身。"""
    check = getattr(reporter, "raise_if_cancelled", None)
    if callable(check):
        check()


class TaskRunConflictError(RuntimeError):
    def __init__(self, blocking_task_run: BackgroundTaskRun):
        self.blocking_task_run = blocking_task_run
        super().__init__(self.format_message(blocking_task_run))

    @staticmethod
    def format_message(task_run: BackgroundTaskRun) -> str:
        started_at_text = (
            task_run.started_at.isoformat(sep=" ", timespec="seconds")
            if task_run.started_at
            else "未知"
        )
        return (
            f"任务“{task_run.task_name}”已在运行中，"
            f"trigger_type={task_run.trigger_type} task_run_id={task_run.id} "
            f"started_at={started_at_text}"
        )


class TaskRunFinalizedError(RuntimeError):
    """当前执行器未赢得 TaskRun 状态转移，持久终态是唯一可信结果。"""

    def __init__(self, task_run: BackgroundTaskRun):
        self.task_run = task_run
        detail = task_run.error_message or task_run.result_text or "任务已由其它执行器收口"
        super().__init__(
            f"task_run 已终态化 task_run_id={task_run.id} "
            f"state={task_run.state} detail={detail}"
        )


class TaskRunReporter(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    task_run_id: int
    summary: dict[str, Any] = Field(default_factory=dict)
    min_interval_seconds: float = DEFAULT_PROGRESS_MIN_INTERVAL_SECONDS
    _last_persist_at: float = PrivateAttr(default=float("-inf"))
    _last_persisted_total: int | None = PrivateAttr(default=None)
    _pending_summary_patch: dict[str, Any] = PrivateAttr(default_factory=dict)
    _cancel_event: Event | None = PrivateAttr(default=None)

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event is not None and self._cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise TaskCancelledError("task cancelled by user")

    def emit(
        self,
        *,
        current: int | None = None,
        total: int | None = None,
        text: str | None = None,
        summary_patch: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        """上报一次进度；高频调用按时间窗口合并落库，终态仍由 run_task 完整收口。"""
        if summary_patch:
            self.summary = merge_summary(self.summary, summary_patch)
            self._pending_summary_patch = merge_summary(
                self._pending_summary_patch, summary_patch
            )
        now = time.monotonic()
        reached_total = (
            current is not None and total is not None and total > 0 and current >= total
        )
        # 首次拿到有效总量或阶段切换导致 total 变更时立即落库，
        # 避免入口无数值文案占用节流窗口并吞掉随后的确定进度。
        total_transitioned = (
            total is not None and total > 0 and total != self._last_persisted_total
        )
        if (
            not force
            and not reached_total
            and not total_transitioned
            and self.min_interval_seconds > 0
            and now - self._last_persist_at < self.min_interval_seconds
        ):
            return
        pending_patch = self._pending_summary_patch or None
        self._pending_summary_patch = {}
        self._last_persist_at = now
        if total is not None:
            self._last_persisted_total = total
        task_runs.update_task_run_progress(
            self.task_run_id,
            current=current,
            total=total,
            text=text,
            summary_patch=pending_patch,
        )

    def progress_callback(self, payload: dict[str, Any]) -> None:
        self.emit(
            current=payload.get("current"),
            total=payload.get("total"),
            text=payload.get("text"),
            summary_patch=payload.get("summary_patch"),
            force=bool(payload.get("force", False)),
        )


def run_task(
    *,
    func: Callable[[TaskRunReporter], Any],
    task_run_id: int,
    log_task_name: str | None = None,
    notify_result: bool = True,
) -> Any:
    """在语言与日志作用域内执行单个任务并原子收口终态。"""
    task_logger = get_task_logger(log_task_name) if log_task_name else None
    ctx = logger.contextualize(task=log_task_name) if log_task_name else nullcontext()
    with ctx, task_language_scope():
        if task_logger:
            task_logger.info("Scheduler task started")
        started_at = time.time()
        task_run = task_runs.mark_task_run_running(task_run_id)
        if task_run.state != "running":
            # terminal run 绝不能再次进入执行体；队列 worker 预领取的 running 原样放行。
            raise TaskRunFinalizedError(task_run)
        cancel_event = task_runs.register_task_cancel_event(task_run.id)
        reporter = TaskRunReporter(task_run_id=task_run.id)
        reporter._cancel_event = cancel_event
        try:
            reporter.raise_if_cancelled()
            result = func(reporter)
        except TaskCancelledError:
            cancelled_run, transitioned = task_runs.cancel_task_run_transition(
                task_run.id,
                result_text=translate("system.queue.cancelled", default="任务已取消"),
                result_summary=reporter.summary,
            )
            if not transitioned:
                raise TaskRunFinalizedError(cancelled_run)
            if task_logger:
                elapsed_ms = int((time.time() - started_at) * 1000)
                task_logger.info("Scheduler task cancelled elapsed_ms={}", elapsed_ms)
            return dict(cancelled_run.result_summary or {})
        except Exception as exc:
            failed_run, transitioned = task_runs.fail_task_run_transition(
                task_run.id,
                error_message=str(exc),
                result_summary=reporter.summary,
                notify_result=notify_result,
            )
            if not transitioned:
                if failed_run.state == "completed":
                    if task_logger:
                        task_logger.warning(
                            "Scheduler task exception ignored after persisted completion"
                        )
                    return dict(failed_run.result_summary or {})
                raise TaskRunFinalizedError(failed_run) from exc
            if task_logger:
                elapsed_ms = int((time.time() - started_at) * 1000)
                task_logger.exception(
                    "Scheduler task failed elapsed_ms={}", elapsed_ms
                )
            raise
        finally:
            task_runs.unregister_task_cancel_event(task_run.id)

        result_summary = reporter.summary
        if isinstance(result, dict):
            result_summary = merge_summary(result_summary, result)
        completed_run, transitioned = task_runs.complete_task_run_transition(
            task_run.id,
            result_summary=result_summary,
            notify_result=notify_result,
        )
        if not transitioned:
            if completed_run.state == "failed":
                raise TaskRunFinalizedError(completed_run)
            return dict(completed_run.result_summary or {})
        if task_logger:
            elapsed_ms = int((time.time() - started_at) * 1000)
            task_logger.info(
                "Scheduler task finished elapsed_ms={} result={}",
                elapsed_ms,
                result,
            )
        return result
