import hashlib
import hmac
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import quote

from src.common.errors import ApiError
from src.common.media_paths import media_image_root_path
from src.config.config import settings

IMAGE_FILE_ROUTE_PREFIX = "/files/images"
MEDIA_PLAY_ROUTE_PREFIX = "/media"
MERGED_MEDIA_PLAY_ROUTE_PREFIX = f"{MEDIA_PLAY_ROUTE_PREFIX}/merged-play"
MEDIA_CLIP_STREAM_ROUTE_PREFIX = "/media-clips"
SUBTITLE_FILE_ROUTE_PREFIX = "/files/subtitles"
FILE_SIGNATURE_EXPIRE_SECONDS = 12 * 60 * 60
# 签名过期时间戳向上对齐到该窗口边界，使同一窗口内签出的 URL 完全一致，
# 让浏览器/CDN 能真正命中缓存；向上取整保证实际有效期不低于 FILE_SIGNATURE_EXPIRE_SECONDS。
FILE_SIGNATURE_ALIGN_WINDOW_SECONDS = 6 * 60 * 60


def _now_timestamp() -> int:
    return int(time.time())


def build_signature_expires() -> int:
    """生成窗口对齐的签名过期时间戳。"""
    target = _now_timestamp() + FILE_SIGNATURE_EXPIRE_SECONDS
    window = FILE_SIGNATURE_ALIGN_WINDOW_SECONDS
    return -(-target // window) * window


def _sign(payload: str) -> str:
    return hmac.new(
        settings.auth.file_signature_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _verify_signature(payload: str, expires: int, signature: str) -> None:
    if expires <= _now_timestamp():
        raise ApiError(403, "file_signature_expired", "文件签名已过期")
    if not hmac.compare_digest(_sign(payload), signature):
        raise ApiError(403, "file_signature_invalid", "文件签名无效")


def media_clip_root_path() -> Path:
    clip_root_path = Path(settings.media.media_clip_root_path).expanduser()
    if not clip_root_path.is_absolute():
        clip_root_path = Path.cwd() / clip_root_path
    return clip_root_path.resolve()


def _normalize_relative_path(relative_path: str) -> str:
    normalized_input = (relative_path or "").strip().replace("\\", "/")
    if not normalized_input or normalized_input.startswith("/"):
        raise ApiError(403, "file_path_invalid", "文件路径非法")
    raw_parts = normalized_input.split("/")
    if any(part in ("", ".", "..") for part in raw_parts):
        raise ApiError(403, "file_path_invalid", "文件路径非法")
    normalized_path = PurePosixPath(*raw_parts).as_posix()
    if not normalized_path:
        raise ApiError(403, "file_path_invalid", "文件路径非法")
    return normalized_path


def _normalize_resource_path(resource_path: str) -> str:
    """Validate the opaque provider path without interpreting provider semantics."""
    normalized_input = resource_path or ""
    if not normalized_input:
        return ""
    if "\\" in normalized_input or "\x00" in normalized_input or normalized_input.startswith("/"):
        raise ApiError(403, "file_path_invalid", "文件路径非法")
    raw_parts = normalized_input.split("/")
    if any(part in ("", ".", "..") for part in raw_parts):
        raise ApiError(403, "file_path_invalid", "文件路径非法")
    return PurePosixPath(*raw_parts).as_posix()


def _normalize_merged_media_ids(media_ids: Iterable[int]) -> tuple[int, ...]:
    normalized = tuple(media_ids)
    if len(normalized) < 2:
        raise ValueError("merged playback requires at least two media ids")
    if any(
        not isinstance(media_id, int) or isinstance(media_id, bool) or media_id <= 0
        for media_id in normalized
    ):
        raise ValueError("merged playback media ids must be positive integers")
    if len(set(normalized)) != len(normalized):
        raise ValueError("merged playback media ids must not repeat")
    return normalized


def build_signed_image_url(relative_path: str) -> str:
    normalized_path = _normalize_relative_path(relative_path)
    expires = build_signature_expires()
    signature = _sign(f"images:{normalized_path}:{expires}")
    return (
        f"{IMAGE_FILE_ROUTE_PREFIX}/{quote(normalized_path, safe='/')}"
        f"?expires={expires}&signature={signature}"
    )


def verify_image_signature(file_path: str, expires: int, signature: str) -> str:
    normalized_path = _normalize_relative_path(file_path)
    _verify_signature(f"images:{normalized_path}:{expires}", expires, signature)
    return normalized_path


def resolve_image_file_path(relative_path: str) -> Path:
    normalized_path = _normalize_relative_path(relative_path)
    image_root_path = media_image_root_path().resolve()
    absolute_path = (image_root_path / normalized_path).resolve()
    try:
        absolute_path.relative_to(image_root_path)
    except ValueError as exc:
        raise ApiError(403, "file_path_invalid", "文件路径非法") from exc
    return absolute_path


def build_signed_media_url(
    media_id: int,
    resource_path: str = "",
    *,
    delivery: Literal["proxy", "redirect"] = "proxy",
) -> str:
    """Build the provider playback gateway URL for one media resource."""
    if delivery not in {"proxy", "redirect"}:
        raise ValueError(f"unsupported playback delivery: {delivery!r}")
    normalized_path = _normalize_resource_path(resource_path)
    expires = build_signature_expires()
    signature = _sign(f"media:{media_id}:{normalized_path}:{expires}")
    path = f"{MEDIA_PLAY_ROUTE_PREFIX}/{media_id}/play/"
    if normalized_path:
        path += quote(normalized_path, safe="/")
    return f"{path}?expires={expires}&signature={signature}&delivery={delivery}"


def verify_media_signature(
    media_id: int,
    resource_path: str,
    expires: int,
    signature: str,
) -> str:
    normalized_path = _normalize_resource_path(resource_path)
    _verify_signature(f"media:{media_id}:{normalized_path}:{expires}", expires, signature)
    return normalized_path


def build_signed_merged_media_url(
    media_ids: Iterable[int], resource_path: str,
) -> str:
    """Build a signed proxy URL for one ordered group of media parts."""
    normalized_ids = _normalize_merged_media_ids(media_ids)
    normalized_path = _normalize_resource_path(resource_path)
    expires = build_signature_expires()
    ids_text = ",".join(str(media_id) for media_id in normalized_ids)
    signature = _sign(f"merged-media:{ids_text}:{normalized_path}:{expires}")
    path = f"{MERGED_MEDIA_PLAY_ROUTE_PREFIX}/"
    if normalized_path:
        path += quote(normalized_path, safe="/")
    return f"{path}?media_ids={ids_text}&expires={expires}&signature={signature}"


def verify_merged_media_signature(
    media_ids: Iterable[int],
    resource_path: str,
    expires: int,
    signature: str,
) -> str:
    normalized_ids = _normalize_merged_media_ids(media_ids)
    normalized_path = _normalize_resource_path(resource_path)
    ids_text = ",".join(str(media_id) for media_id in normalized_ids)
    _verify_signature(f"merged-media:{ids_text}:{normalized_path}:{expires}", expires, signature)
    return normalized_path


def build_signed_clip_url(clip_id: int) -> str:
    expires = build_signature_expires()
    signature = _sign(f"clip:{clip_id}:{expires}")
    return f"{MEDIA_CLIP_STREAM_ROUTE_PREFIX}/{clip_id}/stream?expires={expires}&signature={signature}"


def verify_clip_signature(clip_id: int, expires: int, signature: str) -> None:
    _verify_signature(f"clip:{clip_id}:{expires}", expires, signature)


def build_signed_subtitle_url(subtitle_id: int) -> str:
    expires = build_signature_expires()
    signature = _sign(f"subtitles:{subtitle_id}:{expires}")
    return f"{SUBTITLE_FILE_ROUTE_PREFIX}/{subtitle_id}?expires={expires}&signature={signature}"


def verify_subtitle_signature(subtitle_id: int, expires: int, signature: str) -> None:
    _verify_signature(f"subtitles:{subtitle_id}:{expires}", expires, signature)
