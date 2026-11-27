"""汉字姓名的简繁日字形变体，供目录搜索匹配使用。"""

from __future__ import annotations

import re
import threading

from opencc import OpenCC

_CONVERTERS: tuple[OpenCC, OpenCC, OpenCC, OpenCC] | None = None
_CONVERTERS_LOCK = threading.Lock()
_HAN_PATTERN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003134f]")


def _get_converters_locked() -> tuple[OpenCC, OpenCC, OpenCC, OpenCC]:
    global _CONVERTERS
    if _CONVERTERS is None:
        _CONVERTERS = (
            OpenCC("s2t"),
            OpenCC("t2jp"),
            OpenCC("jp2t"),
            OpenCC("t2s"),
        )
    return _CONVERTERS


def han_script_variants(value: str) -> tuple[str, ...]:
    """返回原形、日文新字体、简体和繁体变体，保持顺序并去重。"""
    if not value or not _HAN_PATTERN.search(value):
        return (value,) if value else ()
    # OpenCC 的底层词典对象并非为并发 convert 设计，进程内共享时统一串行访问。
    with _CONVERTERS_LOCK:
        s2t, t2jp, jp2t, t2s = _get_converters_locked()
        japanese_traditional = jp2t.convert(value)
        traditional = s2t.convert(japanese_traditional)
        variants = (
            value,
            t2jp.convert(traditional),
            t2s.convert(japanese_traditional),
            traditional,
        )
    return tuple(dict.fromkeys(variants))
