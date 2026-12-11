"""Kodi / Emby / Jellyfin / MDCX / Javinizer / SakuraMedia 兼容的 movie.nfo XML 解析器。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

from src.common.movie_numbers import parse_movie_number_from_text

MAX_NFO_BYTES = 2 * 1024 * 1024

_XML_ILLEGAL_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_DOCTYPE_OR_ENTITY = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_RUNTIME_INT_PATTERN = re.compile(r"\d+")
_PURE_DIGITS = re.compile(r"^\d+$")
_GARBAGE_TAGS = frozenset({"无", "未知", "none", "null", "n/a", "unknown"})
_NON_ACTOR_ROLES = frozenset({"director", "writer", "producer", "composer"})


@dataclass(frozen=True)
class ParsedMovieNfo:
    movie_number: str
    title: str
    summary: str = ""
    release_date: datetime | None = None
    duration_minutes: int = 0
    maker_name: str | None = None
    director_name: str | None = None
    series_name: str | None = None
    actors: tuple[str, ...] = field(default_factory=tuple)
    tags: tuple[str, ...] = field(default_factory=tuple)


def _decode_xml_bytes(raw_bytes: bytes) -> str | None:
    if not raw_bytes or len(raw_bytes) > MAX_NFO_BYTES:
        return None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = raw_bytes.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return None
    text = _XML_ILLEGAL_CONTROL_CHARS.sub("", text).strip()
    if not text or _DOCTYPE_OR_ENTITY.search(text):
        return None
    return text


def _first_text(root: ET.Element, *tag_names: str) -> str | None:
    for tag in tag_names:
        elem = root.find(tag)
        if elem is not None and elem.text:
            value = elem.text.strip()
            if value:
                return value
    return None


def _extract_uniqueid(root: ET.Element) -> str | None:
    preferred: str | None = None
    default_val: str | None = None
    for elem in root.findall("uniqueid"):
        value = (elem.text or "").strip()
        if not value:
            continue
        uid_type = (elem.attrib.get("type") or "").strip().lower()
        if uid_type in {"jav", "javdb", "javbus", "dmm", "fanza", "fc2"}:
            return value
        if elem.attrib.get("default", "").strip().lower() == "true" and default_val is None:
            default_val = value
        elif preferred is None:
            preferred = value
    return default_val or preferred


def _sanitize_movie_number(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = " ".join(raw.split()).strip()
    if not cleaned or len(cleaned) > 255 or "/" in cleaned or "\\" in cleaned:
        return None
    return cleaned


def _extract_movie_number(
    root: ET.Element, *, fallback_number: str | None = None
) -> str | None:
    num = _sanitize_movie_number(_first_text(root, "num"))
    if num:
        return num
    uniqueid = _sanitize_movie_number(_extract_uniqueid(root))
    if uniqueid and not _PURE_DIGITS.fullmatch(uniqueid):
        return uniqueid
    raw_id = _sanitize_movie_number(_first_text(root, "id"))
    if raw_id and not _PURE_DIGITS.fullmatch(raw_id):
        return raw_id
    fallback_clean = _sanitize_movie_number(fallback_number)
    if fallback_clean:
        return fallback_clean
    # 兜底尝试从 title / sorttitle 中提取番号。
    for candidate_tag in ("sorttitle", "title", "originaltitle"):
        candidate = _first_text(root, candidate_tag)
        if candidate:
            parsed = _sanitize_movie_number(parse_movie_number_from_text(candidate))
            if parsed:
                return parsed
    return None


def _strip_duplicate_number_prefix(title: str, movie_number: str) -> str:
    """剥离 strm_export_nfo.py 等工具拼接的 `<番号> ` 前缀，保持标题往返幂等。"""
    normalized_title = (title or "").strip()
    normalized_number = (movie_number or "").strip()
    if not normalized_title or not normalized_number:
        return normalized_title
    if not normalized_title.casefold().startswith(normalized_number.casefold()):
        return normalized_title
    remainder = normalized_title[len(normalized_number) :]
    if remainder and remainder[0].isspace():
        stripped = remainder.strip()
        if stripped:
            return stripped
    return normalized_title


def _parse_release_date(root: ET.Element) -> datetime | None:
    raw = _first_text(root, "premiered", "releasedate", "release")
    if raw:
        sep_match = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", raw)
        if sep_match:
            try:
                year, month, day = (
                    int(sep_match.group(1)),
                    int(sep_match.group(2)),
                    int(sep_match.group(3)),
                )
                return datetime(year, month, day)
            except ValueError:
                pass
        compact_match = re.search(r"\b(\d{8})\b", raw)
        if compact_match:
            try:
                return datetime.strptime(compact_match.group(1), "%Y%m%d")
            except ValueError:
                pass
    year_raw = _first_text(root, "year")
    if year_raw and re.fullmatch(r"\d{4}", year_raw):
        year = int(year_raw)
        if 1950 <= year <= 2100:
            return datetime(year, 1, 1)
    return None


def _parse_duration_minutes(root: ET.Element) -> int:
    raw_runtime = _first_text(root, "runtime")
    if raw_runtime:
        match = _RUNTIME_INT_PATTERN.search(raw_runtime)
        if match:
            value = int(match.group(0))
            if 0 < value < 10000:
                return value
    raw_seconds = root.findtext("fileinfo/streamdetails/video/durationinseconds")
    if raw_seconds:
        match = _RUNTIME_INT_PATTERN.search(raw_seconds.strip())
        if match:
            seconds = int(match.group(0))
            if seconds > 0:
                return max(1, round(seconds / 60))
    return 0


def _parse_series_name(root: ET.Element) -> str | None:
    set_elem = root.find("set")
    if set_elem is not None:
        nested = set_elem.findtext("name")
        if nested and nested.strip():
            return nested.strip()
        if set_elem.text and set_elem.text.strip():
            return set_elem.text.strip()
    return _first_text(root, "series")


def _parse_actors(root: ET.Element) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for actor_elem in root.findall("actor"):
        actor_type = (actor_elem.findtext("type") or "").strip().lower()
        if actor_type in _NON_ACTOR_ROLES:
            continue
        name = (actor_elem.findtext("name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            names.append(name)
    return tuple(names)


def _parse_tags(root: ET.Element, *, movie_number: str) -> tuple[str, ...]:
    tags: list[str] = []
    seen: set[str] = set()
    number_key = movie_number.casefold()
    for tag_name in ("tag", "genre"):
        for elem in root.findall(tag_name):
            value = (elem.text or "").strip()
            if not value:
                continue
            key = value.casefold()
            if key in _GARBAGE_TAGS or key == number_key or key in seen:
                continue
            seen.add(key)
            tags.append(value)
    return tuple(tags)


def _clamp_str(value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed[:max_len] if trimmed else None


def parse_movie_nfo(
    raw_bytes: bytes, *, fallback_number: str | None = None
) -> ParsedMovieNfo | None:
    """解析标准 movie.nfo 字节为结构化结果；无法解析或缺少有效番号时返回 None。"""
    text = _decode_xml_bytes(raw_bytes)
    if text is None:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    if root.tag.lower() not in {"movie", "episodedetails"}:
        return None

    movie_number = _extract_movie_number(root, fallback_number=fallback_number)
    if not movie_number:
        return None

    raw_title = _first_text(root, "title", "originaltitle") or movie_number
    title = (_strip_duplicate_number_prefix(raw_title, movie_number) or movie_number)[:1024]
    summary = _first_text(root, "plot", "outline") or ""

    return ParsedMovieNfo(
        movie_number=movie_number[:255],
        title=title,
        summary=summary,
        release_date=_parse_release_date(root),
        duration_minutes=_parse_duration_minutes(root),
        maker_name=_clamp_str(_first_text(root, "maker", "studio", "label"), 255),
        director_name=_clamp_str(_first_text(root, "director"), 255),
        series_name=_clamp_str(_parse_series_name(root), 255),
        actors=tuple(name[:255] for name in _parse_actors(root)),
        tags=tuple(tag[:255] for tag in _parse_tags(root, movie_number=movie_number)),
    )


__all__ = ["MAX_NFO_BYTES", "ParsedMovieNfo", "parse_movie_nfo"]
