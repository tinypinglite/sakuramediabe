"""STRM 专用只读端点的静态 per-resource HMAC-SHA256 签名与 URL 构造工具。"""

from __future__ import annotations

import hashlib
import hmac
from urllib.parse import quote

from src.common.errors import ApiError

STRM_MEDIA_ROUTE_PREFIX = "/strm/media"
STRM_ACTOR_ROUTE_PREFIX = "/strm/actors"


def _sign(secret: str, payload: str) -> str:
    if not secret:
        raise ValueError("STRM signing secret must not be empty")
    return hmac.new(
        secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _verify(secret: str, payload: str, signature: str) -> None:
    if not secret or not signature:
        raise ApiError(403, "strm_signature_invalid", "STRM 签名无效")
    expected = _sign(secret, payload)
    if not hmac.compare_digest(expected, signature):
        raise ApiError(403, "strm_signature_invalid", "STRM 签名无效")


def validate_strm_display_name(display_name: str) -> str:
    """校验 STRM 路径末尾展示名：非空、单路径段、不含控制字符或路径分隔符。"""
    normalized = (display_name or "").strip()
    if (
        not normalized
        or normalized in {".", ".."}
        or any(char in normalized for char in ("/", "\\", "\x00", "\r", "\n"))
    ):
        raise ApiError(400, "file_path_invalid", "文件路径非法")
    return normalized


def sign_strm_media(secret: str, media_id: int) -> str:
    """计算单个 media_id 的静态只读播放签名。"""
    return _sign(secret, f"strm:media:{media_id}")


def verify_strm_media_signature(secret: str, media_id: int, signature: str) -> None:
    """校验单个 media_id 的静态只读播放签名，失败抛 403 strm_signature_invalid。"""
    _verify(secret, f"strm:media:{media_id}", signature)


def sign_strm_actor(secret: str, actor_id: int) -> str:
    """计算单个 actor_id 的静态只读头像签名。"""
    return _sign(secret, f"strm:actor:{actor_id}")


def verify_strm_actor_signature(secret: str, actor_id: int, signature: str) -> None:
    """校验单个 actor_id 的静态只读头像签名，失败抛 403 strm_signature_invalid。"""
    _verify(secret, f"strm:actor:{actor_id}", signature)


def build_strm_media_url(
    base_url: str,
    secret: str,
    media_id: int,
    display_name: str,
) -> str:
    """构造外部播放器可直消费的媒体代理 URL（路径段签名、无 query 参数）。"""
    normalized_base = base_url.strip().rstrip("/")
    normalized_name = validate_strm_display_name(display_name)
    signature = sign_strm_media(secret, media_id)
    return (
        f"{normalized_base}{STRM_MEDIA_ROUTE_PREFIX}/{media_id}/"
        f"{signature}/{quote(normalized_name, safe='')}"
    )


def build_strm_actor_url(
    base_url: str,
    secret: str,
    actor_id: int,
    display_name: str = "avatar.jpg",
) -> str:
    """构造 NFO <actor><thumb> 使用的演员头像只读 URL。"""
    normalized_base = base_url.strip().rstrip("/")
    normalized_name = validate_strm_display_name(display_name)
    signature = sign_strm_actor(secret, actor_id)
    return (
        f"{normalized_base}{STRM_ACTOR_ROUTE_PREFIX}/{actor_id}/"
        f"{signature}/{quote(normalized_name, safe='')}"
    )


__all__ = [
    "STRM_ACTOR_ROUTE_PREFIX",
    "STRM_MEDIA_ROUTE_PREFIX",
    "build_strm_actor_url",
    "build_strm_media_url",
    "sign_strm_actor",
    "sign_strm_media",
    "validate_strm_display_name",
    "verify_strm_actor_signature",
    "verify_strm_media_signature",
]
