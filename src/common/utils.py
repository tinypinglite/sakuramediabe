"""零业务依赖的基础工具函数。"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable, Sequence
from typing import Any


def rest_between_requests(min_seconds: float, max_seconds: float) -> float:
    """取一个降频休息用的随机延迟（秒）；sleep 由调用方在日志/进度事件之后执行。"""
    return random.uniform(min_seconds, max_seconds)


def unlink_ignore_missing(path) -> None:
    """删除文件；文件本就不存在时静默放行（竞态下先删后查的常见场景）。"""
    try:
        path.unlink()
    except FileNotFoundError:
        return


def safe_int(value: Any, default: int | None = 0) -> int | None:
    """宽容转 int：None / 非数值返回 default，不做任何截断。"""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def backoff_delay(attempt: int, *, step: float = 0.5, cap: float = 2.0) -> float:
    """线性退避延迟：``min(step * attempt, cap)`` 秒；``attempt`` 从 1 起。"""
    return min(step * max(attempt, 0), cap)


async def poll_until(
    delays: Sequence[float],
    check,
    *,
    on_failure: Callable[[Exception], None] | None = None,
    retry_exceptions: tuple[type[BaseException], ...] | None = None,
) -> None:
    """按固定延迟列表轮询直到 ``check()``（可等待）不再抛异常；全部失败时抛最后一次异常。"""
    last_exc: Exception | None = None
    for delay in delays:
        if delay:
            await asyncio.sleep(delay)
        try:
            await check()
            return
        except Exception as exc:
            if retry_exceptions is not None and not isinstance(exc, retry_exceptions):
                raise
            last_exc = exc
            if on_failure is not None:
                on_failure(exc)
    assert last_exc is not None  # delays 至少一项
    raise last_exc
