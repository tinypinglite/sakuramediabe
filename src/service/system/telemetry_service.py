"""匿名遥测心跳采集、客户端平台/版本观测与上报服务。"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import psutil
from loguru import logger
from peewee import fn

from src.common.runtime_time import utc_now_for_db
from src.config import optional_services
from src.config.config import Settings, settings
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_CONTENT_KIND_VIDEO,
    LIBRARY_MODE_EXTERNAL_SCAN,
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_SMART,
    Actor,
    ApiKey,
    ClipCollection,
    DownloadClient,
    DownloadSelectionPolicy,
    ImageSearchIndexState,
    Indexer,
    Media,
    MediaClip,
    MediaLibrary,
    MediaPoint,
    MediaProgress,
    MediaTag,
    MomentCollection,
    Movie,
    MovieRating,
    Playlist,
    PlaylistMovie,
    RatingDimension,
    StrmExportSettings,
    Subtitle,
    User,
    VideoCollection,
    VideoItem,
    ViewHistory,
)
from src.plugins.manager import PluginManager
from src.service.system.status_service import (
    count_download_task_buckets,
    resolve_backend_version,
)

SCHEMA_VERSION = 4
CPU_MODEL_MAX_LENGTH = 128
CPUINFO_PATH = Path("/proc/cpuinfo")
DEVICE_TREE_MODEL_PATH = Path("/proc/device-tree/model")
DOCKERENV_PATH = Path("/.dockerenv")
CGROUP_PATH = Path("/proc/1/cgroup")
_GENERIC_CPU_ARCHITECTURES = frozenset(
    {"i386", "i686", "x86_64", "amd64", "arm", "arm64", "aarch64"}
)
TELEMETRY_ENDPOINT = (
    "https://pswhnebzlzdcdljzvrqa.supabase.co/functions/v1/telemetry/v1/heartbeats"
)
TELEMETRY_ENABLED_ENV_KEY = "SAKURAMEDIA_TELEMETRY_ENABLED"

CLIENT_PLATFORM_HEADER = "x-sakura-client-platform"
CLIENT_VERSION_HEADER = "x-sakura-client-version"
VALID_CLIENT_PLATFORMS = frozenset(
    {"macos", "windows", "linux", "ios", "android", "web"}
)
_CLIENT_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_PROVIDER_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$", re.IGNORECASE)
_KNOWN_CLIENT_RETENTION_SECONDS = 30 * 24 * 3600
_LEGACY_CLIENT_RETENTION_SECONDS = 7 * 24 * 3600
_CLIENT_PERSIST_INTERVAL_SECONDS = 3600
_SUPPORTED_LANGUAGES = frozenset({"zh-CN", "en"})
_UNMATCHED_REASON_KEYS = (
    "no_number",
    "nfo_parse_failed",
    "metadata_fetch_failed",
    "scrape_disabled",
)

_STATE_LOCK = threading.Lock()
# 按 state 文件路径缓存最近观测到的客户端，避免高频请求写盘，同时隔离不同配置路径。
_CLIENT_CACHE_PATH: Path | None = None
_CLIENT_CACHE: dict[str, dict[str, Any]] = {}
_CLIENT_LAST_FLUSHED_AT: dict[str, int] = {}


def is_enabled() -> bool:
    return os.getenv(TELEMETRY_ENABLED_ENV_KEY, "").strip().lower() != "false"


def _telemetry_state_path() -> Path:
    return Path(Settings.model_config["toml_file"]).with_name("telemetry.json")


def _read_state_file(state_path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            file.write(json.dumps(payload, ensure_ascii=False) + "\n")
            file.flush()
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _retention_seconds_for_platform(client_platform: str) -> int:
    if client_platform == "unknown":
        return _LEGACY_CLIENT_RETENTION_SECONDS
    return _KNOWN_CLIENT_RETENTION_SECONDS


def _sanitize_stored_clients(
    raw_clients: Any,
    *,
    now_ts: int,
) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_clients, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    allowed_platforms = VALID_CLIENT_PLATFORMS | {"unknown"}
    for client_platform, entry in raw_clients.items():
        if client_platform not in allowed_platforms or not isinstance(entry, dict):
            continue
        version = entry.get("version")
        last_seen_at = entry.get("last_seen_at")
        if (
            not isinstance(version, str)
            or not _CLIENT_VERSION_PATTERN.fullmatch(version)
            or not isinstance(last_seen_at, int)
            or isinstance(last_seen_at, bool)
        ):
            continue
        if now_ts - last_seen_at > _retention_seconds_for_platform(client_platform):
            continue
        cleaned[client_platform] = {
            "version": version,
            "last_seen_at": last_seen_at,
        }
    return cleaned


def _ensure_client_cache_loaded_locked(
    state_path: Path,
    *,
    now_ts: int,
) -> None:
    global _CLIENT_CACHE_PATH, _CLIENT_CACHE, _CLIENT_LAST_FLUSHED_AT
    resolved = state_path.resolve()
    if _CLIENT_CACHE_PATH == resolved:
        return
    state = _read_state_file(state_path)
    _CLIENT_CACHE = _sanitize_stored_clients(state.get("clients"), now_ts=now_ts)
    _CLIENT_LAST_FLUSHED_AT = {
        key: int(entry["last_seen_at"]) for key, entry in _CLIENT_CACHE.items()
    }
    _CLIENT_CACHE_PATH = resolved


def _resolve_header(headers: Mapping[str, str], target_name: str) -> str | None:
    # Starlette Headers 原生大小写不敏感；普通 dict 在测试中可能混合大小写。
    direct = headers.get(target_name)
    if direct is not None:
        return direct
    lower_target = target_name.lower()
    for key, value in headers.items():
        if key.lower() == lower_target:
            return value
    return None


def _parse_client_observation(headers: Mapping[str, str]) -> tuple[str, str] | None:
    raw_platform = (_resolve_header(headers, CLIENT_PLATFORM_HEADER) or "").strip()
    raw_version = (_resolve_header(headers, CLIENT_VERSION_HEADER) or "").strip()
    if not raw_platform and not raw_version:
        # 兼容老前端：未带自定义客户端头时，仅对 Flutter Dio 默认 Dart UA 归入 legacy，
        # 避免把 curl、浏览器或第三方脚本误计为前端客户端。
        user_agent = (_resolve_header(headers, "user-agent") or "").strip().lower()
        if user_agent.startswith("dart/"):
            return ("unknown", "legacy")
        return None
    normalized_platform = raw_platform.lower()
    client_platform = (
        normalized_platform
        if normalized_platform in VALID_CLIENT_PLATFORMS
        else "unknown"
    )
    client_version = (
        raw_version
        if _CLIENT_VERSION_PATTERN.fullmatch(raw_version)
        else "unknown"
    )
    return (client_platform, client_version)


def _merge_client_maps(
    disk_clients: dict[str, dict[str, Any]],
    memory_clients: dict[str, dict[str, Any]],
    *,
    now_ts: int,
) -> dict[str, dict[str, Any]]:
    merged = dict(disk_clients)
    for client_platform, entry in _sanitize_stored_clients(
        memory_clients, now_ts=now_ts
    ).items():
        existing = merged.get(client_platform)
        if existing is None or int(entry["last_seen_at"]) >= int(
            existing["last_seen_at"]
        ):
            merged[client_platform] = entry
    return merged


def observe_client_headers(
    headers: Mapping[str, str],
    *,
    now_ts: int | None = None,
) -> None:
    """从已认证的前端会话请求头记录客户端平台与版本，按需节流落盘。"""
    if not is_enabled():
        return
    observed = _parse_client_observation(headers)
    if observed is None:
        return
    client_platform, client_version = observed
    timestamp = int(time.time()) if now_ts is None else int(now_ts)
    state_path = _telemetry_state_path()

    with _STATE_LOCK:
        _ensure_client_cache_loaded_locked(state_path, now_ts=timestamp)
        previous = _CLIENT_CACHE.get(client_platform)
        version_changed = previous is None or previous["version"] != client_version
        _CLIENT_CACHE[client_platform] = {
            "version": client_version,
            "last_seen_at": timestamp,
        }
        last_flushed = _CLIENT_LAST_FLUSHED_AT.get(client_platform, 0)
        should_flush = version_changed or (
            timestamp - last_flushed >= _CLIENT_PERSIST_INTERVAL_SECONDS
        )
        if not should_flush:
            return
        try:
            state = _read_state_file(state_path)
            instance_id = _extract_valid_instance_id(state) or str(uuid.uuid4())
            # 落盘前先合并磁盘中其他进程可能写入的新平台记录，避免多 worker 互相覆盖。
            disk_clients = _sanitize_stored_clients(
                state.get("clients"), now_ts=timestamp
            )
            pruned = _merge_client_maps(
                disk_clients, _CLIENT_CACHE, now_ts=timestamp
            )
            _CLIENT_CACHE.clear()
            _CLIENT_CACHE.update(pruned)
            payload: dict[str, Any] = {"instance_id": instance_id}
            if pruned:
                payload["clients"] = pruned
            _atomic_write_json(state_path, payload)
            _CLIENT_LAST_FLUSHED_AT[client_platform] = timestamp
        except OSError as exc:
            logger.debug("Telemetry client state persist skipped detail={}", exc)


def _extract_valid_instance_id(state: dict[str, Any]) -> str | None:
    raw_id = state.get("instance_id")
    if not isinstance(raw_id, str):
        return None
    try:
        return str(uuid.UUID(raw_id))
    except ValueError:
        return None


def _load_or_create_instance_id() -> str:
    state_path = _telemetry_state_path()
    with _STATE_LOCK:
        state = _read_state_file(state_path)
        existing = _extract_valid_instance_id(state)
        if existing is not None:
            return existing
        instance_id = str(uuid.uuid4())
        payload: dict[str, Any] = {"instance_id": instance_id}
        now_ts = int(time.time())
        clients = _sanitize_stored_clients(state.get("clients"), now_ts=now_ts)
        if clients:
            payload["clients"] = clients
        _atomic_write_json(state_path, payload)
        return instance_id


def _recent_clients(*, now_ts: int | None = None) -> list[dict[str, str]]:
    timestamp = int(time.time()) if now_ts is None else int(now_ts)
    state_path = _telemetry_state_path()
    with _STATE_LOCK:
        _ensure_client_cache_loaded_locked(state_path, now_ts=timestamp)
        # 合并磁盘中可能由独立进程写入的新记录，再按各自保留窗口剪枝。
        disk_clients = _sanitize_stored_clients(
            _read_state_file(state_path).get("clients"),
            now_ts=timestamp,
        )
        merged = _merge_client_maps(
            disk_clients, _CLIENT_CACHE, now_ts=timestamp
        )
        _CLIENT_CACHE.clear()
        _CLIENT_CACHE.update(merged)
        return [
            {"platform": client_platform, "version": str(merged[client_platform]["version"])}
            for client_platform in sorted(merged)
        ]


def _linux_cpu_model() -> str | None:
    try:
        cpuinfo = CPUINFO_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        cpuinfo = ""
    for line in cpuinfo.splitlines():
        key, separator, value = line.partition(":")
        if separator and key.strip().lower() == "model name" and (stripped := value.strip()):
            return stripped
    # ARM64 Linux 的 /proc/cpuinfo 通常不含 model name，回退读设备树型号。
    try:
        model = DEVICE_TREE_MODEL_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return model.replace("\x00", "").strip() or None


def _darwin_cpu_model() -> str | None:
    for key in ("machdep.cpu.brand_string", "hw.model"):
        try:
            result = subprocess.run(
                ["sysctl", "-n", key],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except OSError:
            return None
        if result.returncode == 0 and (value := result.stdout.strip()):
            return value
    return None


def _cpu_model() -> str | None:
    system_name = platform.system()
    candidates: tuple[str | None, ...]
    if system_name == "Linux":
        candidates = (_linux_cpu_model(), platform.processor())
    elif system_name == "Darwin":
        candidates = (_darwin_cpu_model(),)
    else:
        candidates = (platform.processor(),)
    machine = platform.machine().strip().lower()
    for candidate in candidates:
        if not candidate:
            continue
        model = " ".join(candidate.split())[:CPU_MODEL_MAX_LENGTH]
        if not model:
            continue
        # 过滤仅返回架构名的退化值（如 macOS 的 i386/arm 或 ARM64 Linux 的 aarch64），避免污染聚合统计。
        if model.lower() in _GENERIC_CPU_ARCHITECTURES or model.lower() == machine:
            continue
        return model
    return None


def _cpu_cores() -> int | None:
    cores = os.cpu_count()
    if isinstance(cores, int) and cores > 0:
        return cores
    return None


def _memory_total_bytes() -> int | None:
    try:
        return psutil.virtual_memory().total or None
    except (psutil.Error, OSError):
        return None


def _in_docker() -> bool:
    if DOCKERENV_PATH.exists():
        return True
    try:
        cgroup = CGROUP_PATH.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False
    return any(marker in cgroup for marker in ("docker", "containerd", "kubepods"))


def _deployment_metrics() -> dict[str, bool]:
    has_proxy = any(
        bool(os.getenv(env_key, "").strip())
        for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
    )
    return {
        "in_docker": _in_docker(),
        "has_proxy": has_proxy,
        "has_custom_temp_dir": bool((settings.media.temp_dir or "").strip()),
    }


def _managed_media_metrics() -> tuple[int, int]:
    media_file_count, media_total_bytes = (
        Media.select(
            fn.COUNT(Media.id),
            fn.COALESCE(fn.SUM(Media.file_size_bytes), 0),
        )
        .where(Media.valid == True)
        .tuples()
        .get()
    )
    return int(media_file_count), int(media_total_bytes)


def _media_library_metrics() -> list[dict[str, object]]:
    by_provider: dict[str, dict[str, int]] = {}
    library_rows = (
        MediaLibrary.select(MediaLibrary.provider_key, fn.COUNT(MediaLibrary.id))
        .group_by(MediaLibrary.provider_key)
        .tuples()
    )
    for raw_key, lib_count in library_rows:
        provider_key = str(raw_key or "").strip()
        if not provider_key or not _PROVIDER_KEY_PATTERN.fullmatch(provider_key):
            continue
        by_provider[provider_key] = {
            "library_count": int(lib_count or 0),
            "valid_media_count": 0,
            "invalid_media_count": 0,
            "total_bytes": 0,
        }

    media_rows = (
        Media.select(
            MediaLibrary.provider_key,
            Media.valid,
            fn.COUNT(Media.id),
            fn.COALESCE(fn.SUM(Media.file_size_bytes), 0),
        )
        .join(MediaLibrary)
        .group_by(MediaLibrary.provider_key, Media.valid)
        .tuples()
    )
    for raw_key, is_valid, media_count, total_bytes in media_rows:
        provider_key = str(raw_key or "").strip()
        if provider_key not in by_provider:
            continue
        bucket = by_provider[provider_key]
        if is_valid:
            bucket["valid_media_count"] += int(media_count or 0)
            bucket["total_bytes"] += int(total_bytes or 0)
        else:
            bucket["invalid_media_count"] += int(media_count or 0)

    return [
        {"provider_key": provider_key, **by_provider[provider_key]}
        for provider_key in sorted(by_provider)
    ]


def _content_metrics() -> dict[str, int]:
    jav_media_count = (
        Media.select()
        .where((Media.valid == True) & Media.movie.is_null(False))
        .count()
    )
    video_media_count = (
        Media.select()
        .where((Media.valid == True) & Media.video_item.is_null(False))
        .count()
    )
    playable_movie_count = (
        Media.select(fn.COUNT(fn.DISTINCT(Media.movie)))
        .where((Media.valid == True) & Media.movie.is_null(False))
        .scalar()
        or 0
    )
    movie_total_count = Movie.select().count()
    movie_subscribed_count = (
        Movie.select()
        .where((Movie.is_subscribed == True) & (Movie.is_blacklisted == False))
        .count()
    )
    actor_subscribed_count = (
        Actor.select()
        .where((Actor.is_subscribed == True) & Actor.merged_into.is_null())
        .count()
    )
    video_item_count = VideoItem.select().count()
    subtitle_count = Subtitle.select().count()
    return {
        "jav_media_count": int(jav_media_count),
        "video_media_count": int(video_media_count),
        "playable_movie_count": int(playable_movie_count),
        "movie_total_count": int(movie_total_count),
        "movie_subscribed_count": int(movie_subscribed_count),
        "actor_subscribed_count": int(actor_subscribed_count),
        "video_item_count": int(video_item_count),
        "subtitle_count": int(subtitle_count),
    }


def _external_scan_metrics() -> dict[str, object]:
    jav_library_count = 0
    video_library_count = 0
    library_rows = (
        MediaLibrary.select(MediaLibrary.content_kind, fn.COUNT(MediaLibrary.id))
        .where(MediaLibrary.library_mode == LIBRARY_MODE_EXTERNAL_SCAN)
        .group_by(MediaLibrary.content_kind)
        .tuples()
    )
    for content_kind, raw_count in library_rows:
        count = int(raw_count or 0)
        if content_kind == LIBRARY_CONTENT_KIND_JAV:
            jav_library_count += count
        elif content_kind == LIBRARY_CONTENT_KIND_VIDEO:
            video_library_count += count

    jav_matched_media_count = 0
    unmatched_media_count = 0
    ignored_media_count = 0
    unmatched_reason_counts = {key: 0 for key in _UNMATCHED_REASON_KEYS}
    unmatched_reason_counts["other"] = 0

    status_rows = (
        Media.select(
            Media.match_status,
            Media.match_error_reason,
            fn.COUNT(Media.id),
        )
        .join(MediaLibrary)
        .where(
            (MediaLibrary.library_mode == LIBRARY_MODE_EXTERNAL_SCAN)
            & (MediaLibrary.content_kind == LIBRARY_CONTENT_KIND_JAV)
            & (Media.valid == True)
        )
        .group_by(Media.match_status, Media.match_error_reason)
        .tuples()
    )
    for match_status, raw_reason, raw_count in status_rows:
        count = int(raw_count or 0)
        if match_status == Media.MATCH_STATUS_MATCHED:
            jav_matched_media_count += count
        elif match_status == Media.MATCH_STATUS_UNMATCHED:
            unmatched_media_count += count
            reason = str(raw_reason or "").strip()
            bucket = reason if reason in _UNMATCHED_REASON_KEYS else "other"
            unmatched_reason_counts[bucket] += count
        elif match_status == Media.MATCH_STATUS_IGNORED:
            ignored_media_count += count

    return {
        "library_count": jav_library_count + video_library_count,
        "jav_library_count": jav_library_count,
        "video_library_count": video_library_count,
        "jav_matched_media_count": jav_matched_media_count,
        "unmatched_media_count": unmatched_media_count,
        "ignored_media_count": ignored_media_count,
        "unmatched_reason_counts": unmatched_reason_counts,
    }


def _feature_metrics(now_utc: datetime) -> dict[str, object]:
    user_row = User.select(User.language).order_by(User.id.asc()).first()
    raw_language = (user_row.language if user_row is not None else None) or ""
    language = raw_language if raw_language in _SUPPORTED_LANGUAGES else "unset"

    strm_row = StrmExportSettings.get_or_none(StrmExportSettings.id == 1)
    strm_export_enabled = bool(strm_row and strm_row.enabled)
    strm_export_library_count = (
        len(strm_row.library_ids)
        if strm_row is not None and isinstance(strm_row.library_ids, list)
        else 0
    )

    policy_row = DownloadSelectionPolicy.get_or_none(DownloadSelectionPolicy.id == 1)
    download_policy_customized = bool(
        policy_row is not None and int(policy_row.version or 1) > 1
    )

    download_client_counts: dict[str, int] = {}
    client_rows = (
        DownloadClient.select(
            MediaLibrary.provider_key, fn.COUNT(DownloadClient.id)
        )
        .join(MediaLibrary)
        .group_by(MediaLibrary.provider_key)
        .tuples()
    )
    for raw_key, client_count in client_rows:
        provider_key = str(raw_key or "").strip()
        if provider_key and _PROVIDER_KEY_PATTERN.fullmatch(provider_key):
            download_client_counts[provider_key] = int(client_count or 0)

    indexer_counts = {"pt": 0, "bt": 0}
    for raw_kind, indexer_count in (
        Indexer.select(Indexer.kind, fn.COUNT(Indexer.id))
        .group_by(Indexer.kind)
        .tuples()
    ):
        kind = str(raw_kind or "").strip().lower()
        if kind in indexer_counts:
            indexer_counts[kind] += int(indexer_count or 0)

    api_key_count = ApiKey.select().count()
    api_key_active_30d = (
        ApiKey.select()
        .where(ApiKey.last_used_at >= now_utc - timedelta(days=30))
        .exists()
    )

    return {
        "language": language,
        "qdrant_enabled": bool(optional_services.movie_similarity_enabled()),
        "image_search_enabled": bool(optional_services.image_search_enabled()),
        "image_search_indexed": bool(ImageSearchIndexState.select().exists()),
        "strm_export_enabled": strm_export_enabled,
        "strm_export_library_count": int(strm_export_library_count),
        "scheduler_enabled": bool(settings.scheduler.enabled),
        "download_policy_customized": download_policy_customized,
        "download_client_counts": dict(sorted(download_client_counts.items())),
        "indexer_counts": indexer_counts,
        "api_key_count": int(api_key_count),
        "api_key_active_30d": bool(api_key_active_30d),
    }


def _to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _human_activity_bucket(
    latest_activity: datetime | None,
    *,
    now_utc: datetime,
) -> str:
    if latest_activity is None:
        return "never"
    elapsed = now_utc - latest_activity
    if elapsed <= timedelta(hours=24):
        return "24h"
    if elapsed <= timedelta(days=7):
        return "7d"
    if elapsed <= timedelta(days=30):
        return "30d"
    return "stale"


def _activity_metrics(now_utc: datetime) -> dict[str, object]:
    timestamps = [
        normalized
        for raw in (
            User.select(fn.MAX(User.last_login_at)).scalar(),
            MediaProgress.select(fn.MAX(MediaProgress.last_watched_at)).scalar(),
            ViewHistory.select(fn.MAX(ViewHistory.viewed_at)).scalar(),
        )
        if (normalized := _to_naive_utc(raw)) is not None
    ]
    latest_activity = max(timestamps) if timestamps else None
    watched_7d = (
        MediaProgress.select()
        .where(MediaProgress.last_watched_at >= now_utc - timedelta(days=7))
        .count()
    )
    watched_30d = (
        MediaProgress.select()
        .where(MediaProgress.last_watched_at >= now_utc - timedelta(days=30))
        .count()
    )
    media_progress_total = MediaProgress.select().count()
    return {
        "last_human_activity_bucket": _human_activity_bucket(
            latest_activity, now_utc=now_utc
        ),
        "watched_media_count_7d": int(watched_7d),
        "watched_media_count_30d": int(watched_30d),
        "media_progress_total_count": int(media_progress_total),
        "download_task_counts": count_download_task_buckets(),
    }


def _curation_metrics() -> dict[str, int]:
    return {
        "custom_playlist_count": int(
            Playlist.select().where(Playlist.kind == PLAYLIST_KIND_CUSTOM).count()
        ),
        "smart_playlist_count": int(
            Playlist.select().where(Playlist.kind == PLAYLIST_KIND_SMART).count()
        ),
        "favorites_movie_count": int(
            PlaylistMovie.select()
            .join(Playlist)
            .where(Playlist.kind == PLAYLIST_KIND_FAVORITES)
            .count()
        ),
        "video_collection_count": int(VideoCollection.select().count()),
        "media_point_count": int(MediaPoint.select().count()),
        "moment_collection_count": int(MomentCollection.select().count()),
        "media_clip_count": int(MediaClip.select().count()),
        "clip_collection_count": int(ClipCollection.select().count()),
        "movie_rating_count": int(MovieRating.select().count()),
        "rating_dimension_count": int(RatingDimension.select().count()),
        "media_tag_count": int(MediaTag.select().count()),
    }


def _build_payload() -> dict[str, object]:
    now_utc = utc_now_for_db()
    managed_media_file_count, managed_media_total_bytes = _managed_media_metrics()
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "instance_id": _load_or_create_instance_id(),
        "backend_version": resolve_backend_version(),
        "plugins": [
            {"id": plugin["plugin_id"], "version": plugin["version"]}
            for plugin in PluginManager().list_plugins()
        ],
        "platform": platform.system().lower(),
        "cpu_architecture": platform.machine(),
        "managed_media_file_count": managed_media_file_count,
        "managed_media_total_bytes": managed_media_total_bytes,
        "media_libraries": _media_library_metrics(),
        "clients": _recent_clients(),
        "deployment": _deployment_metrics(),
        "features": _feature_metrics(now_utc),
        "content": _content_metrics(),
        "external_scan": _external_scan_metrics(),
        "activity": _activity_metrics(now_utc),
        "curation": _curation_metrics(),
    }
    cpu_model = _cpu_model()
    if cpu_model:
        payload["cpu_model"] = cpu_model
    cpu_cores = _cpu_cores()
    if cpu_cores:
        payload["cpu_cores"] = cpu_cores
    memory_total_bytes = _memory_total_bytes()
    if memory_total_bytes:
        payload["memory_total_bytes"] = memory_total_bytes
    return payload


def report() -> None:
    if not is_enabled():
        return
    payload = _build_payload()
    try:
        response = httpx.post(TELEMETRY_ENDPOINT, json=payload, timeout=10.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning(
            "Telemetry heartbeat failed endpoint={} detail={}",
            TELEMETRY_ENDPOINT,
            exc,
        )
