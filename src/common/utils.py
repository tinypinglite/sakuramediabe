"""零业务依赖的基础工具函数。"""

from __future__ import annotations

from typing import Any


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
