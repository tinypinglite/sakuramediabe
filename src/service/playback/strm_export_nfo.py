"""Kodi / Emby / Jellyfin 兼容的 movie.nfo XML 渲染工具。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from src.service.helpers import safe_int

_XML_ILLEGAL_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


@dataclass(frozen=True)
class NfoActorInput:
    actor_id: int
    display_name: str
    thumb_url: str | None = None


@dataclass(frozen=True)
class NfoStreamDetailsInput:
    video_codec: str | None = None
    video_width: int | None = None
    video_height: int | None = None
    duration_in_seconds: int | None = None
    audio_codec: str | None = None
    audio_channels: int | None = None


def _sanitize_xml_text(value: str) -> str:
    return _XML_ILLEGAL_CONTROL_CHARS.sub("", value)


def _positive_int(value: Any) -> int | None:
    parsed = safe_int(value, None)
    return parsed if parsed is not None and parsed > 0 else None


def format_nfo_title(movie_number: str, title: str | None) -> str:
    """生成带番号前缀的展示标题，避免标题已带番号时重复拼接。"""
    normalized_number = (movie_number or "").strip()
    normalized_title = (title or "").strip()
    if not normalized_title:
        return normalized_number
    if normalized_number and normalized_title.casefold().startswith(
        normalized_number.casefold()
    ):
        remainder = normalized_title[len(normalized_number) :]
        if not remainder or remainder[0].isspace() or not remainder[0].isalnum():
            return normalized_title
    if normalized_number:
        return f"{normalized_number} {normalized_title}"
    return normalized_title


def extract_stream_details(medias: Sequence[Any]) -> NfoStreamDetailsInput | None:
    """取目录下首条含有效 video_info 的媒体并提取流信息（兼容 local/115 嵌套与光鸭扁平结构）。"""
    for media in medias:
        video_info = getattr(media, "video_info", None)
        if not isinstance(video_info, dict):
            continue
        video = video_info.get("video") if isinstance(video_info.get("video"), dict) else None
        audio = video_info.get("audio") if isinstance(video_info.get("audio"), dict) else None
        container = (
            video_info.get("container")
            if isinstance(video_info.get("container"), dict)
            else None
        )
        flat_resolution = (
            video_info.get("resolution")
            if isinstance(video_info.get("resolution"), dict)
            else None
        )

        raw_codec = (
            (video.get("codec_name") or video.get("codec"))
            if video is not None
            else video_info.get("videoCodec")
        )
        video_codec = str(raw_codec).strip() if raw_codec else None
        video_width = _positive_int(
            video.get("width")
            if video is not None
            else (flat_resolution.get("width") if flat_resolution is not None else None)
        )
        video_height = _positive_int(
            video.get("height")
            if video is not None
            else (flat_resolution.get("height") if flat_resolution is not None else None)
        )
        duration_in_seconds = None
        if video is not None or flat_resolution is not None or video_codec is not None or "duration" in video_info:
            duration_in_seconds = (
                _positive_int(getattr(media, "duration_seconds", None))
                or _positive_int(container.get("duration_seconds") if container else None)
                or _positive_int(video.get("durationinseconds") if video else None)
                or _positive_int(video.get("duration_seconds") if video else None)
                or _positive_int(video_info.get("duration"))
            )

        audio_codec = None
        audio_channels = None
        if audio is not None:
            raw_audio_codec = audio.get("codec_name") or audio.get("codec")
            audio_codec = str(raw_audio_codec).strip() if raw_audio_codec else None
            audio_channels = _positive_int(audio.get("channels"))

        has_video = any(
            value is not None
            for value in (video_codec, video_width, video_height, duration_in_seconds)
        )
        has_audio = any(value is not None for value in (audio_codec, audio_channels))
        if has_video or has_audio:
            return NfoStreamDetailsInput(
                video_codec=video_codec,
                video_width=video_width,
                video_height=video_height,
                duration_in_seconds=duration_in_seconds,
                audio_codec=audio_codec,
                audio_channels=audio_channels,
            )
    return None


def _append_text(parent: ET.Element, tag: str, text: str, attrib: dict[str, str] | None = None) -> None:
    element = ET.SubElement(parent, tag, attrib or {})
    element.text = _sanitize_xml_text(text)


def _format_user_rating(score: float | None) -> str | None:
    if score is None or score <= 0:
        return None
    formatted = f"{score:.1f}".rstrip("0").rstrip(".")
    if not formatted or formatted == "0":
        return None
    return formatted


def render_movie_nfo(
    *,
    movie_number: str,
    title: str | None,
    summary: str | None = None,
    release_date: datetime | date | None = None,
    runtime_minutes: int | None = None,
    maker_name: str | None = None,
    director_name: str | None = None,
    series_name: str | None = None,
    user_rating: float | None = None,
    genres: Sequence[str] = (),
    tags: Sequence[str] = (),
    actors: Sequence[NfoActorInput] = (),
    stream_details: NfoStreamDetailsInput | None = None,
) -> bytes:
    """渲染标准 UTF-8（无 BOM）movie.nfo 字节内容。"""
    normalized_number = (movie_number or "").strip()
    normalized_title = (title or "").strip()

    root = ET.Element("movie")
    _append_text(root, "title", format_nfo_title(normalized_number, normalized_title))
    _append_text(root, "originaltitle", normalized_title or normalized_number)
    _append_text(root, "sorttitle", normalized_number)
    _append_text(root, "num", normalized_number)
    _append_text(root, "id", normalized_number)
    _append_text(
        root,
        "uniqueid",
        normalized_number,
        {"type": "jav", "default": "true"},
    )

    normalized_summary = (summary or "").strip()
    if normalized_summary:
        _append_text(root, "plot", normalized_summary)
        _append_text(root, "outline", normalized_summary)

    if release_date is not None:
        formatted_date = release_date.strftime("%Y-%m-%d")
        _append_text(root, "premiered", formatted_date)
        _append_text(root, "releasedate", formatted_date)
        _append_text(root, "year", release_date.strftime("%Y"))

    if runtime_minutes is not None and runtime_minutes > 0:
        _append_text(root, "runtime", str(int(runtime_minutes)))

    normalized_maker = (maker_name or "").strip()
    if normalized_maker:
        _append_text(root, "studio", normalized_maker)
        _append_text(root, "maker", normalized_maker)

    normalized_director = (director_name or "").strip()
    if normalized_director:
        _append_text(root, "director", normalized_director)

    normalized_series = (series_name or "").strip()
    if normalized_series:
        set_element = ET.SubElement(root, "set")
        _append_text(set_element, "name", normalized_series)

    formatted_rating = _format_user_rating(user_rating)
    if formatted_rating is not None:
        _append_text(root, "userrating", formatted_rating)

    for genre in sorted({item.strip() for item in genres if item and item.strip()}):
        _append_text(root, "genre", genre)

    for tag in sorted({item.strip() for item in tags if item and item.strip()}):
        _append_text(root, "tag", tag)

    for actor in actors:
        actor_name = (actor.display_name or "").strip()
        if not actor_name:
            continue
        actor_element = ET.SubElement(root, "actor")
        _append_text(actor_element, "name", actor_name)
        _append_text(actor_element, "type", "Actor")
        if actor.thumb_url:
            _append_text(actor_element, "thumb", actor.thumb_url)

    if stream_details is not None:
        has_video = any(
            value is not None
            for value in (
                stream_details.video_codec,
                stream_details.video_width,
                stream_details.video_height,
                stream_details.duration_in_seconds,
            )
        )
        has_audio = any(
            value is not None
            for value in (
                stream_details.audio_codec,
                stream_details.audio_channels,
            )
        )
        if has_video or has_audio:
            fileinfo_element = ET.SubElement(root, "fileinfo")
            streamdetails_element = ET.SubElement(fileinfo_element, "streamdetails")
            if has_video:
                video_element = ET.SubElement(streamdetails_element, "video")
                if stream_details.video_codec:
                    _append_text(video_element, "codec", stream_details.video_codec)
                if stream_details.video_width is not None:
                    _append_text(video_element, "width", str(stream_details.video_width))
                if stream_details.video_height is not None:
                    _append_text(video_element, "height", str(stream_details.video_height))
                if stream_details.duration_in_seconds is not None:
                    _append_text(
                        video_element,
                        "durationinseconds",
                        str(stream_details.duration_in_seconds),
                    )
            if has_audio:
                audio_element = ET.SubElement(streamdetails_element, "audio")
                if stream_details.audio_codec:
                    _append_text(audio_element, "codec", stream_details.audio_codec)
                if stream_details.audio_channels is not None:
                    _append_text(audio_element, "channels", str(stream_details.audio_channels))

    ET.indent(root, space="  ")
    xml_body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n{xml_body}\n'.encode()


__all__ = [
    "NfoActorInput",
    "NfoStreamDetailsInput",
    "extract_stream_details",
    "format_nfo_title",
    "render_movie_nfo",
]
