"""STRM 专用只读媒体代理播放与演员头像读取服务。"""

from __future__ import annotations

import mimetypes
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import Request, Response

from src.common.errors import ApiError
from src.common.image_store import read_image_bytes
from src.common.strm_signatures import (
    STRM_MEDIA_ROUTE_PREFIX,
    validate_strm_display_name,
    verify_strm_actor_signature,
    verify_strm_media_signature,
)
from src.i18n import translate
from src.model import Actor, Media, MediaLibrary, Movie
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    PlaybackContext,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.service.playback import strm_export_settings_service
from src.service.playback.provider_helpers import (
    library_handle_for,
    media_handle_for,
    provider_error,
)

# 演员头像 URL 绑定 actor_id，换头像后路径不变，不能标记 immutable 避免代理长期锁死旧图。
ACTOR_AVATAR_CACHE_CONTROL = "public, max-age=86400"

_VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".mts": "video/mp2t",
    ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".f4v": "video/x-flv",
    ".m4v": "video/x-m4v",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}

_IMAGE_MIME_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
}

_NON_ASCII_FILENAME_PATTERN = re.compile(r"[^0-9A-Za-z._-]")


def _require_enabled_settings():
    settings_row = strm_export_settings_service.get_row()
    if not settings_row.enabled:
        raise ApiError(
            404,
            "strm_export_disabled",
            translate("errors.strm_export_disabled"),
        )
    return settings_row


def _fallback_video_mime_type(file_name: str) -> str | None:
    suffix = Path(file_name or "").suffix.lower()
    return _VIDEO_MIME_TYPES.get(suffix)


def _safe_ascii_filename(display_name: str, media_file_name: str) -> str:
    candidate = Path(display_name or media_file_name or "video.mp4").name
    raw_suffix = Path(candidate).suffix or Path(media_file_name or "").suffix
    safe_suffix = (
        raw_suffix.lower()
        if raw_suffix.startswith(".")
        and len(raw_suffix) > 1
        and raw_suffix[1:].isascii()
        and raw_suffix[1:].isalnum()
        else ""
    )
    raw_stem = candidate[: -len(raw_suffix)] if raw_suffix and candidate.endswith(raw_suffix) else Path(candidate).stem
    safe_stem = _NON_ASCII_FILENAME_PATTERN.sub("_", raw_stem).strip("._-") or "video"
    return f"{safe_stem}{safe_suffix}"


def _apply_playback_header_fallbacks(
    response: Response,
    *,
    media_file_name: str,
    display_name: str,
) -> Response:
    if response.status_code not in {200, 206}:
        return response

    raw_content_type = (
        (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    )
    if not raw_content_type or raw_content_type == "application/octet-stream":
        fallback_mime = _fallback_video_mime_type(media_file_name)
        if fallback_mime is not None:
            response.headers["content-type"] = fallback_mime
            if hasattr(response, "media_type"):
                response.media_type = fallback_mime

    if "content-disposition" not in response.headers:
        safe_name = _safe_ascii_filename(display_name, media_file_name)
        response.headers["content-disposition"] = f'inline; filename="{safe_name}"'

    if "accept-ranges" not in response.headers:
        response.headers["accept-ranges"] = "bytes"

    return response


async def play_strm_media(
    *,
    request: Request,
    media_id: int,
    signature: str,
    display_name: str,
) -> Response:
    validated_display_name = validate_strm_display_name(display_name)
    settings_row = _require_enabled_settings()
    verify_strm_media_signature(settings_row.signing_secret, media_id, signature)

    media = (
        Media.select(Media, MediaLibrary, Movie)
        .join(MediaLibrary)
        .switch(Media)
        .join(Movie, on=(Media.movie == Movie.movie_number))
        .where(Media.id == media_id)
        .get_or_none()
    )
    allowed_library_ids = settings_row.library_ids or []
    if (
        media is None
        or media.movie_number is None
        or not media.valid
        or media.movie is None
        or media.movie.is_blacklisted
        or (allowed_library_ids and media.library_id not in allowed_library_ids)
    ):
        raise ApiError(404, "media_not_found", "媒体不存在")

    library_handle = library_handle_for(media.library)
    media_handle = media_handle_for(media)
    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(library_handle.provider_key)
        if "proxy" not in bundle.playback_deliveries:
            raise ApiError(
                422,
                "provider_playback_delivery_unsupported",
                "媒体提供方不支持该播放方式",
            )
        storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle)
    except ProviderUnavailableError as exc:
        raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc

    strm_path = (
        f"{STRM_MEDIA_ROUTE_PREFIX}/{media.id}/{signature}/"
        f"{quote(validated_display_name, safe='')}"
    )
    # 现有 local / 115 provider 均拒绝非空 resource_path，必须固定传 "" 与 delivery="proxy"。
    context = PlaybackContext(
        request=request,
        resource_path="",
        delivery="proxy",
        url_for=lambda _path: strm_path,
    )
    try:
        response = await storage.handle_playback(media=media_handle, context=context)
    except ProviderOperationError as exc:
        raise provider_error(exc, include_details=False) from exc

    return _apply_playback_header_fallbacks(
        response,
        media_file_name=media.file_name,
        display_name=validated_display_name,
    )


def get_strm_actor_image(
    *,
    request: Request,
    actor_id: int,
    signature: str,
    display_name: str,
) -> Response:
    validate_strm_display_name(display_name)
    settings_row = _require_enabled_settings()
    verify_strm_actor_signature(settings_row.signing_secret, actor_id, signature)

    actor = Actor.resolve_canonical(actor_id)
    image = actor.effective_profile_image if actor is not None else None
    if image is None or not image.origin:
        raise ApiError(
            404,
            "actor_image_not_found",
            translate("errors.actor_image_not_found"),
        )

    try:
        content = read_image_bytes(image.origin)
    except FileNotFoundError as exc:
        raise ApiError(
            404,
            "actor_image_not_found",
            translate("errors.actor_image_not_found"),
        ) from exc

    suffix = Path(image.origin).suffix.lower()
    media_type = (
        _IMAGE_MIME_TYPES.get(suffix)
        or mimetypes.guess_type(image.origin)[0]
        or "application/octet-stream"
    )
    headers = {
        "Cache-Control": ACTOR_AVATAR_CACHE_CONTROL,
        "Content-Length": str(len(content)),
    }
    body = b"" if request.method == "HEAD" else content
    return Response(content=body, media_type=media_type, headers=headers)


__all__ = [
    "ACTOR_AVATAR_CACHE_CONTROL",
    "get_strm_actor_image",
    "play_strm_media",
]
