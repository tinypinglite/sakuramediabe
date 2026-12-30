"""外部扫描媒体库（external_scan）增量双向对账、身份重链与定时调度引擎。"""

from __future__ import annotations

import fnmatch
import time
from collections import defaultdict
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from loguru import logger
from PIL import Image as PillowImage
from PIL import UnidentifiedImageError

from src.common import normalize_movie_number
from src.common.errors import ApiError
from src.common.media_formats import (
    is_supported_video_file_name,
    normalize_media_resolution,
)
from src.common.media_paths import media_image_root_path
from src.common.movie_numbers import (
    parse_movie_number_from_text,
    subtitle_matches_movie_number,
)
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_CONTENT_KIND_VIDEO,
    LIBRARY_MODE_EXTERNAL_SCAN,
    BackgroundTaskRun,
    Image,
    Media,
    MediaLibrary,
    MediaThumbnail,
    Movie,
    StorageConnection,
    VideoItem,
    get_database,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ExternalScanEntry,
    IndexedExternalMedia,
    ProviderOperationError,
    ProviderUnavailableError,
    ScanRootSpec,
    supports_external_scan_storage,
)
from src.schema.playback.media_libraries import MediaLibraryScanAcceptedResponse
from src.service.catalog import movie_subtitle_service
from src.service.catalog.actor_resolution_service import ActorLookupIndex
from src.service.catalog.movie_image_service import _EXTENSION_FORMATS
from src.service.catalog.movie_metadata_service import CatalogImportService
from src.service.catalog.nfo_import_service import (
    MAX_SIDECAR_IMAGE_BYTES,
    DirSidecarIndex,
    compute_nfo_fingerprint,
    import_movie_from_nfo,
    is_dedicated_movie_directory,
    load_nfo_for_entry,
    match_sidecar_images,
    match_sidecar_nfo,
    strip_multipart_suffix,
    validate_sidecar_image_bytes,
)
from src.service.catalog.nfo_parser import ParsedMovieNfo
from src.service.catalog.plugin_sources import (
    MetadataSourceError,
    MetadataSourceService,
)
from src.service.helpers import find_movie_by_number
from src.service.playback import (
    media_library_service,
    media_tag_service,
    media_thumbnail_storage,
)
from src.service.playback.media_metadata_probe_service import load_pyav
from src.service.playback.operation_locks import (
    LIBRARY_LOCK,
    STORAGE_CONNECTION_LOCK,
    media_operation_lock,
)
from src.service.playback.provider_helpers import (
    external_scan_connection_scope_key,
    library_handle_for,
    media_handle_for,
    normalize_content_hashes,
    provider_error,
    require_scan_library,
)
from src.service.system.activity import task_runs
from src.service.videos import video_item_service

EXTERNAL_LIBRARY_SCAN_TASK_KEY = media_library_service.EXTERNAL_LIBRARY_SCAN_TASK_KEY
EXTERNAL_LIBRARY_AUTO_SCAN_TICK_TASK_KEY = "external_library_auto_scan_tick"

# 存量有效媒体 >= 此数量但本轮某扫描根返回 0 条视频时，触发空目录保护拒绝自动批量置失效。
EMPTY_ROOT_PROTECTION_THRESHOLD = 20
_CLOUD_PROVIDERS_NEED_CONN_LOCK = frozenset({"cloud115", "guangyapan"})


def _normalize_relative_path(raw: str) -> str | None:
    cleaned = (raw or "").strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        return None
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        return None
    return "/".join(parts)


def _folder_of(relative_path: str) -> str:
    parent = PurePosixPath(relative_path).parent.as_posix()
    return "" if parent == "." else parent


def _matches_exclude(
    relative_path: str, name: str, patterns: Sequence[str]
) -> bool:
    for pattern in patterns:
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(relative_path, pattern):
            return True
    return False


def _utc_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _active_scan_run_for_library(library_id: int) -> BackgroundTaskRun | None:
    return (
        BackgroundTaskRun.select()
        .where(
            BackgroundTaskRun.task_key == EXTERNAL_LIBRARY_SCAN_TASK_KEY,
            BackgroundTaskRun.mutex_key == f"external_scan_lib:{library_id}",
            BackgroundTaskRun.state.in_(("pending", "running")),
        )
        .order_by(BackgroundTaskRun.id.desc())
        .first()
    )


def enqueue_scan(
    library_id: int,
    *,
    trigger_type: str = "manual",
    allow_empty_root: bool = False,
) -> MediaLibraryScanAcceptedResponse:
    library = require_scan_library(library_id)
    existing = _active_scan_run_for_library(library.id)
    if existing is not None:
        return MediaLibraryScanAcceptedResponse(
            task_run_id=existing.id,
            task_key=existing.task_key,
            state=existing.state,
        )
    scope_key = external_scan_connection_scope_key(
        connection_id=library.connection_id
    )
    task_run = task_runs.create_task_run(
        task_key=EXTERNAL_LIBRARY_SCAN_TASK_KEY,
        task_name=f"扫描媒体库 · {library.name}",
        trigger_type=trigger_type,
        mutex_key=f"external_scan_lib:{library.id}",
        scope_key=scope_key,
        params={
            "library_id": library.id,
            "trigger": trigger_type,
            "allow_empty_root": bool(allow_empty_root),
        },
    )
    return MediaLibraryScanAcceptedResponse(
        task_run_id=task_run.id,
        task_key=task_run.task_key,
        state=task_run.state,
    )


def _latest_failed_scan_at(library_id: int) -> datetime | None:
    run = (
        BackgroundTaskRun.select(
            BackgroundTaskRun.finished_at, BackgroundTaskRun.updated_at
        )
        .where(
            BackgroundTaskRun.task_key == EXTERNAL_LIBRARY_SCAN_TASK_KEY,
            BackgroundTaskRun.mutex_key == f"external_scan_lib:{library_id}",
            BackgroundTaskRun.state == "failed",
        )
        .order_by(BackgroundTaskRun.id.desc())
        .first()
    )
    if run is None:
        return None
    return run.finished_at or run.updated_at


def _due_auto_scan_libraries() -> list[MediaLibrary]:
    now = utc_now_for_db()
    due: list[MediaLibrary] = []
    libraries = (
        MediaLibrary.select()
        .where(MediaLibrary.library_mode == LIBRARY_MODE_EXTERNAL_SCAN)
        .order_by(MediaLibrary.id.asc())
    )
    for library in libraries:
        cfg = library.scan_settings or {}
        if not cfg.get("auto_scan_enabled", True):
            continue
        interval_minutes = int(cfg.get("scan_interval_minutes") or 1440)
        if library.last_scan_at is not None and (
            now - library.last_scan_at < timedelta(minutes=interval_minutes)
        ):
            continue
        # 失败退避：避免 Cookie 失效或离线时按 5 分钟 cron 无限重试。
        failure_cooldown = timedelta(minutes=min(max(interval_minutes, 15), 60))
        latest_failed = _latest_failed_scan_at(library.id)
        if latest_failed is not None and (now - latest_failed < failure_cooldown):
            continue
        if _active_scan_run_for_library(library.id) is not None:
            continue
        due.append(library)
    return due


def has_due_auto_scan_libraries() -> bool:
    return bool(_due_auto_scan_libraries())


def enqueue_due_auto_scans() -> dict[str, int]:
    due = _due_auto_scan_libraries()
    queued = 0
    for library in due:
        try:
            enqueue_scan(library.id, trigger_type="scheduled", allow_empty_root=False)
            queued += 1
        except Exception as exc:
            logger.warning(
                "Enqueue due auto scan failed library_id={} detail={}",
                library.id,
                exc,
            )
    return {"due_libraries": len(due), "queued_scans": queued}


def _safe_read_sidecar(
    storage: Any, entry: ExternalScanEntry, max_bytes: int
) -> bytes | None:
    try:
        data = storage.read_sidecar_bytes(source_ref=entry.source_ref, max_bytes=max_bytes)
        if isinstance(data, bytes) and len(data) <= max_bytes:
            return data
    except ProviderOperationError as exc:
        logger.warning(
            "External scan sidecar read failed path={} code={} detail={}",
            entry.relative_path,
            exc.code,
            exc.safe_message,
        )
    except Exception as exc:
        logger.warning(
            "External scan sidecar read unexpected error path={} detail={}",
            entry.relative_path,
            exc,
        )
    return None


def _save_video_sidecar_cover(
    video: VideoItem,
    *,
    storage: Any,
    video_entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
) -> bool:
    """尝试从同目录加载与普通视频同名的侧车封面图。"""
    stem = PurePosixPath(video_entry.name).stem.casefold()
    by_stem = {PurePosixPath(img.name).stem.casefold(): img for img in sidecars.images}
    picked = (
        by_stem.get(stem)
        or by_stem.get(f"{stem}-poster")
        or by_stem.get(f"{stem}-thumb")
        or by_stem.get(f"{stem}-fanart")
    )
    if picked is None:
        return False
    raw = _safe_read_sidecar(storage, picked, MAX_SIDECAR_IMAGE_BYTES)
    if raw is None:
        return False
    suffix = PurePosixPath(picked.name).suffix.lower()
    if suffix not in _EXTENSION_FORMATS:
        return False
    try:
        with PillowImage.open(BytesIO(raw)) as img:
            if img.format not in _EXTENSION_FORMATS[suffix]:
                return False
            cover_path = (
                media_image_root_path() / "videos" / str(video.id) / "cover" / "0.webp"
            )
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            img.convert("RGB").save(cover_path, format="WEBP", quality=80)
    except (UnidentifiedImageError, OSError, ValueError):
        return False
    relative = cover_path.relative_to(media_image_root_path()).as_posix()
    with get_database().atomic():
        image = Image.create(origin=relative)
        video.cover_image = image
        video.save(only=[VideoItem.cover_image, VideoItem.updated_at])
    return True


def _generate_video_cover_from_storage(
    *, storage: Any, video: VideoItem, media: Media
) -> None:
    open_cover = getattr(storage, "open_cover_source", None)
    if not callable(open_cover):
        return
    try:
        with open_cover(media=media_handle_for(media)) as source:
            video_item_service.generate_cover(video, source)
    except Exception as exc:
        logger.debug(
            "External scan video cover skipped video_id={} media_id={} detail={}",
            video.id,
            media.id,
            exc,
        )


def generate_unmatched_preview_image(
    *, storage: Any, media: Media
) -> Image | None:
    """为未匹配 JAV 媒体按需抽取单张首帧预览图，不进入全量缩略图队列。"""
    pyav = load_pyav()
    open_cover = getattr(storage, "open_cover_source", None)
    if pyav is None or not callable(open_cover):
        return None
    preview_path = (
        media_image_root_path() / "unmatched" / str(media.id) / "preview.webp"
    )
    try:
        with open_cover(media=media_handle_for(media)) as source:
            with pyav.open(source) as container:
                if not container.streams.video:
                    return None
                frame = next(container.decode(container.streams.video[0]))
                preview_path.parent.mkdir(parents=True, exist_ok=True)
                frame.to_image().save(preview_path, format="WEBP", quality=78)
        relative = preview_path.relative_to(media_image_root_path()).as_posix()
        with get_database().atomic():
            image = Image.create(origin=relative)
            media.preview_image = image
            media.save(only=[Media.preview_image, Media.updated_at])
        return image
    except Exception as exc:
        logger.debug(
            "Unmatched preview generation skipped media_id={} detail={}",
            media.id,
            exc,
        )
        return None


def _subtitle_entry_fingerprint(entry: ExternalScanEntry) -> str:
    """基于大小、修改时间或内容哈希生成外扫字幕轻量指纹。"""
    stamp = (
        entry.content_sha1
        or entry.content_md5
        or (
            str(int(entry.modified_at.timestamp() * 1_000_000))
            if entry.modified_at is not None
            else "0"
        )
    )
    return f"{entry.size_bytes}:{stamp}"[:128]


def _match_sidecar_subtitles(
    *,
    movie_number: str,
    video_entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
) -> list[ExternalScanEntry]:
    if not sidecars.subtitles:
        return []
    stem = PurePosixPath(video_entry.name).stem.casefold()
    base_stem = strip_multipart_suffix(stem).casefold()
    matched_entries: list[ExternalScanEntry] = []
    for sub in sidecars.subtitles:
        sub_stem = PurePosixPath(sub.name).stem.casefold()
        matched = (
            sub_stem == stem
            or sub_stem == base_stem
            or sub_stem.startswith((f"{stem}.", f"{base_stem}."))
            or (
                sidecars.is_dedicated_single_movie_dir
                and subtitle_matches_movie_number(sub.name, movie_number)
            )
        )
        if matched:
            matched_entries.append(sub)
    return matched_entries


def _build_external_subtitle_candidates(
    *,
    root_key: str,
    movie_number: str,
    video_entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
) -> list[movie_subtitle_service.ExternalSubtitleCandidate]:
    return [
        movie_subtitle_service.ExternalSubtitleCandidate(
            source_key=f"{root_key}:{sub.relative_path}",
            file_name=sub.name,
            fingerprint=_subtitle_entry_fingerprint(sub),
            source_ref=dict(sub.source_ref),
        )
        for sub in _match_sidecar_subtitles(
            movie_number=movie_number,
            video_entry=video_entry,
            sidecars=sidecars,
        )
    ]


def _sync_external_subtitle_buckets(
    *,
    storage: Any,
    library_id: int,
    candidates_by_movie: dict[str, dict[str, movie_subtitle_service.ExternalSubtitleCandidate]],
    skipped_movies: set[str],
    protected_root_keys: set[str],
) -> None:
    target_numbers = sorted(set(candidates_by_movie) - skipped_movies)
    if not target_numbers:
        return
    movies_by_number = {
        movie.movie_number: movie
        for movie in Movie.select().where(Movie.movie_number.in_(target_numbers))
    }

    def _read_candidate(
        candidate: movie_subtitle_service.ExternalSubtitleCandidate, max_bytes: int
    ) -> bytes | None:
        return _safe_read_sidecar(
            storage,
            ExternalScanEntry(
                source_ref=candidate.source_ref,
                relative_path=candidate.source_key,
                name=candidate.file_name,
                kind="subtitle",
                size_bytes=0,
                modified_at=None,
            ),
            max_bytes,
        )

    for movie_number in target_numbers:
        movie = movies_by_number.get(movie_number)
        if movie is None:
            continue
        try:
            movie_subtitle_service.sync_external_movie_subtitles(
                movie,
                library_id=library_id,
                candidates=list(candidates_by_movie[movie_number].values()),
                read_bytes=_read_candidate,
                protected_root_keys=protected_root_keys,
            )
        except Exception as exc:
            logger.warning(
                "External scan subtitle sync failed library_id={} movie={} detail={}",
                library_id,
                movie.movie_number,
                exc,
            )


def _build_sidecar_index(
    entries_by_root: dict[str, list[ExternalScanEntry]],
    videos_by_key: dict[tuple[str, str], ExternalScanEntry],
) -> dict[tuple[str, str], DirSidecarIndex]:
    videos_by_dir: dict[tuple[str, str], list[ExternalScanEntry]] = defaultdict(list)
    for (root_key, rel_path), entry in videos_by_key.items():
        videos_by_dir[(root_key, _folder_of(rel_path))].append(entry)

    nfos: dict[tuple[str, str], list[ExternalScanEntry]] = defaultdict(list)
    images: dict[tuple[str, str], list[ExternalScanEntry]] = defaultdict(list)
    subtitles: dict[tuple[str, str], list[ExternalScanEntry]] = defaultdict(list)
    extrafanart: dict[tuple[str, str], list[ExternalScanEntry]] = defaultdict(list)

    for root_key, entries in entries_by_root.items():
        for entry in entries:
            if entry.kind == "video" or entry.kind == "other":
                continue
            folder = _folder_of(entry.relative_path)
            if entry.kind == "nfo":
                nfos[(root_key, folder)].append(entry)
            elif entry.kind == "subtitle":
                subtitles[(root_key, folder)].append(entry)
            elif entry.kind == "image":
                folder_pure = PurePosixPath(folder)
                if folder_pure.name.casefold() == "extrafanart":
                    parent_dir = folder_pure.parent.as_posix()
                    parent_dir = "" if parent_dir == "." else parent_dir
                    extrafanart[(root_key, parent_dir)].append(entry)
                else:
                    images[(root_key, folder)].append(entry)

    all_dirs = (
        set(videos_by_dir) | set(nfos) | set(images) | set(subtitles) | set(extrafanart)
    )
    result: dict[tuple[str, str], DirSidecarIndex] = {}
    for key in all_dirs:
        dir_videos = videos_by_dir.get(key, [])
        result[key] = DirSidecarIndex(
            nfos=tuple(nfos.get(key, ())),
            images=tuple(images.get(key, ())),
            subtitles=tuple(subtitles.get(key, ())),
            extrafanart_images=tuple(extrafanart.get(key, ())),
            is_dedicated_single_movie_dir=is_dedicated_movie_directory(dir_videos),
        )
    return result


def _native_hash_key(obj: object) -> tuple[str, str, int] | None:
    size = int(getattr(obj, "size_bytes", getattr(obj, "file_size_bytes", 0)) or 0)
    if size <= 0:
        return None
    for attr in ("content_sha1", "content_md5", "content_gcid"):
        val = getattr(obj, attr, None)
        if isinstance(val, str) and val.strip():
            return (attr, val.strip().lower(), size)
    return None


def _compute_local_file_hash_if_fast(
    *, library: MediaLibrary, storage: Any, media: Media
) -> None:
    """本地存储扫描期直接计算采样 hash；网盘若有原生 hash 则留给后台任务错峰补齐。"""
    if media.file_hash:
        return
    has_native_hash = bool(
        media.content_sha1 or media.content_md5 or media.content_gcid
    )
    if library.provider_key != "local" and has_native_hash:
        return
    try:
        file_hash = storage.compute_file_hash(media=media_handle_for(media))
    except Exception as exc:
        logger.debug(
            "External scan file hash deferred media_id={} detail={}", media.id, exc
        )
        return
    if isinstance(file_hash, str) and file_hash:
        media.file_hash = file_hash
        media.save(only=[Media.file_hash])


def _sidecar_nfo_fingerprint(
    entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
    *,
    enabled: bool,
) -> str | None:
    if not enabled:
        return None
    return compute_nfo_fingerprint(match_sidecar_nfo(entry, sidecars))


def _resolve_jav_movie_for_entry(
    *,
    library: MediaLibrary,
    storage: Any,
    entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
    scan_cfg: dict[str, Any],
    actor_lookup: ActorLookupIndex,
    catalog_import: CatalogImportService,
    supports_sidecars: bool = True,
    online_scrape_cache: dict[str, tuple[Movie | None, str | None]] | None = None,
) -> tuple[Movie | None, str | None, str | None, str, str | None]:
    """三段 JAV 元数据管线：NFO → 可选在线回退 → unmatched。

    返回 (movie, parsed_movie_number, nfo_fingerprint, error_reason_or_empty, error_detail_or_none)。
    """
    prefer_nfo = supports_sidecars and bool(scan_cfg.get("prefer_local_nfo", True))
    fallback_online = bool(scan_cfg.get("fallback_online_scrape", True))
    lock_nfo = supports_sidecars and bool(scan_cfg.get("lock_nfo_metadata", True))
    import_extrafanart = supports_sidecars and bool(
        scan_cfg.get("import_sidecar_extrafanart", False)
    )

    fallback_number = parse_movie_number_from_text(
        f"{entry.name} {entry.relative_path}"
    )
    nfo_entry = None
    parsed_nfo = None
    if prefer_nfo:
        nfo_entry, parsed_nfo = load_nfo_for_entry(
            video_entry=entry,
            sidecars=sidecars,
            read_bytes=lambda target, limit: _safe_read_sidecar(storage, target, limit),
            fallback_number=fallback_number,
        )
    nfo_fp = compute_nfo_fingerprint(nfo_entry) if supports_sidecars else None

    if parsed_nfo is not None:
        cover_e, poster_e, plot_es = match_sidecar_images(
            entry, sidecars, include_extrafanart=import_extrafanart
        )
        try:
            movie, _created = import_movie_from_nfo(
                parsed=parsed_nfo,
                library_id=library.id,
                lock_nfo_metadata=lock_nfo,
                read_bytes=lambda target, limit: _safe_read_sidecar(
                    storage, target, limit
                ),
                cover_entry=cover_e,
                poster_entry=poster_e,
                plot_entries=plot_es,
                actor_lookup=actor_lookup,
            )
            return movie, parsed_nfo.movie_number, nfo_fp, "", None
        except Exception as exc:
            logger.warning(
                "NFO movie import failed library_id={} path={} detail={}",
                library.id,
                entry.relative_path,
                exc,
            )
            if not fallback_online:
                return None, parsed_nfo.movie_number, nfo_fp, "nfo_parse_failed", str(exc)

    # 无有效 NFO：尝试已存在主库番号或在线元数据回退。
    candidate_number = fallback_number
    if not candidate_number:
        reason = "nfo_parse_failed" if nfo_entry is not None else "no_number"
        detail = (
            "NFO 解析失败且无法从文件名识别番号"
            if nfo_entry is not None
            else "无法从文件名或路径识别番号"
        )
        return None, None, nfo_fp, reason, detail

    existing = find_movie_by_number(candidate_number)
    if existing is not None:
        return existing, existing.movie_number, nfo_fp, "", None

    if not fallback_online:
        return (
            None,
            candidate_number,
            nfo_fp,
            "scrape_disabled",
            (
                "未找到有效 NFO 且已关闭无 NFO 在线回退刮削"
                if supports_sidecars
                else "已关闭在线刮削"
            ),
        )

    number_key = normalize_movie_number(candidate_number)
    if online_scrape_cache is not None and number_key in online_scrape_cache:
        movie, err_detail = online_scrape_cache[number_key]
        if movie is not None:
            return movie, movie.movie_number, nfo_fp, "", None
        return None, candidate_number, nfo_fp, "metadata_fetch_failed", err_detail

    try:
        movie, _created = MetadataSourceService.import_by_number(
            candidate_number, catalog_import
        )
        if online_scrape_cache is not None and number_key:
            online_scrape_cache[number_key] = (movie, None)
        return movie, movie.movie_number, nfo_fp, "", None
    except (MetadataSourceError, Exception) as exc:
        logger.warning(
            "External scan online scrape failed library_id={} number={} detail={}",
            library.id,
            candidate_number,
            exc,
        )
        if online_scrape_cache is not None and number_key:
            online_scrape_cache[number_key] = (None, str(exc))
        return None, candidate_number, nfo_fp, "metadata_fetch_failed", str(exc)


def _subscribe_scanned_movie(movie: Movie) -> None:
    """扫描入库的影片自动订阅，并解除黑名单；失败不影响扫描结果。"""
    if movie.is_subscribed and not movie.is_blacklisted:
        return
    try:
        from src.service.catalog import movie_subscription_service

        movie_subscription_service.set_subscription(movie.movie_number, True)
    except Exception as exc:
        logger.warning(
            "External scan subscription failed movie_number={} detail={}",
            movie.movie_number,
            exc,
        )


def _save_scan_summary(
    library: MediaLibrary, stats: dict[str, Any], *, update_scan_time: bool
) -> None:
    library.last_scan_summary = dict(stats)
    fields = [MediaLibrary.last_scan_summary, MediaLibrary.updated_at]
    if update_scan_time:
        library.last_scan_at = utc_now_for_db()
        fields.append(MediaLibrary.last_scan_at)
    library.save(only=fields)


def scan_library(
    library_id: int,
    *,
    reporter=None,
    allow_empty_root: bool = False,
) -> dict[str, Any]:
    """执行一次外部扫描库的 6 阶段增量双向对账。"""
    started_at = time.monotonic()
    library = require_scan_library(library_id)
    conn_lock = (
        media_operation_lock(STORAGE_CONNECTION_LOCK, library.connection_id)
        if library.provider_key in _CLOUD_PROVIDERS_NEED_CONN_LOCK
        else nullcontext()
    )

    with conn_lock, media_operation_lock(LIBRARY_LOCK, library.id):
        library = require_scan_library(library_id)
        scan_cfg = media_library_service.normalize_scan_settings(
            provider_key=library.provider_key,
            content_kind=library.content_kind or LIBRARY_CONTENT_KIND_VIDEO,
            submitted=None,
            previous=library.scan_settings,
        )
        scan_roots = media_library_service.parse_scan_roots(
            (library.library_config or {}).get("scan_roots")
        )
        try:
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
        except ProviderUnavailableError as exc:
            raise ApiError(
                503, "provider_not_installed", "媒体提供方未安装"
            ) from exc
        except ProviderOperationError as exc:
            raise provider_error(exc, operation="external_scan") from exc
        if not supports_external_scan_storage(storage):
            raise ApiError(
                422, "external_scan_unsupported", "该存储提供方未实现外部扫描原语"
            )

        stats: dict[str, Any] = {
            "library_id": library.id,
            "library_name": library.name,
            "status": "completed",
            "scanned_videos": 0,
            "added": 0,
            "relinked_by_id": 0,
            "relinked_by_hash": 0,
            "revived": 0,
            "invalidated": 0,
            "unmatched_added": 0,
            "rematched": 0,
            "deferred_writing": 0,
            "failed": 0,
            "warnings": [],
            "matched_media_added": 0,
            "elapsed_seconds": 0.0,
        }

        def emit(current: int, total: int, text: str) -> None:
            if reporter is not None:
                reporter.emit(
                    current=current,
                    total=total,
                    text=text,
                    summary_patch=stats,
                )

        # Phase 1: 离线保护前置探针
        emit(0, 0, "正在检测扫描目录连通性...")
        for root in scan_roots:
            try:
                storage.check_scan_root_available(root_ref=root.root_ref)
            except ProviderOperationError as exc:
                stats["status"] = (
                    "aborted_auth"
                    if exc.code == "authentication_failed"
                    else "aborted_offline"
                )
                stats["error_code"] = exc.code
                stats["error_message"] = exc.safe_message
                stats["elapsed_seconds"] = round(time.monotonic() - started_at, 2)
                _save_scan_summary(library, stats, update_scan_time=False)
                logger.warning(
                    "External scan aborted by offline guard library_id={} root={} code={} detail={}",
                    library.id,
                    root.display_path,
                    exc.code,
                    exc.safe_message,
                )
                raise provider_error(exc, operation="check_scan_root_available") from exc

        # Phase 2: 采集全部扫描根快照 + 过滤 + 写稳定期防抖
        emit(0, 0, "正在扫描外部目录树...")
        min_size = scan_cfg.get("min_video_size_bytes")
        if min_size is None:
            min_size = (
                settings.media.allowed_min_video_file_size
                if library.content_kind == LIBRARY_CONTENT_KIND_JAV
                else 0
            )
        exclude_patterns = tuple(scan_cfg.get("exclude_patterns") or ())
        settle_seconds = (
            int(scan_cfg.get("local_write_settle_seconds") or 0)
            if library.provider_key == "local"
            else 0
        )
        now_utc = utc_now_for_db()

        entries_by_root: dict[str, list[ExternalScanEntry]] = {}
        videos_by_key: dict[tuple[str, str], ExternalScanEntry] = {}
        deferred_keys: set[tuple[str, str]] = set()
        video_count_by_root: dict[str, int] = defaultdict(int)

        for root in scan_roots:
            normalized_entries: list[ExternalScanEntry] = []
            try:
                raw_iter = storage.scan_external_root(
                    root_ref=root.root_ref,
                    progress_callback=lambda p: emit(
                        int(p.get("current") or 0),
                        int(p.get("total") or 0),
                        str(p.get("text") or "正在扫描外部目录树..."),
                    ),
                )
                for raw_entry in raw_iter:
                    entry = _normalize_external_entry(
                        raw_entry, exclude_patterns=exclude_patterns
                    )
                    if entry is None:
                        continue
                    normalized_entries.append(entry)
                    if entry.kind == "video" and is_supported_video_file_name(entry.name):
                        if entry.size_bytes < min_size:
                            continue
                        video_count_by_root[root.root_key] += 1
                        if settle_seconds > 0 and entry.modified_at is not None:
                            age_seconds = (now_utc - entry.modified_at).total_seconds()
                            if 0 <= age_seconds < settle_seconds:
                                deferred_keys.add((root.root_key, entry.relative_path))
                                stats["deferred_writing"] += 1
                                continue
                        videos_by_key[(root.root_key, entry.relative_path)] = entry
            except ProviderOperationError as exc:
                # 扫描中途触发风控/断链，绝不进入 Phase 4 标失效！
                stats["status"] = "aborted_mid_scan"
                stats["error_code"] = exc.code
                stats["error_message"] = exc.safe_message
                stats["elapsed_seconds"] = round(time.monotonic() - started_at, 2)
                _save_scan_summary(library, stats, update_scan_time=False)
                raise provider_error(exc, operation="scan_external_root") from exc
            entries_by_root[root.root_key] = normalized_entries

        stats["scanned_videos"] = len(videos_by_key)
        supports_sidecars = media_library_service.supports_external_scan_sidecars(
            library.provider_key
        )
        is_local_storage = library.provider_key == "local"
        sidecars_by_dir = (
            _build_sidecar_index(entries_by_root, videos_by_key)
            if supports_sidecars
            else {}
        )
        check_nfo_fp = (
            supports_sidecars and library.content_kind == LIBRARY_CONTENT_KIND_JAV
        )

        # 加载存量 Media
        existing_medias = list(
            Media.select()
            .where(Media.library == library.id)
            .order_by(Media.id.asc())
        )

        # 空目录卸载保护：某扫描根原有 >= 20 条有效记录，本轮却 0 条视频。
        valid_by_root: dict[str, int] = defaultdict(int)
        for m in existing_medias:
            if m.valid and m.scan_root_key:
                valid_by_root[m.scan_root_key] += 1
        protected_empty_roots = {
            root.root_key
            for root in scan_roots
            if not allow_empty_root
            and valid_by_root.get(root.root_key, 0) >= EMPTY_ROOT_PROTECTION_THRESHOLD
            and video_count_by_root.get(root.root_key, 0) == 0
        }
        if protected_empty_roots:
            stats["warnings"].append("empty_root_protection_triggered")
            logger.warning(
                "External scan empty root guard triggered library_id={} roots={}",
                library.id,
                sorted(protected_empty_roots),
            )

        # Phase 3: 3 级双向对账与身份重链
        unmatched_snapshot_keys = set(videos_by_key.keys())
        unmatched_existing_by_id: dict[int, Media] = {m.id: m for m in existing_medias}
        rematch_queue: list[tuple[Media, str, ExternalScanEntry]] = []
        subtitle_sync_enabled = (
            supports_sidecars
            and library.content_kind == LIBRARY_CONTENT_KIND_JAV
            and bool(scan_cfg.get("import_sidecar_subtitles", True))
        )
        subtitle_candidates_by_movie: dict[
            str, dict[str, movie_subtitle_service.ExternalSubtitleCandidate]
        ] = {}
        skipped_subtitle_sync_movies: set[str] = set()

        def _collect_movie_subtitles(
            movie_number: str | None,
            root_key: str,
            video_entry: ExternalScanEntry,
            dir_sidecars: DirSidecarIndex,
        ) -> None:
            if not subtitle_sync_enabled or not movie_number:
                return
            bucket = subtitle_candidates_by_movie.setdefault(movie_number, {})
            for candidate in _build_external_subtitle_candidates(
                root_key=root_key,
                movie_number=movie_number,
                video_entry=video_entry,
                sidecars=dir_sidecars,
            ):
                bucket[candidate.source_key] = candidate

        # P1: 原位精确命中 (scan_root_key, relative_path)
        for media in existing_medias:
            if not media.scan_root_key or not media.relative_path:
                continue
            key = (media.scan_root_key, media.relative_path)
            if key in deferred_keys:
                unmatched_existing_by_id.pop(media.id, None)
                if media.movie_number:
                    skipped_subtitle_sync_movies.add(media.movie_number)
                continue
            entry = videos_by_key.get(key)
            if entry is None:
                continue
            unmatched_snapshot_keys.discard(key)
            unmatched_existing_by_id.pop(media.id, None)

            dir_sidecars = sidecars_by_dir.get(
                (media.scan_root_key, _folder_of(entry.relative_path)),
                DirSidecarIndex(),
            )
            nfo_fp = _sidecar_nfo_fingerprint(
                entry, dir_sidecars, enabled=check_nfo_fp
            )

            updates: dict[str, Any] = {}
            if not media.valid:
                updates["valid"] = True
                stats["revived"] += 1
            file_replaced = bool(
                (entry.external_file_id and media.external_file_id != entry.external_file_id)
                or (entry.size_bytes and media.file_size_bytes != entry.size_bytes)
            )
            reindexed_ok = not file_replaced
            if file_replaced:
                try:
                    reindexed = storage.index_external_media(
                        entry=entry, probe_metadata=True
                    )
                    updates["storage_ref"] = dict(reindexed.storage_ref)
                    if reindexed.size_bytes:
                        updates["file_size_bytes"] = reindexed.size_bytes
                    if reindexed.duration_seconds is not None:
                        updates["duration_seconds"] = reindexed.duration_seconds
                    if reindexed.video_info is not None:
                        updates["video_info"] = reindexed.video_info
                    if reindexed.resolution is not None:
                        updates["resolution"] = reindexed.resolution
                    if reindexed.external_file_id:
                        updates["external_file_id"] = reindexed.external_file_id
                    updates["file_hash"] = None
                    updates["thumbnail_generation_state"] = Media.THUMBNAIL_STATE_PENDING
                    reindexed_ok = True
                    # 清除旧缩略图行，确保缩略图流水线按最新文件重建。
                    old_thumb_image_ids = [
                        img_id
                        for (img_id,) in MediaThumbnail.select(MediaThumbnail.image_id)
                        .where(MediaThumbnail.media == media.id)
                        .tuples()
                    ]
                    if old_thumb_image_ids:
                        from src.service.catalog import image_cleanup_service

                        obsolete_thumb_paths: set[str] = set()
                        MediaThumbnail.delete().where(
                            MediaThumbnail.media == media.id
                        ).execute()
                        for img in Image.select().where(
                            Image.id.in_(old_thumb_image_ids)
                        ):
                            obsolete_thumb_paths |= (
                                image_cleanup_service.delete_image_record_if_unused(img)
                            )
                        image_cleanup_service.delete_obsolete_image_files(
                            obsolete_thumb_paths
                        )
                except Exception as exc:
                    logger.warning(
                        "External scan P1 re-index failed media_id={} path={} detail={}",
                        media.id,
                        entry.relative_path,
                        exc,
                    )
            if reindexed_ok:
                if entry.external_file_id and media.external_file_id != entry.external_file_id:
                    updates.setdefault("external_file_id", entry.external_file_id)
                if entry.size_bytes and media.file_size_bytes != entry.size_bytes:
                    updates.setdefault("file_size_bytes", entry.size_bytes)
            hashes = normalize_content_hashes(entry)
            for h_key, h_val in hashes.items():
                if getattr(media, h_key) != h_val:
                    updates[h_key] = h_val
            if updates:
                updates["updated_at"] = utc_now_for_db()
                Media.update(**updates).where(Media.id == media.id).execute()
                for k, v in updates.items():
                    setattr(media, k, v)

            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_MATCHED
                and media.movie_number
            ):
                _collect_movie_subtitles(
                    media.movie_number, media.scan_root_key, entry, dir_sidecars
                )

            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_UNMATCHED
                and (
                    media.file_name != entry.name
                    or (check_nfo_fp and nfo_fp != media.nfo_fingerprint)
                )
            ):
                rematch_queue.append((media, media.scan_root_key, entry))

        # P2: 稳定 external_file_id 重链（重命名 / 移动目录）
        snapshot_by_ext_id: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for key in unmatched_snapshot_keys:
            ext_id = videos_by_key[key].external_file_id
            if ext_id:
                snapshot_by_ext_id[ext_id].append(key)

        for media in list(unmatched_existing_by_id.values()):
            if media.scan_root_key in protected_empty_roots:
                continue
            if not media.external_file_id:
                continue
            candidates = snapshot_by_ext_id.get(media.external_file_id, ())
            if len(candidates) != 1:
                continue
            target_key = candidates[0]
            if target_key not in unmatched_snapshot_keys:
                continue
            target_root_key, target_rel = target_key
            entry = videos_by_key[target_key]
            try:
                reindexed = storage.index_external_media(
                    entry=entry, probe_metadata=False
                )
            except Exception as exc:
                logger.warning(
                    "External scan P2 relink failed media_id={} path={} detail={}",
                    media.id,
                    entry.relative_path,
                    exc,
                )
                continue
            unmatched_snapshot_keys.discard(target_key)
            unmatched_existing_by_id.pop(media.id, None)

            old_name = media.file_name
            folder = _folder_of(target_rel)
            dir_sidecars = sidecars_by_dir.get((target_root_key, folder)) or DirSidecarIndex()
            nfo_fp = _sidecar_nfo_fingerprint(
                entry, dir_sidecars, enabled=check_nfo_fp
            )
            updates = {
                "scan_root_key": target_root_key,
                "relative_path": target_rel,
                "folder_path": folder,
                "file_name": entry.name,
                "storage_ref": dict(reindexed.storage_ref),
                "valid": True,
                "updated_at": utc_now_for_db(),
            }
            Media.update(**updates).where(Media.id == media.id).execute()
            for k, v in updates.items():
                setattr(media, k, v)
            stats["relinked_by_id"] += 1
            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_MATCHED
                and media.movie_number
            ):
                _collect_movie_subtitles(
                    media.movie_number, target_root_key, entry, dir_sidecars
                )
            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_UNMATCHED
                and (
                    old_name != entry.name
                    or (check_nfo_fp and nfo_fp != media.nfo_fingerprint)
                )
            ):
                rematch_queue.append((media, target_root_key, entry))

        # P3: 原生内容 hash 唯一配对重链（跨盘拷贝 / inode 变化）
        existing_by_hash: dict[tuple[str, str, int], list[Media]] = defaultdict(list)
        for media in unmatched_existing_by_id.values():
            if media.scan_root_key in protected_empty_roots:
                continue
            h_key = _native_hash_key(media)
            if h_key is not None:
                existing_by_hash[h_key].append(media)
        snapshot_by_hash: dict[tuple[str, str, int], list[tuple[str, str]]] = defaultdict(
            list
        )
        for key in unmatched_snapshot_keys:
            h_key = _native_hash_key(videos_by_key[key])
            if h_key is not None:
                snapshot_by_hash[h_key].append(key)

        for h_key, media_list in existing_by_hash.items():
            snap_list = snapshot_by_hash.get(h_key, ())
            if len(media_list) != 1 or len(snap_list) != 1:
                continue
            media = media_list[0]
            target_key = snap_list[0]
            if (
                media.id not in unmatched_existing_by_id
                or target_key not in unmatched_snapshot_keys
            ):
                continue
            target_root_key, target_rel = target_key
            entry = videos_by_key[target_key]
            try:
                reindexed = storage.index_external_media(
                    entry=entry, probe_metadata=False
                )
            except Exception as exc:
                logger.warning(
                    "External scan P3 relink failed media_id={} path={} detail={}",
                    media.id,
                    entry.relative_path,
                    exc,
                )
                continue
            unmatched_snapshot_keys.discard(target_key)
            unmatched_existing_by_id.pop(media.id, None)

            old_name = media.file_name
            folder = _folder_of(target_rel)
            dir_sidecars = sidecars_by_dir.get((target_root_key, folder)) or DirSidecarIndex()
            nfo_fp = _sidecar_nfo_fingerprint(
                entry, dir_sidecars, enabled=check_nfo_fp
            )
            updates = {
                "scan_root_key": target_root_key,
                "relative_path": target_rel,
                "folder_path": folder,
                "file_name": entry.name,
                "external_file_id": entry.external_file_id,
                "storage_ref": dict(reindexed.storage_ref),
                "valid": True,
                "updated_at": utc_now_for_db(),
            }
            Media.update(**updates).where(Media.id == media.id).execute()
            for k, v in updates.items():
                setattr(media, k, v)
            stats["relinked_by_hash"] += 1
            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_MATCHED
                and media.movie_number
            ):
                _collect_movie_subtitles(
                    media.movie_number, target_root_key, entry, dir_sidecars
                )
            if (
                library.content_kind == LIBRARY_CONTENT_KIND_JAV
                and media.match_status == Media.MATCH_STATUS_UNMATCHED
                and (
                    old_name != entry.name
                    or (check_nfo_fp and nfo_fp != media.nfo_fingerprint)
                )
            ):
                rematch_queue.append((media, target_root_key, entry))

        # Phase 4: 缺失标记（只标 valid=False，绝不硬删）
        missing_medias = [
            m
            for m in unmatched_existing_by_id.values()
            if m.valid and m.scan_root_key not in protected_empty_roots
        ]
        missing_ids = [m.id for m in missing_medias]
        if missing_ids:
            Media.update(valid=False, updated_at=utc_now_for_db()).where(
                Media.id.in_(missing_ids)
            ).execute()
            stats["invalidated"] = len(missing_ids)
            if subtitle_sync_enabled:
                for m in missing_medias:
                    if m.match_status == Media.MATCH_STATUS_MATCHED and m.movie_number:
                        subtitle_candidates_by_movie.setdefault(m.movie_number, {})

        # Phase 5: 新增文件入库 + 待重匹配处理
        new_keys = sorted(unmatched_snapshot_keys)
        total_work = len(new_keys) + len(rematch_queue)
        completed_work = 0
        actor_lookup = ActorLookupIndex()
        tag_rules = (
            media_tag_service.load_active_rules()
            if library.content_kind == LIBRARY_CONTENT_KIND_JAV and total_work > 0
            else ()
        )

        with CatalogImportService() as catalog_import:
            # 单线程逐条处理时记录本轮已刮削番号，避免同一影片多段视频重复请求在线源。
            online_scrape_cache: dict[str, tuple[Movie | None, str | None]] = {}

            for root_key, rel_path in new_keys:
                completed_work += 1
                entry = videos_by_key[(root_key, rel_path)]
                folder = _folder_of(rel_path)
                dir_sidecars = sidecars_by_dir.get(
                    (root_key, folder), DirSidecarIndex()
                )
                try:
                    indexed: IndexedExternalMedia = storage.index_external_media(
                        entry=entry, probe_metadata=True
                    )
                    content_hashes = normalize_content_hashes(indexed) or normalize_content_hashes(entry)
                    resolution = normalize_media_resolution(indexed.resolution)
                    duration = max(0, int(indexed.duration_seconds or 0))

                    if library.content_kind == LIBRARY_CONTENT_KIND_VIDEO:
                        with get_database().atomic():
                            title = PurePosixPath(entry.name).stem or entry.name
                            video = VideoItem.create(title=title)
                            media = Media.create(
                                movie=None,
                                video_item=video,
                                library=library,
                                storage_ref=dict(indexed.storage_ref),
                                file_name=entry.name,
                                scan_root_key=root_key,
                                relative_path=rel_path,
                                folder_path=folder,
                                external_file_id=indexed.external_file_id or entry.external_file_id,
                                match_status=Media.MATCH_STATUS_MATCHED,
                                file_size_bytes=indexed.size_bytes,
                                duration_seconds=duration,
                                video_info=indexed.video_info,
                                resolution=resolution,
                                valid=True,
                                **content_hashes,
                            )
                        _compute_local_file_hash_if_fast(
                            library=library, storage=storage, media=media
                        )
                        if media.file_hash:
                            media_thumbnail_storage.adopt_for_media(media)
                        sidecar_cover_saved = (
                            _save_video_sidecar_cover(
                                video,
                                storage=storage,
                                video_entry=entry,
                                sidecars=dir_sidecars,
                            )
                            if supports_sidecars
                            else False
                        )
                        # 网盘扫描期不额外拉取 4 MiB Range 抽首帧，交由后续缩略图任务用本地首张缩略图补齐封面。
                        if not sidecar_cover_saved and is_local_storage:
                            _generate_video_cover_from_storage(
                                storage=storage, video=video, media=media
                            )
                        stats["added"] += 1
                        stats["matched_media_added"] += 1
                    else:
                        movie, parsed_num, nfo_fp, err_reason, err_detail = (
                            _resolve_jav_movie_for_entry(
                                library=library,
                                storage=storage,
                                entry=entry,
                                sidecars=dir_sidecars,
                                scan_cfg=scan_cfg,
                                actor_lookup=actor_lookup,
                                catalog_import=catalog_import,
                                supports_sidecars=supports_sidecars,
                                online_scrape_cache=online_scrape_cache,
                            )
                        )
                        if movie is not None:
                            with get_database().atomic():
                                media = Media.create(
                                    movie=movie,
                                    video_item=None,
                                    library=library,
                                    storage_ref=dict(indexed.storage_ref),
                                    file_name=entry.name,
                                    scan_root_key=root_key,
                                    relative_path=rel_path,
                                    folder_path=folder,
                                    external_file_id=indexed.external_file_id or entry.external_file_id,
                                    match_status=Media.MATCH_STATUS_MATCHED,
                                    parsed_movie_number=parsed_num,
                                    nfo_fingerprint=nfo_fp,
                                    file_size_bytes=indexed.size_bytes,
                                    duration_seconds=duration,
                                    video_info=indexed.video_info,
                                    resolution=resolution,
                                    valid=True,
                                    **content_hashes,
                                )
                                media_tag_service.attach_matching_tags(
                                    media, tag_rules
                                )
                            _subscribe_scanned_movie(movie)
                            _compute_local_file_hash_if_fast(
                                library=library, storage=storage, media=media
                            )
                            if media.file_hash:
                                media_thumbnail_storage.adopt_for_media(media)
                            _collect_movie_subtitles(
                                movie.movie_number, root_key, entry, dir_sidecars
                            )
                            stats["added"] += 1
                            stats["matched_media_added"] += 1
                        else:
                            # 刮削失败 / 无番号 → 落入 unmatched 态，不写脏 Movie，跳过全量缩略图队列。
                            with get_database().atomic():
                                media = Media.create(
                                    movie=None,
                                    video_item=None,
                                    library=library,
                                    storage_ref=dict(indexed.storage_ref),
                                    file_name=entry.name,
                                    scan_root_key=root_key,
                                    relative_path=rel_path,
                                    folder_path=folder,
                                    external_file_id=indexed.external_file_id or entry.external_file_id,
                                    match_status=Media.MATCH_STATUS_UNMATCHED,
                                    match_error_reason=err_reason or "metadata_fetch_failed",
                                    match_error_detail=err_detail,
                                    parsed_movie_number=parsed_num,
                                    nfo_fingerprint=nfo_fp,
                                    file_size_bytes=indexed.size_bytes,
                                    duration_seconds=duration,
                                    video_info=indexed.video_info,
                                    resolution=resolution,
                                    valid=True,
                                    thumbnail_generation_state=Media.THUMBNAIL_STATE_SUCCEEDED,
                                    **content_hashes,
                                )
                            _compute_local_file_hash_if_fast(
                                library=library, storage=storage, media=media
                            )
                            if is_local_storage:
                                generate_unmatched_preview_image(
                                    storage=storage, media=media
                                )
                            stats["unmatched_added"] += 1
                except Exception as exc:
                    stats["failed"] += 1
                    logger.warning(
                        "External scan item failed library_id={} path={} detail={}",
                        library.id,
                        rel_path,
                        exc,
                    )
                emit(
                    completed_work,
                    total_work,
                    f"已处理 {completed_work}/{total_work}（新增 {stats['added']} · 未匹配 {stats['unmatched_added']}）",
                )

            # 对文件名/NFO 发生变化的存量 unmatched 项自动重匹配
            for media, root_key, entry in rematch_queue:
                completed_work += 1
                folder = _folder_of(entry.relative_path)
                dir_sidecars = sidecars_by_dir.get(
                    (root_key, folder), DirSidecarIndex()
                )
                try:
                    movie, parsed_num, nfo_fp, err_reason, err_detail = (
                        _resolve_jav_movie_for_entry(
                            library=library,
                            storage=storage,
                            entry=entry,
                            sidecars=dir_sidecars,
                            scan_cfg=scan_cfg,
                            actor_lookup=actor_lookup,
                            catalog_import=catalog_import,
                            supports_sidecars=supports_sidecars,
                            online_scrape_cache=online_scrape_cache,
                        )
                    )
                    if movie is not None:
                        with get_database().atomic():
                            media.movie = movie
                            media.match_status = Media.MATCH_STATUS_MATCHED
                            media.match_error_reason = None
                            media.match_error_detail = None
                            media.parsed_movie_number = parsed_num
                            media.nfo_fingerprint = nfo_fp
                            media.thumbnail_generation_state = (
                                Media.THUMBNAIL_STATE_PENDING
                            )
                            media.save()
                            media_tag_service.attach_matching_tags(media, tag_rules)
                        _subscribe_scanned_movie(movie)
                        _collect_movie_subtitles(
                            movie.movie_number, root_key, entry, dir_sidecars
                        )
                        stats["rematched"] += 1
                        stats["matched_media_added"] += 1
                    else:
                        Media.update(
                            match_error_reason=err_reason or "metadata_fetch_failed",
                            match_error_detail=err_detail,
                            parsed_movie_number=parsed_num,
                            nfo_fingerprint=nfo_fp,
                            updated_at=utc_now_for_db(),
                        ).where(Media.id == media.id).execute()
                except Exception as exc:
                    stats["failed"] += 1
                    logger.warning(
                        "External scan rematch failed media_id={} detail={}",
                        media.id,
                        exc,
                    )
                emit(
                    completed_work,
                    total_work,
                    f"已处理 {completed_work}/{total_work}（新增 {stats['added']} · 重匹配 {stats['rematched']}）",
                )

        if subtitle_sync_enabled and subtitle_candidates_by_movie:
            _sync_external_subtitle_buckets(
                storage=storage,
                library_id=library.id,
                candidates_by_movie=subtitle_candidates_by_movie,
                skipped_movies=skipped_subtitle_sync_movies,
                protected_root_keys=protected_empty_roots,
            )

        # Phase 6: 写入扫描摘要
        stats["elapsed_seconds"] = round(time.monotonic() - started_at, 2)
        _save_scan_summary(library, stats, update_scan_time=True)
        emit(
            total_work,
            total_work,
            f"扫描完成：新增 {stats['added']}，重链 {stats['relinked_by_id'] + stats['relinked_by_hash']}，失效 {stats['invalidated']}，未匹配 {stats['unmatched_added']}",
        )
        return stats


@dataclass(frozen=True)
class _ExternalNfoRefreshPayload:
    """单影片局部刷新时从外部扫描目录读取的 NFO 与本地图片快照。"""

    library_id: int
    parsed: ParsedMovieNfo
    lock_nfo_metadata: bool
    cover_bytes: tuple[bytes, str] | None
    poster_bytes: tuple[bytes, str] | None
    poster_matches_cover: bool
    plot_bytes_list: tuple[tuple[bytes, str], ...]
    media_nfo_fingerprints: tuple[tuple[int, str | None], ...]


@dataclass(frozen=True)
class ExternalMovieSidecarSyncResult:
    """单影片局部目录同步结果。"""

    directory_scanned: bool = False
    subtitles_synced: bool = False
    nfo_payload: _ExternalNfoRefreshPayload | None = None


def _normalize_external_entry(
    raw_entry: ExternalScanEntry,
    *,
    exclude_patterns: Sequence[str],
) -> ExternalScanEntry | None:
    rel = _normalize_relative_path(raw_entry.relative_path)
    if rel is None or _matches_exclude(rel, raw_entry.name, exclude_patterns):
        return None
    return ExternalScanEntry(
        source_ref=dict(raw_entry.source_ref),
        relative_path=rel,
        name=raw_entry.name,
        kind=raw_entry.kind,
        size_bytes=max(0, int(raw_entry.size_bytes or 0)),
        modified_at=_utc_naive(raw_entry.modified_at),
        external_file_id=raw_entry.external_file_id,
        content_md5=raw_entry.content_md5,
        content_sha1=raw_entry.content_sha1,
        content_gcid=raw_entry.content_gcid,
    )


def _normalize_external_entries(
    raw_entries: Sequence[ExternalScanEntry],
    *,
    exclude_patterns: Sequence[str],
    min_video_size: int,
) -> tuple[list[ExternalScanEntry], dict[tuple[str, str], ExternalScanEntry]]:
    normalized: list[ExternalScanEntry] = []
    videos_by_rel: dict[tuple[str, str], ExternalScanEntry] = {}
    for raw_entry in raw_entries:
        entry = _normalize_external_entry(raw_entry, exclude_patterns=exclude_patterns)
        if entry is None:
            continue
        normalized.append(entry)
        if (
            entry.kind == "video"
            and is_supported_video_file_name(entry.name)
            and entry.size_bytes >= min_video_size
        ):
            videos_by_rel[("", entry.relative_path)] = entry
    return normalized, videos_by_rel


def _load_nfo_refresh_payload(
    *,
    library: MediaLibrary,
    storage: Any,
    movie: Movie,
    media_entries: Sequence[tuple[Media, ExternalScanEntry, DirSidecarIndex]],
    scan_cfg: dict[str, Any],
) -> _ExternalNfoRefreshPayload | None:
    lock_nfo = bool(scan_cfg.get("lock_nfo_metadata", True))
    import_extrafanart = bool(scan_cfg.get("import_sidecar_extrafanart", False))

    picked_parsed: ParsedMovieNfo | None = None
    picked_video: ExternalScanEntry | None = None
    picked_sidecars: DirSidecarIndex | None = None
    fingerprints: list[tuple[int, str | None]] = []

    for media, video_entry, dir_sidecars in media_entries:
        nfo_entry, parsed = load_nfo_for_entry(
            video_entry=video_entry,
            sidecars=dir_sidecars,
            read_bytes=lambda target, limit: _safe_read_sidecar(storage, target, limit),
            fallback_number=movie.movie_number,
        )
        fingerprints.append((media.id, compute_nfo_fingerprint(nfo_entry)))
        if picked_parsed is None and parsed is not None:
            picked_parsed = parsed
            picked_video = video_entry
            picked_sidecars = dir_sidecars

    if picked_parsed is None or picked_video is None or picked_sidecars is None:
        return None

    cover_entry, poster_entry, plot_entries = match_sidecar_images(
        picked_video,
        picked_sidecars,
        include_extrafanart=import_extrafanart,
    )
    cover_bytes: tuple[bytes, str] | None = None
    poster_bytes: tuple[bytes, str] | None = None
    poster_matches_cover = False
    plot_bytes_list: list[tuple[bytes, str]] = []

    if cover_entry is not None:
        raw = _safe_read_sidecar(storage, cover_entry, MAX_SIDECAR_IMAGE_BYTES)
        if raw is not None:
            cover_bytes = validate_sidecar_image_bytes(raw, cover_entry.name)
    if poster_entry is not None:
        if (
            cover_entry is not None
            and poster_entry.relative_path == cover_entry.relative_path
        ):
            poster_bytes = cover_bytes
            poster_matches_cover = cover_bytes is not None
        else:
            raw = _safe_read_sidecar(storage, poster_entry, MAX_SIDECAR_IMAGE_BYTES)
            if raw is not None:
                poster_bytes = validate_sidecar_image_bytes(raw, poster_entry.name)
    for plot_entry in plot_entries:
        raw = _safe_read_sidecar(storage, plot_entry, MAX_SIDECAR_IMAGE_BYTES)
        if raw is None:
            continue
        validated = validate_sidecar_image_bytes(raw, plot_entry.name)
        if validated is not None:
            plot_bytes_list.append(validated)

    return _ExternalNfoRefreshPayload(
        library_id=library.id,
        parsed=picked_parsed,
        lock_nfo_metadata=lock_nfo,
        cover_bytes=cover_bytes,
        poster_bytes=poster_bytes,
        poster_matches_cover=poster_matches_cover,
        plot_bytes_list=tuple(plot_bytes_list),
        media_nfo_fingerprints=tuple(fingerprints),
    )


def sync_movie_external_sidecars(movie: Movie) -> ExternalMovieSidecarSyncResult:
    """对单部影片在外部扫描库中的同级目录做局部同步（字幕对账 + 读取 NFO/本地图片）。"""
    medias = list(
        Media.select(Media, MediaLibrary, StorageConnection)
        .join(MediaLibrary)
        .join(StorageConnection)
        .where(
            Media.movie == movie.movie_number,
            Media.valid == True,
            Media.match_status == Media.MATCH_STATUS_MATCHED,
            MediaLibrary.library_mode == LIBRARY_MODE_EXTERNAL_SCAN,
            MediaLibrary.content_kind == LIBRARY_CONTENT_KIND_JAV,
        )
        .order_by(MediaLibrary.id.asc(), Media.id.asc())
    )
    if not medias:
        return ExternalMovieSidecarSyncResult()

    medias_by_library: dict[int, tuple[MediaLibrary, list[Media]]] = {}
    for media in medias:
        library = media.library
        if not media_library_service.supports_external_scan_sidecars(library.provider_key):
            continue
        entry = medias_by_library.get(library.id)
        if entry is None:
            medias_by_library[library.id] = (library, [media])
        else:
            entry[1].append(media)

    if not medias_by_library:
        return ExternalMovieSidecarSyncResult()

    directory_scanned = False
    subtitles_synced = False
    nfo_payload: _ExternalNfoRefreshPayload | None = None

    for library, library_medias in medias_by_library.values():
        scan_cfg = media_library_service.normalize_scan_settings(
            provider_key=library.provider_key,
            content_kind=library.content_kind or LIBRARY_CONTENT_KIND_JAV,
            submitted=None,
            previous=library.scan_settings,
        )
        try:
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle_for(library))
        except (ProviderUnavailableError, ProviderOperationError) as exc:
            logger.warning(
                "Single-movie external sidecar sync skipped library_id={} movie={} detail={}",
                library.id,
                movie.movie_number,
                exc,
            )
            continue

        scan_dir = getattr(storage, "scan_external_media_directory", None)
        if not callable(scan_dir):
            logger.debug(
                "External provider lacks single-directory scan library_id={} provider={}",
                library.id,
                library.provider_key,
            )
            continue

        exclude_patterns = tuple(scan_cfg.get("exclude_patterns") or ())
        min_size = scan_cfg.get("min_video_size_bytes")
        if min_size is None:
            min_size = settings.media.allowed_min_video_file_size

        dir_cache: dict[
            tuple[str, str],
            tuple[dict[str, ExternalScanEntry], DirSidecarIndex],
        ] = {}
        library_scan_failed = False
        matched_media_entries: list[tuple[Media, ExternalScanEntry, DirSidecarIndex]] = []
        subtitle_bucket: dict[str, movie_subtitle_service.ExternalSubtitleCandidate] = {}

        for media in library_medias:
            root_key = media.scan_root_key or ""
            rel_path = _normalize_relative_path(media.relative_path or "") or media.file_name
            folder = _folder_of(rel_path)
            dir_key = (root_key, folder)
            if dir_key not in dir_cache:
                try:
                    raw_entries = tuple(scan_dir(media=media_handle_for(media)))
                except Exception as exc:
                    library_scan_failed = True
                    logger.warning(
                        "Single-movie directory scan failed library_id={} media_id={} movie={} detail={}",
                        library.id,
                        media.id,
                        movie.movie_number,
                        exc,
                    )
                    continue
                normalized_entries, videos_by_rel = _normalize_external_entries(
                    raw_entries,
                    exclude_patterns=exclude_patterns,
                    min_video_size=min_size,
                )
                sidecars_map = _build_sidecar_index({"": normalized_entries}, videos_by_rel)
                dir_sidecars = sidecars_map.get(("", folder), DirSidecarIndex())
                entries_by_rel = {item.relative_path: item for item in normalized_entries}
                dir_cache[dir_key] = (entries_by_rel, dir_sidecars)

            entries_by_rel, dir_sidecars = dir_cache[dir_key]
            video_entry = entries_by_rel.get(rel_path) or ExternalScanEntry(
                source_ref=dict(media.storage_ref or {}),
                relative_path=rel_path,
                name=media.file_name,
                kind="video",
                size_bytes=media.file_size_bytes or 0,
                modified_at=None,
                external_file_id=media.external_file_id,
            )
            matched_media_entries.append((media, video_entry, dir_sidecars))
            for candidate in _build_external_subtitle_candidates(
                root_key=root_key,
                movie_number=movie.movie_number,
                video_entry=video_entry,
                sidecars=dir_sidecars,
            ):
                subtitle_bucket[candidate.source_key] = candidate

        if not library_scan_failed and matched_media_entries:
            directory_scanned = True
            if bool(scan_cfg.get("import_sidecar_subtitles", True)):
                _sync_external_subtitle_buckets(
                    storage=storage,
                    library_id=library.id,
                    candidates_by_movie={movie.movie_number: subtitle_bucket},
                    skipped_movies=set(),
                    protected_root_keys=set(),
                )
                subtitles_synced = True

        if (
            nfo_payload is None
            and matched_media_entries
            and bool(scan_cfg.get("prefer_local_nfo", True))
        ):
            nfo_payload = _load_nfo_refresh_payload(
                library=library,
                storage=storage,
                movie=movie,
                media_entries=matched_media_entries,
                scan_cfg=scan_cfg,
            )

    return ExternalMovieSidecarSyncResult(
        directory_scanned=directory_scanned,
        subtitles_synced=subtitles_synced,
        nfo_payload=nfo_payload,
    )


def execute_scan_task(reporter, params: dict[str, Any]) -> dict[str, Any]:
    library_id = int(params["library_id"])
    allow_empty_root = bool(params.get("allow_empty_root", False))
    return scan_library(
        library_id,
        reporter=reporter,
        allow_empty_root=allow_empty_root,
    )


__all__ = [
    "EMPTY_ROOT_PROTECTION_THRESHOLD",
    "EXTERNAL_LIBRARY_AUTO_SCAN_TICK_TASK_KEY",
    "EXTERNAL_LIBRARY_SCAN_TASK_KEY",
    "ExternalMovieSidecarSyncResult",
    "enqueue_due_auto_scans",
    "enqueue_scan",
    "execute_scan_task",
    "generate_unmatched_preview_image",
    "has_due_auto_scan_libraries",
    "scan_library",
    "sync_movie_external_sidecars",
]
