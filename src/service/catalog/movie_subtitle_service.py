"""影片字幕查询、读取、删除、写入登记与外部扫描同步。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from src.common import build_signed_subtitle_url
from src.common.errors import ApiError
from src.common.media_paths import (
    MOVIE_SUBTITLE_EXTENSIONS,
    allocate_next_movie_subtitle_path,
    movie_subtitle_dir,
)
from src.common.runtime_time import utc_now_for_db
from src.common.subtitle_paths import ensure_movie_subtitle_path
from src.model import Movie, Subtitle
from src.schema.catalog.subtitles import (
    MovieSubtitleItemResource,
    MovieSubtitleListResource,
    SubtitleAsset,
    SubtitleContent,
    SubtitleImportResult,
    SubtitleImportStatus,
    SubtitleReadError,
)
from src.service.helpers import find_movie_by_number, require_movie_by_number

MAX_SUBTITLE_CONTENT_BYTES = 10 * 1024 * 1024
_NATURAL_SPLIT_PATTERN = re.compile(r"(\d+)")


@dataclass(frozen=True, slots=True)
class ExternalSubtitleCandidate:
    """外部扫描目录发现的单条外挂字幕候选。"""

    source_key: str
    file_name: str
    fingerprint: str
    source_ref: dict[str, Any]


def _normalize_display_name(filename: str | None, *, fallback: str) -> str:
    candidate = Path((filename or "").strip()).name.strip()
    resolved = candidate or fallback
    return resolved[:255]


def _subtitle_display_name(subtitle: Subtitle, absolute_path: Path) -> str:
    display = (subtitle.display_name or "").strip()
    return display or absolute_path.name


def _natural_sort_key(text: str) -> tuple[tuple[int, int | str], ...]:
    parts = _NATURAL_SPLIT_PATTERN.split(text.casefold())
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in parts
        if part
    )


def _prepare_movie_subtitle_target_path(
    movie_number: str, *, extension: str = ".srt"
) -> Path:
    normalized_extension = extension.lower()
    if not normalized_extension.startswith(".") or len(normalized_extension) > 16:
        raise ValueError("invalid subtitle extension")
    movie_subtitle_dir(movie_number).mkdir(parents=True, exist_ok=True)
    return allocate_next_movie_subtitle_path(movie_number, extension=normalized_extension)


def _write_subtitle_file_atomic(target_path: Path, content: bytes) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp-{uuid4().hex}")
    try:
        tmp_path.write_bytes(content)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _remove_subtitle_file(movie: Movie, file_path: str) -> None:
    try:
        absolute_path = ensure_movie_subtitle_path(movie, file_path)
    except (ApiError, OSError, RuntimeError):
        return
    try:
        absolute_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "Remove subtitle file failed movie_id={} path={} detail={}",
            movie.id,
            file_path,
            exc,
        )


def _sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _subtitle_row_sha256(movie: Movie, subtitle: Subtitle) -> str | None:
    try:
        absolute_path = ensure_movie_subtitle_path(movie, subtitle.file_path)
    except Exception as exc:
        logger.warning(
            "Subtitle path invalid movie_id={} subtitle_id={} detail={}",
            movie.id,
            subtitle.id,
            exc,
        )
        return None
    if not absolute_path.is_file():
        return None
    if subtitle.content_sha256:
        return subtitle.content_sha256
    return _sha256_file(absolute_path)


def resolve_subtitle_file_path(subtitle_id: int) -> Path:
    subtitle = Subtitle.get_or_none(Subtitle.id == subtitle_id)
    if subtitle is None:
        raise ApiError(404, "subtitle_not_found", "字幕不存在")
    return ensure_movie_subtitle_path(subtitle.movie, subtitle.file_path)


def _require_subtitle_movie(movie_id: int) -> Movie:
    movie = Movie.get_or_none(Movie.id == movie_id)
    if movie is None:
        raise SubtitleReadError("movie_not_found", "影片不存在")
    return movie


def _subtitle_query(movie: Movie):
    return (
        Subtitle.select(Subtitle)
        .where(Subtitle.movie == movie)
        .order_by(Subtitle.created_at.desc(), Subtitle.id.desc())
    )


def list_subtitle_assets(movie_id: int) -> tuple[SubtitleAsset, ...]:
    """纯读已登记字幕，跳过失效记录，不扫描、登记或清理文件。"""
    movie = _require_subtitle_movie(movie_id)
    items = []
    for subtitle in _subtitle_query(movie):
        try:
            path = ensure_movie_subtitle_path(movie, subtitle.file_path)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue
        except (ApiError, OSError, RuntimeError):
            continue
        items.append(
            SubtitleAsset(
                subtitle_id=subtitle.id,
                file_name=path.name,
                format=path.suffix.lower().lstrip("."),
                size_bytes=info.st_size,
                created_at=subtitle.created_at,
            )
        )
    return tuple(items)


def read_subtitle_content(movie_id: int, subtitle_id: int) -> SubtitleContent:
    movie = _require_subtitle_movie(movie_id)
    subtitle = Subtitle.get_or_none(
        (Subtitle.id == subtitle_id) & (Subtitle.movie == movie.id)
    )
    if subtitle is None:
        raise SubtitleReadError("subtitle_not_found", "该影片下不存在此字幕")
    try:
        path = ensure_movie_subtitle_path(movie, subtitle.file_path)
    except (ApiError, RuntimeError):
        raise SubtitleReadError("subtitle_path_invalid", "字幕路径非法") from None
    except OSError:
        raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问") from None
    try:
        if not path.is_file():
            raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问")
        with path.open("rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问")
            if info.st_size > MAX_SUBTITLE_CONTENT_BYTES:
                raise SubtitleReadError("subtitle_too_large", "字幕文件超过 10 MiB")
            # 文件读取期间可能增长，必须同时限制实际读取量。
            content = file.read(MAX_SUBTITLE_CONTENT_BYTES + 1)
    except OSError:
        raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问") from None
    if len(content) > MAX_SUBTITLE_CONTENT_BYTES:
        raise SubtitleReadError("subtitle_too_large", "字幕文件超过 10 MiB")
    return SubtitleContent(
        subtitle_id=subtitle.id,
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
    )


def get_movie_subtitles(movie_number: str) -> MovieSubtitleListResource:
    movie = require_movie_by_number(movie_number)
    resolved: list[tuple[tuple[tuple[int, int | str], ...], int, MovieSubtitleItemResource]] = []
    for subtitle in Subtitle.select().where(Subtitle.movie == movie):
        try:
            absolute_path = ensure_movie_subtitle_path(movie, subtitle.file_path)
        except ApiError:
            continue
        if not absolute_path.is_file():
            continue
        display_name = _subtitle_display_name(subtitle, absolute_path)
        resolved.append(
            (
                _natural_sort_key(display_name),
                subtitle.id,
                MovieSubtitleItemResource(
                    subtitle_id=subtitle.id,
                    url=build_signed_subtitle_url(subtitle.id),
                    created_at=subtitle.created_at,
                    file_name=display_name,
                    source_kind=subtitle.source_kind or Subtitle.SOURCE_KIND_LEGACY,
                ),
            )
        )
    resolved.sort(key=lambda entry: (entry[0], entry[1]))
    return MovieSubtitleListResource(
        movie_number=movie.movie_number,
        items=[entry[2] for entry in resolved],
    )


def delete_movie_subtitle(movie_number: str, subtitle_id: int) -> None:
    """删除单条非外部扫描来源的影片字幕及其缓存文件。"""
    movie = require_movie_by_number(movie_number)
    subtitle = Subtitle.get_or_none(
        (Subtitle.id == subtitle_id) & (Subtitle.movie == movie.id)
    )
    if subtitle is None:
        raise ApiError(404, "subtitle_not_found", "字幕不存在")
    if subtitle.source_kind == Subtitle.SOURCE_KIND_EXTERNAL_SCAN:
        raise ApiError(
            422,
            "external_scan_subtitle_readonly",
            "外部扫描库同步的字幕不支持直接删除，请在原目录修改后刷新",
            {"subtitle_id": subtitle.id},
        )
    file_path = subtitle.file_path
    subtitle.delete_instance()
    _remove_subtitle_file(movie, file_path)


def delete_external_scan_subtitle_records_for_library(
    library_id: int,
) -> list[tuple[Movie, str]]:
    """在事务内删除指定外部扫描库的字幕记录，返回待在事务外清理的 (movie, file_path)。"""
    rows = list(
        Subtitle.select(Subtitle, Movie)
        .join(Movie)
        .where(
            Subtitle.source_kind == Subtitle.SOURCE_KIND_EXTERNAL_SCAN,
            Subtitle.source_library_id == library_id,
        )
    )
    if not rows:
        return []
    Subtitle.delete().where(Subtitle.id.in_([row.id for row in rows])).execute()
    return [(row.movie, row.file_path) for row in rows]


def remove_subtitle_files(items: Sequence[tuple[Movie, str]]) -> None:
    """在数据库事务提交后批量删除已解绑字幕的物理缓存文件。"""
    for movie, file_path in items:
        _remove_subtitle_file(movie, file_path)


def movie_subtitle_hashes(movie: Movie) -> set[str]:
    """该影片已登记字幕的内容指纹集合。"""
    hashes: set[str] = set()
    for subtitle in Subtitle.select().where(Subtitle.movie == movie):
        digest = _subtitle_row_sha256(movie, subtitle)
        if digest:
            hashes.add(digest)
    return hashes


def import_subtitle_content(
    movie_number: str,
    content: bytes,
    filename: str,
    language: str | None = None,
    *,
    source_kind: str = Subtitle.SOURCE_KIND_PLUGIN,
) -> SubtitleImportResult:
    """按番号写入一段字幕内容（插件下载 / 托管导入场景）。"""
    del language  # Subtitle 模型暂无语言列，参数保留供后续版本使用。
    movie = find_movie_by_number(movie_number)
    if movie is None:
        return SubtitleImportResult(
            status=SubtitleImportStatus.MOVIE_NOT_FOUND,
            reason=f"影片不存在: {movie_number}",
        )

    suffix = Path(filename or "").suffix.lower()
    if suffix not in MOVIE_SUBTITLE_EXTENSIONS:
        return SubtitleImportResult(
            status=SubtitleImportStatus.INVALID_FORMAT,
            reason=f"不支持的扩展名: {suffix or '无'}（支持 {', '.join(MOVIE_SUBTITLE_EXTENSIONS)}）",
        )

    content_hash = hashlib.sha256(content).hexdigest()
    if content_hash in movie_subtitle_hashes(movie):
        return SubtitleImportResult(status=SubtitleImportStatus.DUPLICATE)

    target_path = _prepare_movie_subtitle_target_path(
        movie.movie_number, extension=suffix
    )
    _write_subtitle_file_atomic(target_path, content)
    subtitle = Subtitle.create(
        movie=movie,
        file_path=str(target_path),
        display_name=_normalize_display_name(filename, fallback=target_path.name),
        source_kind=source_kind,
        content_sha256=content_hash,
    )
    return SubtitleImportResult(
        status=SubtitleImportStatus.IMPORTED,
        subtitle_id=subtitle.id,
    )


def _source_root_key(source_key: str | None) -> str | None:
    if not source_key or ":" not in source_key:
        return None
    return source_key.split(":", 1)[0]


def sync_external_movie_subtitles(
    movie: Movie,
    *,
    library_id: int,
    candidates: Sequence[ExternalSubtitleCandidate],
    read_bytes: Callable[[ExternalSubtitleCandidate, int], bytes | None],
    protected_root_keys: Collection[str] = (),
) -> dict[str, int]:
    """按 (movie, library_id) 对外部扫描目录的外挂字幕执行增量对账。

    仅增删改 ``source_kind == external_scan`` 且属于 ``library_id`` 的记录，
    绝不修改插件、托管导入或其他媒体库的字幕。
    """
    stats = {"imported": 0, "updated": 0, "removed": 0, "unchanged": 0}
    protected_roots = set(protected_root_keys)

    deduped_candidates: dict[str, ExternalSubtitleCandidate] = {}
    for cand in candidates:
        suffix = Path(cand.file_name or "").suffix.lower()
        if suffix not in MOVIE_SUBTITLE_EXTENSIONS:
            continue
        deduped_candidates.setdefault(cand.source_key, cand)

    ordered_candidates = sorted(
        deduped_candidates.values(),
        key=lambda item: (_natural_sort_key(item.file_name), item.source_key),
    )

    all_rows = list(
        Subtitle.select().where(Subtitle.movie == movie).order_by(Subtitle.id.asc())
    )
    owned_rows: list[Subtitle] = []
    other_hashes: set[str] = set()
    for row in all_rows:
        if (
            row.source_kind == Subtitle.SOURCE_KIND_EXTERNAL_SCAN
            and row.source_library_id == library_id
        ):
            owned_rows.append(row)
        else:
            digest = _subtitle_row_sha256(movie, row)
            if digest:
                other_hashes.add(digest)

    existing_by_key: dict[str, Subtitle] = {}
    seen_hashes: set[str] = set()
    stale_rows: list[Subtitle] = []
    for row in owned_rows:
        key = row.source_key or ""
        if key and key in deduped_candidates and key not in existing_by_key:
            existing_by_key[key] = row
        elif _source_root_key(key) in protected_roots:
            digest = _subtitle_row_sha256(movie, row)
            if digest:
                seen_hashes.add(digest)
        else:
            stale_rows.append(row)

    # 先清理磁盘已消失的陈旧外扫字幕，避免文件改名但内容不变时被误判为重复。
    if stale_rows:
        Subtitle.delete().where(
            Subtitle.id.in_([row.id for row in stale_rows])
        ).execute()
        for row in stale_rows:
            _remove_subtitle_file(movie, row.file_path)
        stats["removed"] = len(stale_rows)

    for cand in ordered_candidates:
        suffix = Path(cand.file_name).suffix.lower()
        display_name = _normalize_display_name(cand.file_name, fallback=cand.file_name)
        existing = existing_by_key.get(cand.source_key)

        if existing is not None:
            try:
                existing_path = ensure_movie_subtitle_path(movie, existing.file_path)
                file_exists = existing_path.is_file()
            except (ApiError, OSError, RuntimeError):
                existing_path = None
                file_exists = False

            if (
                file_exists
                and existing.source_fingerprint == cand.fingerprint
                and existing.content_sha256
            ):
                if existing.display_name != display_name:
                    existing.display_name = display_name
                    existing.updated_at = utc_now_for_db()
                    existing.save(only=[Subtitle.display_name, Subtitle.updated_at])
                seen_hashes.add(existing.content_sha256)
                stats["unchanged"] += 1
                continue

            raw = read_bytes(cand, MAX_SUBTITLE_CONTENT_BYTES)
            if raw is None:
                if existing.content_sha256:
                    seen_hashes.add(existing.content_sha256)
                continue

            new_hash = hashlib.sha256(raw).hexdigest()
            content_changed = (not file_exists) or (existing.content_sha256 != new_hash)
            if existing_path is not None and existing_path.suffix.lower() == suffix:
                if content_changed:
                    _write_subtitle_file_atomic(existing_path, raw)
                existing.display_name = display_name
                existing.source_fingerprint = cand.fingerprint
                existing.content_sha256 = new_hash
                existing.updated_at = utc_now_for_db()
                existing.save(
                    only=[
                        Subtitle.display_name,
                        Subtitle.source_fingerprint,
                        Subtitle.content_sha256,
                        Subtitle.updated_at,
                    ]
                )
            else:
                old_file_path = existing.file_path
                target_path = _prepare_movie_subtitle_target_path(
                    movie.movie_number, extension=suffix
                )
                _write_subtitle_file_atomic(target_path, raw)
                existing.file_path = str(target_path)
                existing.display_name = display_name
                existing.source_fingerprint = cand.fingerprint
                existing.content_sha256 = new_hash
                existing.updated_at = utc_now_for_db()
                existing.save(
                    only=[
                        Subtitle.file_path,
                        Subtitle.display_name,
                        Subtitle.source_fingerprint,
                        Subtitle.content_sha256,
                        Subtitle.updated_at,
                    ]
                )
                _remove_subtitle_file(movie, old_file_path)

            seen_hashes.add(new_hash)
            if content_changed:
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
            continue

        raw = read_bytes(cand, MAX_SUBTITLE_CONTENT_BYTES)
        if raw is None:
            continue
        new_hash = hashlib.sha256(raw).hexdigest()
        if new_hash in other_hashes or new_hash in seen_hashes:
            continue

        target_path = _prepare_movie_subtitle_target_path(
            movie.movie_number, extension=suffix
        )
        _write_subtitle_file_atomic(target_path, raw)
        Subtitle.create(
            movie=movie,
            file_path=str(target_path),
            display_name=display_name,
            source_kind=Subtitle.SOURCE_KIND_EXTERNAL_SCAN,
            source_library_id=library_id,
            source_key=cand.source_key,
            source_fingerprint=cand.fingerprint,
            content_sha256=new_hash,
        )
        seen_hashes.add(new_hash)
        stats["imported"] += 1

    return stats
