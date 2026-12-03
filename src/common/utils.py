"""零业务依赖的基础工具函数。"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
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


def atomic_write_bytes(target_path: Path, data: bytes, *, sync: bool = False) -> None:
    """先写同目录临时文件再原子替换，避免读取方看到半成品。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with tmp_path.open("wb") as file_obj:
            file_obj.write(data)
            if sync:
                file_obj.flush()
                os.fsync(file_obj.fileno())
        os.replace(tmp_path, target_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def is_safe_file_name(value: object) -> bool:
    """校验单段文件名：非空字符串、非 ``.``/``..``、不含路径分隔符或控制换行符。"""
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value not in {".", ".."}
        and not any(marker in value for marker in ("/", "\\", "\x00", "\r", "\n"))
    )
