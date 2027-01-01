"""STRM 生态目录增量导出引擎（单进程锁 + 批量预加载 + 四段指纹差量）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger

from src.common.errors import ApiError
from src.common.image_store import read_image_bytes
from src.common.media_formats import (
    SUPPORTED_VIDEO_EXTENSIONS,
    normalize_media_resolution,
)
from src.common.media_paths import (
    image_pack_relative_path,
    media_image_root_path,
    normalize_asset_dir_name,
)
from src.common.strm_signatures import build_strm_actor_url, build_strm_media_url
from src.common.subtitle_paths import ensure_movie_subtitle_path
from src.common.utils import atomic_write_bytes
from src.i18n import translate
from src.model import (
    Actor,
    BackgroundTaskRun,
    Image,
    Media,
    MediaLibrary,
    MediaMediaTag,
    MediaTag,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieRating,
    MovieTag,
    Subtitle,
    Tag,
)
from src.model.playback.strm_export import (
    STRM_EXPORT_NFO_NAMING_BOTH,
    STRM_EXPORT_NFO_NAMING_MOVIE,
    STRM_EXPORT_NFO_NAMING_SAME_AS_STRM,
    StrmExportNfoNaming,
    normalize_strm_export_nfo_naming,
)
from src.service.helpers import with_movie_card_relations
from src.service.playback import strm_export_settings_service
from src.service.playback.provider_helpers import safe_relative_subpath
from src.service.playback.strm_export_nfo import (
    NfoActorInput,
    extract_stream_details,
    render_movie_nfo,
)
from src.service.playback.strm_export_settings_service import (
    STRM_EXPORT_SYNC_TASK_KEY,
)

STATE_MANIFEST_FILENAME = ".sakuramedia-export-state.json"
STATE_MANIFEST_VERSION = 1

_SYNC_LOCK = threading.Lock()
_ILLEGAL_FILENAME_CHARS = re.compile(r'[/\\:*?"<>|\x00]')
_MULTIPART_PATTERN = re.compile(
    r"(?i)(?:^|[-_.\s])(?:cd|part|pt|disc|disk)[\s_-]?([1-9]|[a-d])$"
)
_CATEGORY_NAMES = ("strm", "nfo", "artwork", "subtitle")


@dataclass(frozen=True)
class _ResolvedSubtitle:
    source_path: Path
    raw_file_path: str
    size: int
    mtime_ns: int
    suffix: str


@dataclass(frozen=True)
class _MovieExportPlan:
    entry_key: str
    library_id: int
    movie_id: int
    movie_number: str
    relative_dir: str
    strm_files: tuple[tuple[str, str], ...]
    nfo_filenames: tuple[str, ...]
    nfo_bytes: bytes
    artwork_items: tuple[tuple[str, str], ...]
    subtitle_items: tuple[tuple[str, Path], ...]
    strm_hash: str
    nfo_hash: str
    artwork_hash: str
    subtitle_hash: str


@dataclass(frozen=True)
class _PreloadedExportData:
    groups: dict[tuple[int, int], tuple[MediaLibrary, Movie, list[Media]]]
    actors_by_movie: dict[int, list[tuple[Actor, str | None]]]
    movie_tags_by_movie: dict[int, list[str]]
    media_tags_by_media: dict[int, list[str]]
    subtitles_by_movie: dict[int, list[Subtitle]]
    ratings_by_movie: dict[int, float]
    plot_images_by_movie: dict[int, list[str]]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return _sha256_bytes(encoded)


def _sanitize_name(value: str, *, fallback: str) -> str:
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", value or "").strip(" \t\r\n.")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned


def _safe_image_extension(origin: str) -> str:
    suffix = Path(origin or "").suffix.lower()
    if (
        suffix.startswith(".")
        and len(suffix) > 1
        and suffix[1:].isascii()
        and suffix[1:].isalnum()
    ):
        return suffix
    return ".jpg"


def _resolve_video_extension(file_name: str) -> str:
    suffix = Path(file_name or "").suffix.lower()
    return suffix if suffix in SUPPORTED_VIDEO_EXTENSIONS else ".mp4"


def _resolution_label(raw_resolution: str | None) -> str | None:
    normalized = normalize_media_resolution(raw_resolution)
    if normalized is None:
        return None
    width_text, height_text = normalized.split("x", 1)
    width, height = int(width_text), int(height_text)
    max_dim = max(width, height)
    if max_dim >= 3840:
        return "4K"
    if max_dim >= 2560:
        return "2K"
    if max_dim >= 1920:
        return "1080p"
    if max_dim >= 1280:
        return "720p"
    if max_dim > 0:
        return f"{height}p"
    return None


def _extract_part_number(file_name: str) -> int | None:
    stem = Path(file_name or "").stem
    match = _MULTIPART_PATTERN.search(stem)
    if match is None:
        return None
    token = match.group(1)
    if token.isdigit():
        return int(token)
    return ord(token.lower()) - ord("a") + 1


def _build_strm_entries(
    *,
    movie_dir: str,
    medias: Sequence[Media],
    media_tags_by_media: dict[int, list[str]],
    base_url: str,
    signing_secret: str,
) -> tuple[tuple[str, str], ...]:
    ordered_medias = sorted(
        medias,
        key=lambda media: ((media.file_name or "").casefold(), media.id),
    )

    def media_url(media: Media) -> str:
        ext = _resolve_video_extension(media.file_name)
        return build_strm_media_url(base_url, signing_secret, media.id, f"{movie_dir}{ext}")

    if len(ordered_medias) == 1:
        media = ordered_medias[0]
        return ((f"{movie_dir}.strm", media_url(media)),)

    part_numbers = [_extract_part_number(media.file_name) for media in ordered_medias]
    if (
        all(part is not None for part in part_numbers)
        and len(set(part_numbers)) == len(ordered_medias)
        and len(set(part_numbers)) >= 2
    ):
        paired = sorted(
            zip(ordered_medias, part_numbers, strict=True),
            key=lambda item: (item[1], item[0].id),
        )
        return tuple(
            (f"{movie_dir}-cd{part_num}.strm", media_url(media))
            for media, part_num in paired
        )

    raw_labels: list[tuple[Media, str]] = []
    label_counts: dict[str, int] = defaultdict(int)
    for media in ordered_medias:
        parts: list[str] = []
        quality = _resolution_label(media.resolution)
        if quality:
            parts.append(quality)
        tag_tokens = [
            sanitized
            for tag_name in sorted(set(media_tags_by_media.get(media.id, ())))
            if (sanitized := _sanitize_name(tag_name, fallback=""))
        ]
        if tag_tokens:
            parts.append(" ".join(tag_tokens))
        label = " ".join(parts).strip(" \t\r\n.") or f"media-{media.id}"
        raw_labels.append((media, label))
        label_counts[label.casefold()] += 1

    entries: list[tuple[str, str]] = []
    for media, label in raw_labels:
        final_label = (
            f"{label} #{media.id}" if label_counts[label.casefold()] > 1 else label
        )
        entries.append((f"{movie_dir} - {final_label}.strm", media_url(media)))
    return tuple(entries)


def _disambiguate_dir_names(base_names: dict[int, str]) -> dict[int, str]:
    """对同级目录名做大小写不敏感碰撞消歧，处理含既有 `_{id}` 名称的二次撞名。"""
    resolved = dict(base_names)
    while True:
        counts: dict[str, int] = defaultdict(int)
        for name in resolved.values():
            counts[name.casefold()] += 1
        colliding_ids = [
            item_id
            for item_id, name in resolved.items()
            if counts[name.casefold()] > 1
        ]
        if not colliding_ids:
            return resolved
        for item_id in colliding_ids:
            resolved[item_id] = f"{resolved[item_id]}_{item_id}"


def _preload_export_data(
    *,
    library_ids: list[int],
    export_extrafanart: bool,
) -> _PreloadedExportData:
    media_query, _thin_cover_alias = with_movie_card_relations(
        Media.select(Media, MediaLibrary, Movie)
        .join(MediaLibrary)
        .switch(Media)
        .join(Movie, on=(Media.movie == Movie.movie_number))
    )
    media_query = media_query.where(
        Media.movie.is_null(False),
        Media.valid == True,
        Movie.is_blacklisted == False,
    )
    if library_ids:
        media_query = media_query.where(Media.library.in_(library_ids))
    media_rows = list(
        media_query.order_by(Media.library_id.asc(), Movie.id.asc(), Media.id.asc())
    )

    groups: dict[tuple[int, int], tuple[MediaLibrary, Movie, list[Media]]] = {}
    movie_ids_set: set[int] = set()
    media_ids: list[int] = []
    for media in media_rows:
        library = media.library
        movie = media.movie
        key = (library.id, movie.id)
        movie_ids_set.add(movie.id)
        media_ids.append(media.id)
        existing = groups.get(key)
        if existing is None:
            groups[key] = (library, movie, [media])
        else:
            existing[2].append(media)

    if not movie_ids_set:
        return _PreloadedExportData(
            groups={},
            actors_by_movie={},
            movie_tags_by_movie={},
            media_tags_by_media={},
            subtitles_by_movie={},
            ratings_by_movie={},
            plot_images_by_movie={},
        )

    movie_ids = sorted(movie_ids_set)

    # 1. 演员关联与规范演员（沿 merged_into 批量解析，不触发逐条查询）
    movie_actor_links = list(
        MovieActor.select(MovieActor.movie_id, MovieActor.actor_id)
        .where(MovieActor.movie.in_(movie_ids))
        .order_by(MovieActor.id.asc())
        .tuples()
    )
    actors_by_id: dict[int, Actor] = {}
    pending_actor_ids = {actor_id for _movie_id, actor_id in movie_actor_links}
    while pending_actor_ids:
        batch = list(Actor.select().where(Actor.id.in_(pending_actor_ids)))
        for actor in batch:
            actors_by_id[actor.id] = actor
        next_ids = {
            actor.merged_into_id
            for actor in batch
            if actor.merged_into_id is not None and actor.merged_into_id not in actors_by_id
        }
        pending_actor_ids = next_ids

    actor_image_ids: set[int] = set()
    for actor in actors_by_id.values():
        if actor.profile_image_override_id is not None:
            actor_image_ids.add(actor.profile_image_override_id)
        if actor.profile_image_id is not None:
            actor_image_ids.add(actor.profile_image_id)
    actor_image_origins: dict[int, str] = {}
    if actor_image_ids:
        actor_image_origins = {
            image_id: origin
            for image_id, origin in (
                Image.select(Image.id, Image.origin)
                .where(Image.id.in_(actor_image_ids))
                .tuples()
            )
            if origin
        }

    def resolve_canonical_actor(actor_id: int) -> Actor | None:
        current = actors_by_id.get(actor_id)
        seen_hops: set[int] = set()
        while current is not None and current.merged_into_id is not None:
            if current.id in seen_hops:
                break
            seen_hops.add(current.id)
            current = actors_by_id.get(current.merged_into_id)
        return current

    actors_by_movie: dict[int, list[tuple[Actor, str | None]]] = defaultdict(list)
    seen_canonical_per_movie: dict[int, set[int]] = defaultdict(set)
    for movie_id, actor_id in movie_actor_links:
        canonical = resolve_canonical_actor(actor_id)
        if canonical is None or canonical.id in seen_canonical_per_movie[movie_id]:
            continue
        seen_canonical_per_movie[movie_id].add(canonical.id)
        image_origin = None
        if canonical.profile_image_override_id is not None:
            image_origin = actor_image_origins.get(canonical.profile_image_override_id)
        if image_origin is None and canonical.profile_image_id is not None:
            image_origin = actor_image_origins.get(canonical.profile_image_id)
        actors_by_movie[movie_id].append((canonical, image_origin))

    # 2. 影片标签
    movie_tags_by_movie: dict[int, list[str]] = defaultdict(list)
    for movie_id, tag_name in (
        MovieTag.select(MovieTag.movie_id, Tag.name)
        .join(Tag)
        .where(MovieTag.movie.in_(movie_ids))
        .tuples()
    ):
        if tag_name and tag_name.strip():
            movie_tags_by_movie[movie_id].append(tag_name.strip())

    # 3. 媒体文件标签
    media_tags_by_media: dict[int, list[str]] = defaultdict(list)
    for media_id, tag_name in (
        MediaMediaTag.select(MediaMediaTag.media_id, MediaTag.name)
        .join(MediaTag)
        .where(MediaMediaTag.media.in_(media_ids))
        .tuples()
    ):
        if tag_name and tag_name.strip():
            media_tags_by_media[media_id].append(tag_name.strip())

    # 4. 外挂字幕
    subtitles_by_movie: dict[int, list[Subtitle]] = defaultdict(list)
    for subtitle in (
        Subtitle.select()
        .where(Subtitle.movie.in_(movie_ids))
        .order_by(Subtitle.id.asc())
    ):
        subtitles_by_movie[subtitle.movie_id].append(subtitle)

    # 5. 影片个人评分
    ratings_by_movie: dict[int, float] = {
        movie_id: float(total_score)
        for movie_id, total_score in (
            MovieRating.select(MovieRating.movie_id, MovieRating.total_score)
            .where(MovieRating.movie.in_(movie_ids))
            .tuples()
        )
    }

    # 6. 剧情剧照（仅开启 export_extrafanart 时查询）
    plot_images_by_movie: dict[int, list[str]] = defaultdict(list)
    if export_extrafanart:
        for movie_id, origin in (
            MoviePlotImage.select(MoviePlotImage.movie_id, Image.origin)
            .join(Image)
            .where(MoviePlotImage.movie.in_(movie_ids))
            .order_by(MoviePlotImage.id.asc())
            .tuples()
        ):
            if origin:
                plot_images_by_movie[movie_id].append(origin)

    return _PreloadedExportData(
        groups=groups,
        actors_by_movie=actors_by_movie,
        movie_tags_by_movie=movie_tags_by_movie,
        media_tags_by_media=media_tags_by_media,
        subtitles_by_movie=subtitles_by_movie,
        ratings_by_movie=ratings_by_movie,
        plot_images_by_movie=plot_images_by_movie,
    )


def _safe_relative_parts(relative_path: str) -> tuple[str, ...] | None:
    """校验纯相对 POSIX 路径段，拒绝空串、绝对路径、空字节及 `.` / `..`。"""
    normalized = (relative_path or "").strip().replace("\\", "/")
    if not normalized or normalized.startswith("/") or "\x00" in normalized:
        return None
    parts = tuple(normalized.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _resolve_subpath_under_resolved_root(
    root_resolved: Path,
    relative_path: str,
) -> Path | None:
    """基于已规范化的根目录解析安全子路径，避免对 root 重复执行 resolve()。"""
    parts = _safe_relative_parts(relative_path)
    if parts is None:
        return None
    candidate = root_resolved.joinpath(*parts).resolve(strict=False)
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        return None
    return candidate


def _resolve_valid_subtitles(
    movie: Movie,
    subtitles: Sequence[Subtitle],
) -> list[_ResolvedSubtitle]:
    resolved: list[_ResolvedSubtitle] = []
    for subtitle in subtitles:
        try:
            absolute_path = ensure_movie_subtitle_path(movie, subtitle.file_path)
        except ApiError:
            logger.warning(
                "Skipping subtitle outside movie subtitle dir movie_number={} path={}",
                movie.movie_number,
                subtitle.file_path,
            )
            continue
        try:
            stat_result = absolute_path.stat()
        except OSError:
            continue
        if not stat.S_ISREG(stat_result.st_mode):
            continue
        resolved.append(
            _ResolvedSubtitle(
                source_path=absolute_path,
                raw_file_path=subtitle.file_path,
                size=stat_result.st_size,
                mtime_ns=stat_result.st_mtime_ns,
                suffix=absolute_path.suffix.lower(),
            )
        )
    return resolved


def _resolve_runtime_minutes(movie: Movie, medias: Sequence[Media]) -> int | None:
    if movie.duration_minutes and movie.duration_minutes > 0:
        return int(movie.duration_minutes)
    for media in medias:
        if media.duration_seconds and media.duration_seconds > 0:
            return max(1, int(media.duration_seconds) // 60)
    return None


def _stat_fingerprint(
    path: Path,
    cache: dict[Path, tuple[bool, int, int]],
) -> tuple[bool, int, int]:
    cached = cache.get(path)
    if cached is not None:
        return cached
    try:
        st = path.stat()
        fingerprint = (True, st.st_size, st.st_mtime_ns)
    except OSError:
        fingerprint = (False, 0, 0)
    cache[path] = fingerprint
    return fingerprint


def _scan_dir_entries(
    *,
    root_resolved: Path,
    parent_parts: tuple[str, ...],
    dir_cache: dict[tuple[str, ...], tuple[Path, dict[str, bool]] | None],
) -> tuple[Path, dict[str, bool]] | None:
    """按相对父目录缓存一次 scandir 文件名表，避免同目录多图重复 resolve/stat。"""
    if parent_parts in dir_cache:
        return dir_cache[parent_parts]
    candidate = root_resolved.joinpath(*parent_parts) if parent_parts else root_resolved
    resolved_parent = candidate.resolve(strict=False)
    if resolved_parent != root_resolved and not resolved_parent.is_relative_to(
        root_resolved
    ):
        dir_cache[parent_parts] = None
        return None
    entries: dict[str, bool] = {}
    try:
        with os.scandir(resolved_parent) as scanner:
            for entry in scanner:
                try:
                    entries[entry.name] = entry.is_symlink()
                except OSError:
                    entries[entry.name] = True
    except OSError:
        entries = {}
    result = (resolved_parent, entries)
    dir_cache[parent_parts] = result
    return result


def _lookup_image_file_fingerprint(
    *,
    root_resolved: Path,
    relative_parts: tuple[str, ...],
    dir_cache: dict[tuple[str, ...], tuple[Path, dict[str, bool]] | None],
    stat_cache: dict[Path, tuple[bool, int, int]],
    enforce_symlink_boundary: bool,
) -> list[Any] | None:
    scanned = _scan_dir_entries(
        root_resolved=root_resolved,
        parent_parts=relative_parts[:-1],
        dir_cache=dir_cache,
    )
    if scanned is None:
        return None if enforce_symlink_boundary else [False, 0, 0]
    resolved_parent, entries = scanned
    file_name = relative_parts[-1]
    if file_name not in entries:
        return [False, 0, 0]
    file_path = resolved_parent / file_name
    if enforce_symlink_boundary and entries[file_name]:
        resolved_file = file_path.resolve(strict=False)
        if not resolved_file.is_relative_to(root_resolved):
            return None
        return list(_stat_fingerprint(resolved_file, stat_cache))
    return list(_stat_fingerprint(file_path, stat_cache))


def _artwork_source_fingerprint(
    origin: str,
    *,
    image_root_resolved: Path,
    dir_cache: dict[tuple[str, ...], tuple[Path, dict[str, bool]] | None],
    stat_cache: dict[Path, tuple[bool, int, int]],
) -> list[Any]:
    pack_relative = image_pack_relative_path(origin)
    pack_fp: list[Any] | None = None
    if pack_relative is not None:
        pack_parts = _safe_relative_parts(pack_relative.as_posix())
        if pack_parts is not None:
            pack_fp = _lookup_image_file_fingerprint(
                root_resolved=image_root_resolved,
                relative_parts=pack_parts,
                dir_cache=dir_cache,
                stat_cache=stat_cache,
                enforce_symlink_boundary=False,
            )

    loose_parts = _safe_relative_parts(origin)
    loose_fp = (
        _lookup_image_file_fingerprint(
            root_resolved=image_root_resolved,
            relative_parts=loose_parts,
            dir_cache=dir_cache,
            stat_cache=stat_cache,
            enforce_symlink_boundary=True,
        )
        if loose_parts is not None
        else None
    )
    return [pack_fp, loose_fp]


def _resolve_nfo_filenames(
    nfo_naming: StrmExportNfoNaming,
    strm_stems: Sequence[str],
) -> tuple[str, ...]:
    """按 NFO 命名配置与当前 .strm 主名列表生成去重后的目标 NFO 文件名。"""
    candidates: list[str] = []
    if nfo_naming in {STRM_EXPORT_NFO_NAMING_MOVIE, STRM_EXPORT_NFO_NAMING_BOTH}:
        candidates.append("movie.nfo")
    if nfo_naming in {
        STRM_EXPORT_NFO_NAMING_SAME_AS_STRM,
        STRM_EXPORT_NFO_NAMING_BOTH,
    }:
        candidates.extend(f"{stem}.nfo" for stem in strm_stems)

    # 大小写不敏感去重，避免目录名恰为 movie 时在 macOS/SMB 上重复写入或误删。
    deduped: list[str] = []
    seen_folded: set[str] = set()
    for filename in candidates:
        folded = filename.casefold()
        if folded in seen_folded:
            continue
        seen_folded.add(folded)
        deduped.append(filename)
    return tuple(deduped)


def _build_export_plans(
    *,
    data: _PreloadedExportData,
    base_url: str,
    signing_secret: str,
    export_extrafanart: bool,
    nfo_naming: StrmExportNfoNaming,
) -> list[_MovieExportPlan]:
    if not data.groups:
        return []

    image_root_resolved = media_image_root_path().resolve()
    dir_cache: dict[tuple[str, ...], tuple[Path, dict[str, bool]] | None] = {}
    stat_cache: dict[Path, tuple[bool, int, int]] = {}
    libraries_by_id: dict[int, MediaLibrary] = {}
    movies_per_library: dict[int, dict[int, Movie]] = defaultdict(dict)
    for (library_id, movie_id), (library, movie, _medias) in data.groups.items():
        libraries_by_id[library_id] = library
        movies_per_library[library_id][movie_id] = movie

    library_dir_names = _disambiguate_dir_names(
        {
            library_id: _sanitize_name(library.name, fallback=f"library-{library_id}")
            for library_id, library in libraries_by_id.items()
        }
    )
    movie_dir_names_by_library = {
        library_id: _disambiguate_dir_names(
            {
                movie_id: normalize_asset_dir_name(movie.movie_number)
                for movie_id, movie in movies_by_id.items()
            }
        )
        for library_id, movies_by_id in movies_per_library.items()
    }

    plans: list[_MovieExportPlan] = []
    for (library_id, movie_id) in sorted(data.groups):
        _library, movie, medias = data.groups[(library_id, movie_id)]
        ordered_medias = sorted(
            medias,
            key=lambda media: ((media.file_name or "").casefold(), media.id),
        )
        library_dir = library_dir_names[library_id]
        movie_dir = movie_dir_names_by_library[library_id][movie_id]
        relative_dir = PurePosixPath(library_dir, movie_dir).as_posix()

        strm_files = _build_strm_entries(
            movie_dir=movie_dir,
            medias=ordered_medias,
            media_tags_by_media=data.media_tags_by_media,
            base_url=base_url,
            signing_secret=signing_secret,
        )
        strm_stems = [Path(filename).stem for filename, _url in strm_files]
        strm_hash = _sha256_json([[name, url] for name, url in strm_files])

        movie_tags = data.movie_tags_by_movie.get(movie_id, [])
        all_media_tags = [
            tag_name
            for media in ordered_medias
            for tag_name in data.media_tags_by_media.get(media.id, ())
        ]
        nfo_actors = [
            NfoActorInput(
                actor_id=actor.id,
                display_name=actor.display_name,
                thumb_url=(
                    build_strm_actor_url(
                        base_url,
                        signing_secret,
                        actor.id,
                        f"avatar{_safe_image_extension(image_origin)}",
                    )
                    if image_origin
                    else None
                ),
            )
            for actor, image_origin in data.actors_by_movie.get(movie_id, ())
        ]
        series_name = (
            movie.series.name
            if movie.series_id is not None and movie.series is not None
            else None
        )
        nfo_bytes = render_movie_nfo(
            movie_number=movie.movie_number,
            title=movie.title,
            summary=movie.summary,
            release_date=movie.release_date,
            runtime_minutes=_resolve_runtime_minutes(movie, ordered_medias),
            maker_name=movie.maker_name,
            director_name=movie.director_name,
            series_name=series_name,
            user_rating=data.ratings_by_movie.get(movie_id),
            genres=movie_tags,
            tags=[*movie_tags, *all_media_tags],
            actors=nfo_actors,
            stream_details=extract_stream_details(ordered_medias),
        )
        nfo_filenames = _resolve_nfo_filenames(nfo_naming, strm_stems)
        nfo_content_hash = _sha256_bytes(nfo_bytes)
        # 默认 movie.nfo 保持纯内容哈希，老用户升级后零重写；非默认模式纳入文件名列表以联动模式切换与 .strm 变化。
        nfo_hash = (
            nfo_content_hash
            if nfo_filenames == ("movie.nfo",)
            else _sha256_json([list(nfo_filenames), nfo_content_hash])
        )

        cover_origin = (
            movie.cover_image.origin
            if movie.cover_image_id is not None and movie.cover_image is not None
            else None
        )
        thin_cover_origin = (
            movie.thin_cover_image.origin
            if movie.thin_cover_image_id is not None
            and movie.thin_cover_image is not None
            else None
        )
        poster_origin = thin_cover_origin or cover_origin
        artwork_items_list: list[tuple[str, str]] = []
        if poster_origin:
            artwork_items_list.append(
                (f"poster{_safe_image_extension(poster_origin)}", poster_origin)
            )
        if cover_origin:
            cover_ext = _safe_image_extension(cover_origin)
            artwork_items_list.append((f"fanart{cover_ext}", cover_origin))
            artwork_items_list.append((f"thumb{cover_ext}", cover_origin))
        if export_extrafanart:
            for index, plot_origin in enumerate(
                data.plot_images_by_movie.get(movie_id, ()), start=1
            ):
                artwork_items_list.append(
                    (
                        f"extrafanart/fanart{index}{_safe_image_extension(plot_origin)}",
                        plot_origin,
                    )
                )
        artwork_items = tuple(artwork_items_list)
        # 纳入源松散图与 assets.zip 的轻量 stat 指纹（不解包），既能在补图/原地换图时自动自愈，
        # 又避免长期缺图或开关 extrafanart 时无谓重解包。
        artwork_hash = _sha256_json(
            [
                [
                    rel,
                    origin,
                    _artwork_source_fingerprint(
                        origin,
                        image_root_resolved=image_root_resolved,
                        dir_cache=dir_cache,
                        stat_cache=stat_cache,
                    ),
                ]
                for rel, origin in artwork_items
            ]
        )

        valid_subtitles = _resolve_valid_subtitles(
            movie, data.subtitles_by_movie.get(movie_id, ())
        )
        subtitle_items_list: list[tuple[str, Path]] = []
        if len(valid_subtitles) == 1:
            sub = valid_subtitles[0]
            for stem in strm_stems:
                subtitle_items_list.append((f"{stem}{sub.suffix}", sub.source_path))
        elif len(valid_subtitles) > 1:
            for stem in strm_stems:
                for index, sub in enumerate(valid_subtitles, start=1):
                    subtitle_items_list.append(
                        (f"{stem}.{index}{sub.suffix}", sub.source_path)
                    )
        subtitle_items = tuple(subtitle_items_list)
        subtitle_hash = _sha256_json(
            [
                strm_stems,
                [
                    [sub.raw_file_path, sub.size, sub.mtime_ns]
                    for sub in valid_subtitles
                ],
            ]
        )

        plans.append(
            _MovieExportPlan(
                entry_key=f"{library_id}:{movie_id}",
                library_id=library_id,
                movie_id=movie_id,
                movie_number=movie.movie_number,
                relative_dir=relative_dir,
                strm_files=strm_files,
                nfo_filenames=nfo_filenames,
                nfo_bytes=nfo_bytes,
                artwork_items=artwork_items,
                subtitle_items=subtitle_items,
                strm_hash=strm_hash,
                nfo_hash=nfo_hash,
                artwork_hash=artwork_hash,
                subtitle_hash=subtitle_hash,
            )
        )
    return plans


def _load_state_manifest(export_root: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """读取导出状态清单，返回 (有效条目字典, 清单是否完整加载无需修复)。"""
    manifest_path = export_root / STATE_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return {}, False
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(
            "Failed to read STRM export state manifest path={} detail={}",
            manifest_path,
            exc,
        )
        return {}, False
    if not isinstance(payload, dict) or payload.get("version") != STATE_MANIFEST_VERSION:
        return {}, False
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {}, False
    parsed = {
        str(key): value
        for key, value in entries.items()
        if isinstance(value, dict) and isinstance(value.get("relative_dir"), str)
    }
    return parsed, len(parsed) == len(entries)


def _atomic_link_or_copy(source_path: Path, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        try:
            if os.path.samefile(source_path, target_path):
                return
        except OSError:
            pass
    tmp_path = target_path.with_name(f".{target_path.name}.tmp-{uuid.uuid4().hex}")
    try:
        try:
            os.link(source_path, tmp_path)
        except OSError:
            shutil.copyfile(source_path, tmp_path)
        os.replace(tmp_path, target_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _save_state_manifest(
    export_root: Path, entries: dict[str, dict[str, Any]]
) -> None:
    payload = {
        "version": STATE_MANIFEST_VERSION,
        "entries": entries,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    atomic_write_bytes(
        export_root / STATE_MANIFEST_FILENAME,
        encoded,
        sync=False,
    )


def _prune_empty_dirs(start_dir: Path, *, stop_at: Path) -> None:
    current = start_dir.resolve(strict=False)
    stop_resolved = stop_at.resolve(strict=False)
    while current != stop_resolved and current.is_relative_to(stop_resolved):
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _remove_registered_files(
    *,
    export_root_resolved: Path,
    relative_dir: str,
    rel_files: Sequence[str],
    protected_paths: set[Path] | None = None,
) -> None:
    parent_dirs: set[Path] = set()
    for rel_file in rel_files:
        target = safe_relative_subpath(
            export_root_resolved, f"{relative_dir}/{rel_file}"
        )
        if target is None:
            continue
        if protected_paths is not None and target in protected_paths:
            continue
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Failed to remove stale STRM export file path={} detail={}",
                target,
                exc,
            )
            continue
        parent_dirs.add(target.parent)

    entry_dir = safe_relative_subpath(export_root_resolved, relative_dir)
    if entry_dir is not None:
        parent_dirs.add(entry_dir)

    for directory in sorted(parent_dirs, key=lambda path: len(path.parts), reverse=True):
        _prune_empty_dirs(directory, stop_at=export_root_resolved)


def _entry_all_files(entry: dict[str, Any]) -> list[str]:
    files_map = entry.get("files")
    if not isinstance(files_map, dict):
        return []
    result: list[str] = []
    for category in _CATEGORY_NAMES:
        items = files_map.get(category)
        if isinstance(items, list):
            result.extend(item for item in items if isinstance(item, str))
    return result


def _collect_protected_paths(
    export_root_resolved: Path,
    entries: dict[str, dict[str, Any]],
) -> set[Path]:
    protected: set[Path] = set()
    for entry in entries.values():
        relative_dir = entry.get("relative_dir")
        if not isinstance(relative_dir, str):
            continue
        entry_dir = _resolve_subpath_under_resolved_root(
            export_root_resolved, relative_dir
        )
        if entry_dir is None:
            continue
        for rel_file in _entry_all_files(entry):
            file_parts = _safe_relative_parts(rel_file)
            if file_parts is not None:
                protected.add(entry_dir.joinpath(*file_parts))
    return protected


def _write_category(
    *,
    category: str,
    plan: _MovieExportPlan,
    target_dir: Path,
) -> list[str]:
    if category == "strm":
        written: list[str] = []
        for filename, url in plan.strm_files:
            atomic_write_bytes(target_dir / filename, url.encode("utf-8"))
            written.append(filename)
        return written

    if category == "nfo":
        written = []
        for filename in plan.nfo_filenames:
            atomic_write_bytes(target_dir / filename, plan.nfo_bytes)
            written.append(filename)
        return written

    if category == "artwork":
        written = []
        bytes_cache: dict[str, bytes | None] = {}
        for rel_file, origin in plan.artwork_items:
            if origin not in bytes_cache:
                try:
                    bytes_cache[origin] = read_image_bytes(origin)
                except FileNotFoundError:
                    logger.warning(
                        "Skipping missing artwork during STRM export movie_number={} origin={}",
                        plan.movie_number,
                        origin,
                    )
                    bytes_cache[origin] = None
            image_bytes = bytes_cache[origin]
            if image_bytes is None:
                continue
            atomic_write_bytes(target_dir / rel_file, image_bytes)
            written.append(rel_file)
        return written

    if category == "subtitle":
        written = []
        for filename, source_path in plan.subtitle_items:
            _atomic_link_or_copy(source_path, target_dir / filename)
            written.append(filename)
        return written

    raise ValueError(f"Unknown STRM export category: {category}")


def _obsolete_category_files(
    target_dir: Path,
    old_files: Sequence[str] | None,
    written_files: Sequence[str],
) -> list[str]:
    """筛选待清理的过期文件，并在大小写不敏感文件系统上避免误删刚写入的同 inode 文件。"""
    written_set = set(written_files)
    written_by_folded = {item.casefold(): item for item in written_files}
    obsolete: list[str] = []
    for rel_file in old_files or ():
        if rel_file in written_set:
            continue
        matched_written = written_by_folded.get(rel_file.casefold())
        if matched_written is not None:
            try:
                if os.path.samefile(target_dir / rel_file, target_dir / matched_written):
                    continue
            except OSError:
                pass
        obsolete.append(rel_file)
    return obsolete


def _sync_single_plan(
    *,
    export_root_resolved: Path,
    plan: _MovieExportPlan,
    old_entry: dict[str, Any] | None,
    verify_existing_files: bool,
) -> tuple[dict[str, Any], str, tuple[str, list[str]] | None]:
    """同步单部影片目录，返回 (新清单项, 'created'|'updated'|'unchanged', 待延迟清理旧目录信息)。"""
    if _safe_relative_parts(plan.relative_dir) is None:
        raise ValueError(f"Invalid STRM target directory: {plan.relative_dir}")

    new_hashes = {
        "strm": plan.strm_hash,
        "nfo": plan.nfo_hash,
        "artwork": plan.artwork_hash,
        "subtitle": plan.subtitle_hash,
    }

    target_dir: Path | None = None

    def get_target_dir() -> Path:
        nonlocal target_dir
        if target_dir is None:
            resolved = _resolve_subpath_under_resolved_root(
                export_root_resolved, plan.relative_dir
            )
            if resolved is None:
                raise ValueError(f"Invalid STRM target directory: {plan.relative_dir}")
            target_dir = resolved
        return target_dir

    if old_entry is None or old_entry.get("relative_dir") != plan.relative_dir:
        resolved_target_dir = get_target_dir()
        written_files: dict[str, list[str]] = {}
        for category in _CATEGORY_NAMES:
            written_files[category] = _write_category(
                category=category,
                plan=plan,
                target_dir=resolved_target_dir,
            )
        new_entry = {
            "relative_dir": plan.relative_dir,
            "strm_hash": plan.strm_hash,
            "nfo_hash": plan.nfo_hash,
            "artwork_hash": plan.artwork_hash,
            "subtitle_hash": plan.subtitle_hash,
            "files": written_files,
        }
        deferred_old_dir_cleanup = (
            (old_entry["relative_dir"], _entry_all_files(old_entry))
            if old_entry is not None
            else None
        )
        return (
            new_entry,
            "created" if old_entry is None else "updated",
            deferred_old_dir_cleanup,
        )

    old_files_map = (
        old_entry.get("files") if isinstance(old_entry.get("files"), dict) else {}
    )
    resulting_files: dict[str, list[str]] = {}
    any_changed = False
    for category in _CATEGORY_NAMES:
        old_hash = old_entry.get(f"{category}_hash")
        raw_cat_files = old_files_map.get(category)
        old_cat_files = (
            list(raw_cat_files)
            if isinstance(raw_cat_files, list)
            and all(
                isinstance(item, str) and _safe_relative_parts(item) is not None
                for item in raw_cat_files
            )
            else None
        )
        if (
            old_hash == new_hashes[category]
            and old_cat_files is not None
            and (
                not verify_existing_files
                or all(
                    (get_target_dir() / rel_file).is_file()
                    for rel_file in old_cat_files
                )
            )
        ):
            resulting_files[category] = old_cat_files
            continue

        any_changed = True
        resolved_target_dir = get_target_dir()
        written_cat_files = _write_category(
            category=category,
            plan=plan,
            target_dir=resolved_target_dir,
        )
        resulting_files[category] = written_cat_files
        obsolete_files = _obsolete_category_files(
            resolved_target_dir, old_cat_files, written_cat_files
        )
        if obsolete_files:
            _remove_registered_files(
                export_root_resolved=export_root_resolved,
                relative_dir=plan.relative_dir,
                rel_files=obsolete_files,
            )

    new_entry = {
        "relative_dir": plan.relative_dir,
        "strm_hash": plan.strm_hash,
        "nfo_hash": plan.nfo_hash,
        "artwork_hash": plan.artwork_hash,
        "subtitle_hash": plan.subtitle_hash,
        "files": resulting_files,
    }
    return new_entry, ("updated" if any_changed else "unchanged"), None


def _resolve_trigger_type(reporter, trigger_type: str | None) -> str:
    if trigger_type is not None:
        return trigger_type
    task_run_id = getattr(reporter, "task_run_id", None) if reporter is not None else None
    if task_run_id is not None:
        task_run = BackgroundTaskRun.get_or_none(BackgroundTaskRun.id == task_run_id)
        if task_run is not None:
            return task_run.trigger_type
    return "manual"


def _emit_reporter(
    reporter,
    *,
    current: int,
    total: int,
    text: str,
    stats: dict[str, int],
) -> None:
    if reporter is None:
        return
    reporter.emit(
        current=current,
        total=total,
        text=text,
        summary_patch=dict(stats),
    )


def _should_emit_progress(completed: int, total: int) -> bool:
    if total <= 20:
        return True
    step = max(total // 20, 1)
    return completed == 1 or completed % step == 0 or completed == total


def run(
    *,
    reporter=None,
    trigger_type: str | None = None,
) -> dict[str, Any]:
    """执行一次 STRM 增量同步；未启用时定时触发静默跳过，手动触发报错。"""
    with _SYNC_LOCK:
        settings_row = strm_export_settings_service.get_row()
        resolved_trigger = _resolve_trigger_type(reporter, trigger_type)
        if not settings_row.enabled:
            if resolved_trigger == "scheduled":
                logger.info("STRM export sync skipped because feature is disabled")
                return {"skipped": True, "reason": "disabled"}
            raise ApiError(
                422,
                "strm_export_disabled",
                translate("errors.strm_export_disabled"),
            )

        normalized_root, normalized_base_url = (
            strm_export_settings_service.validate_active_config(
                export_root_path=settings_row.export_root_path,
                base_url=settings_row.base_url,
            )
        )
        export_root = Path(normalized_root)
        export_root.mkdir(parents=True, exist_ok=True)
        export_root_resolved = export_root.resolve()

        old_entries, manifest_loaded_cleanly = _load_state_manifest(export_root)
        # 定时任务信任状态清单跳过目标盘逐文件存在性扫描，仅在手动触发时对外部删失文件做自愈补写。
        verify_existing_files = resolved_trigger != "scheduled"
        if reporter is not None:
            reporter.emit(
                current=0,
                total=0,
                text=translate("tasks.strm_export_sync.progress.starting"),
            )

        library_ids = [int(item) for item in (settings_row.library_ids or [])]
        export_extrafanart = bool(settings_row.export_extrafanart)
        nfo_naming = normalize_strm_export_nfo_naming(settings_row.nfo_naming)
        data = _preload_export_data(
            library_ids=library_ids,
            export_extrafanart=export_extrafanart,
        )
        plans = _build_export_plans(
            data=data,
            base_url=normalized_base_url,
            signing_secret=settings_row.signing_secret,
            export_extrafanart=export_extrafanart,
            nfo_naming=nfo_naming,
        )

        total = len(plans)
        stats: dict[str, int] = {
            "total": total,
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "removed": 0,
            "failed": 0,
        }
        new_entries: dict[str, dict[str, Any]] = {}
        deferred_old_dir_cleanups: list[tuple[str, list[str]]] = []

        for completed, plan in enumerate(plans, start=1):
            old_entry = old_entries.get(plan.entry_key)
            try:
                updated_entry, outcome, old_dir_cleanup = _sync_single_plan(
                    export_root_resolved=export_root_resolved,
                    plan=plan,
                    old_entry=old_entry,
                    verify_existing_files=verify_existing_files,
                )
                new_entries[plan.entry_key] = updated_entry
                stats[outcome] += 1
                if old_dir_cleanup is not None:
                    deferred_old_dir_cleanups.append(old_dir_cleanup)
            except Exception as exc:
                stats["failed"] += 1
                if old_entry is not None:
                    new_entries[plan.entry_key] = old_entry
                logger.warning(
                    "STRM export sync failed for entry={} movie_number={} dir={} detail={}",
                    plan.entry_key,
                    plan.movie_number,
                    plan.relative_dir,
                    exc,
                )

            if _should_emit_progress(completed, total):
                _emit_reporter(
                    reporter,
                    current=completed,
                    total=total,
                    text=translate(
                        "tasks.strm_export_sync.progress.running",
                        current=completed,
                        **stats,
                    ),
                    stats=stats,
                )

        # 所有新条目落盘后再清理旧目录与过期条目，保护改名互换场景下同路径新文件不被误删。
        desired_keys = {plan.entry_key for plan in plans}
        stale_keys = sorted(set(old_entries) - desired_keys)
        if deferred_old_dir_cleanups or stale_keys:
            protected_paths = _collect_protected_paths(export_root_resolved, new_entries)

            for old_rel_dir, old_files in deferred_old_dir_cleanups:
                _remove_registered_files(
                    export_root_resolved=export_root_resolved,
                    relative_dir=old_rel_dir,
                    rel_files=old_files,
                    protected_paths=protected_paths,
                )

            for stale_key in stale_keys:
                stale_entry = old_entries[stale_key]
                _remove_registered_files(
                    export_root_resolved=export_root_resolved,
                    relative_dir=stale_entry["relative_dir"],
                    rel_files=_entry_all_files(stale_entry),
                    protected_paths=protected_paths,
                )
                stats["removed"] += 1

        if (
            not manifest_loaded_cleanly
            or stats["created"] > 0
            or stats["updated"] > 0
            or stats["removed"] > 0
        ):
            _save_state_manifest(export_root, new_entries)
        _emit_reporter(
            reporter,
            current=total,
            total=total,
            text=translate(
                "tasks.strm_export_sync.progress.completed",
                **stats,
            ),
            stats=stats,
        )
        return stats


__all__ = [
    "STATE_MANIFEST_FILENAME",
    "STATE_MANIFEST_VERSION",
    "STRM_EXPORT_SYNC_TASK_KEY",
    "run",
]
