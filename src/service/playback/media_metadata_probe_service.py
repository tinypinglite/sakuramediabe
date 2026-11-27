"""本地文件与远端流媒体元信息探测（基于 PyAV）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from src.common.runtime_time import parse_external_datetime
from src.service.helpers import safe_int

av = None


def load_pyav():
    """延迟导入 PyAV：仅探测与封面提取用到，避免 API 进程启动即常驻约 18MB。"""
    global av
    if av is None:
        try:
            import av as pyav
        except ImportError:  # pragma: no cover - exercised by runtime environment, not tests
            return None
        av = pyav
    return av


@dataclass(frozen=True)
class MediaMetadataProbeResult:
    resolution: str | None = None
    duration_seconds: int = 0
    video_info: dict[str, Any] | None = None
    # 容器自身携带的发布/创建时间（UTC naive），仅 videos 域导入消费；读不到则为 None。
    creation_time: datetime | None = None


def _positive_int(value: Any) -> int | None:
    parsed = safe_int(value, None)
    return parsed if parsed is not None and parsed > 0 else None


def _positive_float(value: Any, precision: int = 3) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return round(numeric, precision) if numeric > 0 else None


def _codec_fields(stream) -> tuple[str | None, str | None, str | None]:
    cc = stream.codec_context
    codec = cc.codec if cc is not None else None
    codec_name = (codec.name if codec else None) or (cc.name if cc else None)
    long_name = codec.long_name if codec else None
    raw_profile = stream.profile if stream.profile is not None else (cc.profile if cc else None)
    profile = str(raw_profile).strip() if raw_profile is not None else ""
    return (
        str(codec_name) if codec_name else None,
        str(long_name) if long_name else None,
        profile or None,
    )


def _resolve_duration_seconds(pyav, container, stream) -> int:
    if stream.duration is not None and stream.time_base:
        seconds = float(stream.duration * stream.time_base)
        if seconds > 0:
            return int(seconds)
    if container.duration is not None and pyav.time_base:
        seconds = float(container.duration / pyav.time_base)
        if seconds > 0:
            return int(seconds)
    return 0


def _resolve_creation_time(*metadata_sources: Any) -> datetime | None:
    """从容器/视频流 metadata 的 creation_time 解析发布时间，按入参优先级取首个成功值。"""
    for metadata in metadata_sources:
        if not isinstance(metadata, dict):
            continue
        raw_value = metadata.get("creation_time")
        if raw_value in (None, ""):
            continue
        try:
            creation_time = parse_external_datetime(raw_value)
        except (ValueError, TypeError) as exc:
            logger.debug("Probe creation_time parse failed value={} detail={}", raw_value, exc)
            continue
        if creation_time is not None:
            return creation_time
    return None


def _build_video_info(stream) -> tuple[str | None, dict[str, Any]]:
    cc = stream.codec_context
    width = _positive_int(stream.width or (cc.width if cc else None))
    height = _positive_int(stream.height or (cc.height if cc else None))
    resolution = f"{width}x{height}" if width and height else None
    codec_name, long_name, profile = _codec_fields(stream)
    pixel_format = None
    if cc is not None:
        pixel_format = (cc.format.name if cc.format else None) or cc.pix_fmt or None
    frame_rate = next(
        (
            fps
            for rate in (stream.average_rate, stream.guessed_rate, stream.base_rate)
            if (fps := _positive_float(rate)) is not None
        ),
        None,
    )
    return resolution, {
        "codec_name": codec_name,
        "codec_long_name": long_name,
        "profile": profile,
        "bit_rate": _positive_int(cc.bit_rate if cc else None),
        "width": width,
        "height": height,
        "frame_rate": frame_rate,
        "pixel_format": str(pixel_format) if pixel_format else None,
    }


def _build_audio_info(stream) -> dict[str, Any]:
    cc = stream.codec_context
    codec_name, long_name, profile = _codec_fields(stream)
    layout_name = cc.layout.name if cc and cc.layout else None
    return {
        "codec_name": codec_name,
        "codec_long_name": long_name,
        "profile": profile,
        "bit_rate": _positive_int(cc.bit_rate if cc else None),
        "sample_rate": _positive_int(cc.sample_rate if cc else None),
        "channels": _positive_int(cc.channels if cc else None),
        "channel_layout": str(layout_name) if layout_name else None,
    }


def _build_subtitle_info(streams) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for stream in streams:
        codec_name, long_name, _ = _codec_fields(stream)
        metadata = stream.metadata if isinstance(stream.metadata, dict) else {}
        language = metadata.get("language")
        items.append(
            {
                "codec_name": codec_name,
                "codec_long_name": long_name,
                "language": str(language) if language else None,
            }
        )
    return items


def probe_file(file_path: Path | str) -> MediaMetadataProbeResult:
    path = Path(file_path).expanduser().resolve()
    if not path.exists() or not path.is_file():
        return MediaMetadataProbeResult()
    try:
        file_size_bytes = path.stat().st_size
    except OSError:
        return MediaMetadataProbeResult()
    return probe_source(str(path), file_size_bytes=file_size_bytes, source_label=str(path))


def probe_source(
    source: Any,
    *,
    file_size_bytes: int,
    source_label: str = "<media-source>",
) -> MediaMetadataProbeResult:
    """探测路径或 seekable file-like，供本地文件与远端 Range reader 共用。"""
    pyav = load_pyav()
    if pyav is None:
        logger.warning(
            "Media metadata probe skipped because pyav is unavailable source={}",
            source_label,
        )
        return MediaMetadataProbeResult()

    try:
        with pyav.open(source) as container:
            if not container.streams.video:
                return MediaMetadataProbeResult()

            stream = container.streams.video[0]
            resolution, video_dict = _build_video_info(stream)
            duration_seconds = _resolve_duration_seconds(pyav, container, stream)
            creation_time = _resolve_creation_time(container.metadata, stream.metadata)
            format_name = container.format.name if container.format else None
            audio_streams = container.streams.audio
            video_info = {
                "container": {
                    "format_name": str(format_name) if format_name else None,
                    "duration_seconds": duration_seconds if duration_seconds > 0 else None,
                    "bit_rate": _positive_int(container.bit_rate),
                    "size_bytes": file_size_bytes if file_size_bytes > 0 else None,
                },
                "video": video_dict,
                "audio": _build_audio_info(audio_streams[0]) if audio_streams else None,
                "subtitles": _build_subtitle_info(container.streams.subtitles),
            }
            return MediaMetadataProbeResult(
                resolution=resolution,
                duration_seconds=duration_seconds,
                video_info=video_info,
                creation_time=creation_time,
            )
    except Exception as exc:
        logger.warning("Media metadata probe failed source={} detail={}", source_label, exc)
        return MediaMetadataProbeResult()


__all__ = [
    "MediaMetadataProbeResult",
    "load_pyav",
    "probe_file",
    "probe_source",
]
