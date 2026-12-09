"""可复用下载资源库查询、单条重投及后台批量重投服务。"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from loguru import logger
from peewee import JOIN, fn

from src.common.errors import ApiError
from src.common.media_import_status import (
    IMPORT_STATUS_RUNNING,
    UNFINISHED_IMPORT_STATUSES,
)
from src.i18n import translate
from src.model import (
    DownloadClient,
    DownloadResourceBlacklist,
    DownloadSubmissionRecord,
    DownloadTask,
    Image,
    Media,
    MediaLibrary,
    Movie,
    VideoCollection,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    DownloadSourceKind,
    ProviderOperationError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.transfers.downloads import (
    DownloadRequestCreateResponse,
    DownloadResourceAvailability,
    DownloadResourceBatchRedownloadRequest,
    DownloadResourceBatchRedownloadResponse,
    DownloadResourceItemResource,
    DownloadResourcePageResponse,
    DownloadResourceProtocol,
    DownloadResourceProtocolCounts,
)
from src.service.helpers import validate_page, with_movie_card_relations
from src.service.playback.provider_helpers import provider_error
from src.service.system.activity import task_runs
from src.service.transfers.downloads import request_service
from src.service.transfers.downloads.common import (
    download_provider,
    is_client_quota_exhausted,
    quota_exhausted_error,
    require_client,
)
from src.service.transfers.downloads.source_resolver import (
    resolve_manual_download_source,
)

DOWNLOAD_RESOURCE_BATCH_REDOWNLOAD_TASK_KEY = "download_resource_batch_redownload"

_VALID_PROTOCOLS: frozenset[str] = frozenset(
    {"ed2k", "magnet", "torrent_magnet", "http"}
)
_VALID_AVAILABILITIES: frozenset[str] = frozenset(
    {"missing", "available", "downloading"}
)
_ACTIVE_DOWNLOAD_STATES = ("queued", "downloading")
_BT_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SKIPPABLE_REDOWNLOAD_ERROR_CODES = frozenset(
    {
        "download_resource_task_active",
        "download_source_unsupported",
        "download_source_blacklisted",
    }
)


@dataclass(frozen=True)
class _ClassifiedSource:
    protocol: DownloadResourceProtocol
    redownload_uri: str
    redownload_source_kind: Literal["ed2k", "magnet", "http"]
    record_source_kind: DownloadSourceKind
    info_hash: str | None


@dataclass
class _AggregatedResource:
    resource_key: str
    # 用于展示资源标题、协议及作为重投源的代表记录（同 BT 资源优先原生 magnet）。
    representative: DownloadSubmissionRecord
    # 严格对应最近一次有效提交（或仅有失败时最近一次失败），保证 latest_* 与 last_submitted_at 一致。
    latest_record: DownloadSubmissionRecord
    classified: _ClassifiedSource
    has_submitted: bool
    last_submitted_at: datetime
    indexer_names: list[str] = field(default_factory=list)
    client_ids: list[int] = field(default_factory=list)
    task_ids: set[int] = field(default_factory=set)
    # 暂存全量记录的聚合值，待确认是否存在 submitted 记录后再决定采用哪组。
    _submitted_indexers: list[str] = field(default_factory=list)
    _submitted_clients: list[int] = field(default_factory=list)
    _submitted_tasks: set[int] = field(default_factory=set)


def _normalize_info_hash(value: str | None) -> str | None:
    raw = (value or "").strip().lower()
    if _BT_HEX_HASH_RE.fullmatch(raw):
        return raw
    return None


def _effective_resource_key(record: DownloadSubmissionRecord) -> str:
    key = (record.resource_key or "").strip()
    if key:
        return key
    info_hash = _normalize_info_hash(record.info_hash)
    if info_hash is not None:
        return f"bt:{info_hash}"
    return f"record:{record.id}"


def _classify_record(record: DownloadSubmissionRecord) -> _ClassifiedSource:
    source_uri = (record.source_uri or "").strip()
    lower_uri = source_uri.lower()
    source_kind = (record.source_kind or "").strip().lower()
    info_hash = _normalize_info_hash(record.info_hash)

    if source_kind == "ed2k" or lower_uri.startswith("ed2k://"):
        return _ClassifiedSource(
            protocol="ed2k",
            redownload_uri=source_uri,
            redownload_source_kind="ed2k",
            record_source_kind="ed2k",
            info_hash=None,
        )
    if source_kind == "http":
        return _ClassifiedSource(
            protocol="http",
            redownload_uri=source_uri,
            redownload_source_kind="http",
            record_source_kind="http",
            info_hash=None,
        )
    # 2026-11-03 迁移给存量记录填了默认 source_kind='magnet'，老索引器种子 URL 需按前缀识别。
    if source_kind == "torrent" or (
        source_kind == "magnet" and lower_uri.startswith(("http://", "https://"))
    ):
        redownload_uri = (
            f"magnet:?xt=urn:btih:{info_hash}"
            if info_hash is not None
            else source_uri
        )
        return _ClassifiedSource(
            protocol="torrent_magnet",
            redownload_uri=redownload_uri,
            redownload_source_kind="magnet",
            record_source_kind="torrent",
            info_hash=info_hash,
        )
    if source_kind == "magnet" and lower_uri.startswith("magnet:"):
        return _ClassifiedSource(
            protocol="magnet",
            redownload_uri=source_uri,
            redownload_source_kind="magnet",
            record_source_kind="magnet",
            info_hash=info_hash,
        )
    if info_hash is not None:
        return _ClassifiedSource(
            protocol="torrent_magnet",
            redownload_uri=f"magnet:?xt=urn:btih:{info_hash}",
            redownload_source_kind="magnet",
            record_source_kind="torrent",
            info_hash=info_hash,
        )
    if lower_uri.startswith(("http://", "https://")):
        return _ClassifiedSource(
            protocol="http",
            redownload_uri=source_uri,
            redownload_source_kind="http",
            record_source_kind="http",
            info_hash=None,
        )
    return _ClassifiedSource(
        protocol="magnet",
        redownload_uri=source_uri,
        redownload_source_kind="magnet",
        record_source_kind="magnet",
        info_hash=info_hash,
    )


def _append_unique(items: list, value) -> None:
    if value not in items:
        items.append(value)


def _aggregate_submission_records() -> list[_AggregatedResource]:
    groups: dict[str, _AggregatedResource] = {}
    records = DownloadSubmissionRecord.select().order_by(
        DownloadSubmissionRecord.id.desc()
    )
    for record in records:
        key = _effective_resource_key(record)
        classified = _classify_record(record)
        is_submitted = record.state == "submitted"
        indexer_name = (record.indexer_name or "").strip() or "manual"

        group = groups.get(key)
        if group is None:
            group = _AggregatedResource(
                resource_key=key,
                representative=record,
                latest_record=record,
                classified=classified,
                has_submitted=is_submitted,
                last_submitted_at=record.created_at,
            )
            groups[key] = group
        else:
            if is_submitted:
                if not group.has_submitted:
                    group.has_submitted = True
                    group.representative = record
                    group.latest_record = record
                    group.classified = classified
                    group.last_submitted_at = record.created_at
                elif (
                    group.classified.protocol == "torrent_magnet"
                    and classified.protocol == "magnet"
                ):
                    # 同一 BT 资源同时存在种子转磁力与原生磁力时，保留含 tracker/dn 的原生磁力作为重投代表，
                    # 但 latest_record 保持最近一次提交不变，避免 latest_client / latest_state 错位。
                    group.representative = record
                    group.classified = classified

        _append_unique(group.indexer_names, indexer_name)
        _append_unique(group.client_ids, record.client_id)
        if record.task_id is not None:
            group.task_ids.add(record.task_id)

        if is_submitted:
            _append_unique(group._submitted_indexers, indexer_name)
            _append_unique(group._submitted_clients, record.client_id)
            if record.task_id is not None:
                group._submitted_tasks.add(record.task_id)

    result: list[_AggregatedResource] = []
    for group in groups.values():
        if group.has_submitted:
            group.indexer_names = group._submitted_indexers
            group.client_ids = group._submitted_clients
            group.task_ids = group._submitted_tasks
        result.append(group)
    result.sort(
        key=lambda item: (item.last_submitted_at, item.latest_record.id),
        reverse=True,
    )
    return result


def _active_download_task_condition():
    return (
        DownloadTask.state.in_(_ACTIVE_DOWNLOAD_STATES)
        | (DownloadTask.import_status == IMPORT_STATUS_RUNNING)
        | (
            (DownloadTask.state == "completed")
            & DownloadTask.import_status.in_(UNFINISHED_IMPORT_STATUSES)
        )
    )


def _is_task_active(task: DownloadTask) -> bool:
    if task.state in _ACTIVE_DOWNLOAD_STATES:
        return True
    if task.import_status == IMPORT_STATUS_RUNNING:
        return True
    return task.state == "completed" and task.import_status in UNFINISHED_IMPORT_STATUSES


def _normalize_protocol_filters(protocols: list[str] | None) -> set[str] | None:
    if not protocols:
        return None
    normalized = {value.strip().lower() for value in protocols if value.strip()}
    if not normalized:
        return None
    invalid = sorted(normalized - _VALID_PROTOCOLS)
    if invalid:
        raise ApiError(
            422,
            "invalid_download_resource_filter",
            "下载资源协议筛选参数无效",
            {"protocol": invalid},
        )
    return normalized


def _normalize_availability_filter(availability: str | None) -> str | None:
    if availability is None:
        return None
    normalized = availability.strip().lower()
    if not normalized:
        return None
    if normalized not in _VALID_AVAILABILITIES:
        raise ApiError(
            422,
            "invalid_download_resource_filter",
            "下载资源状态筛选参数无效",
            {"availability": availability},
        )
    return normalized


def _load_clients_with_libraries() -> dict[int, tuple[str, str]]:
    rows = (
        DownloadClient.select(
            DownloadClient.id,
            DownloadClient.name,
            MediaLibrary.name.alias("library_name"),
        )
        .join(MediaLibrary, JOIN.LEFT_OUTER)
        .dicts()
    )
    return {
        int(row["id"]): (str(row["name"]), str(row.get("library_name") or ""))
        for row in rows
    }


def _load_availability_maps(
    groups: list[_AggregatedResource],
) -> tuple[
    dict[str, list[str]],
    set[str],
    dict[int, list[str]],
    set[int],
]:
    jav_numbers = {
        (group.representative.movie_number or "").strip().upper()
        for group in groups
        if (group.representative.movie_number or "").strip()
    }
    video_task_ids = {
        task_id
        for group in groups
        if not (group.representative.movie_number or "").strip()
        for task_id in group.task_ids
    }

    valid_libs_by_movie: dict[str, list[str]] = {}
    active_movies: set[str] = set()
    if jav_numbers:
        for row in (
            Media.select(
                Media.movie.alias("movie_number"),
                MediaLibrary.name.alias("library_name"),
            )
            .join(MediaLibrary, JOIN.LEFT_OUTER)
            .where(
                Media.valid == True,
                Media.movie.is_null(False),
                fn.UPPER(Media.movie).in_(tuple(jav_numbers)),
            )
            .dicts()
        ):
            number = str(row["movie_number"]).strip().upper()
            lib_name = str(row.get("library_name") or "").strip()
            if lib_name:
                _append_unique(valid_libs_by_movie.setdefault(number, []), lib_name)
            else:
                valid_libs_by_movie.setdefault(number, [])

        for (movie_number,) in (
            DownloadTask.select(DownloadTask.movie)
            .where(
                DownloadTask.movie.is_null(False),
                fn.UPPER(DownloadTask.movie).in_(tuple(jav_numbers)),
                _active_download_task_condition(),
            )
            .distinct()
            .tuples()
        ):
            if movie_number:
                active_movies.add(str(movie_number).strip().upper())

    valid_libs_by_task: dict[int, list[str]] = {}
    active_video_tasks: set[int] = set()
    if video_task_ids:
        for row in (
            Media.select(
                Media.download_task_id,
                MediaLibrary.name.alias("library_name"),
            )
            .join(MediaLibrary, JOIN.LEFT_OUTER)
            .where(
                Media.valid == True,
                Media.download_task_id.in_(tuple(video_task_ids)),
            )
            .dicts()
        ):
            task_id = int(row["download_task_id"])
            lib_name = str(row.get("library_name") or "").strip()
            if lib_name:
                _append_unique(valid_libs_by_task.setdefault(task_id, []), lib_name)
            else:
                valid_libs_by_task.setdefault(task_id, [])

        for (task_id,) in (
            DownloadTask.select(DownloadTask.id)
            .where(
                DownloadTask.id.in_(tuple(video_task_ids)),
                _active_download_task_condition(),
            )
            .tuples()
        ):
            active_video_tasks.add(int(task_id))

    return valid_libs_by_movie, active_movies, valid_libs_by_task, active_video_tasks


def _resolve_availability(
    group: _AggregatedResource,
    *,
    valid_libs_by_movie: dict[str, list[str]],
    active_movies: set[str],
    valid_libs_by_task: dict[int, list[str]],
    active_video_tasks: set[int],
) -> tuple[DownloadResourceAvailability, list[str]]:
    movie_number = (group.representative.movie_number or "").strip().upper()
    if movie_number:
        if movie_number in valid_libs_by_movie:
            return "available", sorted(valid_libs_by_movie[movie_number])
        if movie_number in active_movies:
            return "downloading", []
        return "missing", []

    available_libs: list[str] = []
    has_valid_media = False
    for task_id in group.task_ids:
        if task_id in valid_libs_by_task:
            has_valid_media = True
            for lib_name in valid_libs_by_task[task_id]:
                _append_unique(available_libs, lib_name)
    if has_valid_media:
        return "available", sorted(available_libs)
    if any(task_id in active_video_tasks for task_id in group.task_ids):
        return "downloading", []
    return "missing", []


def _load_movie_titles(movie_numbers: set[str]) -> dict[str, str]:
    if not movie_numbers:
        return {}
    return {
        str(number).strip().upper(): (title or "").strip()
        for number, title in Movie.select(Movie.movie_number, Movie.title)
        .where(fn.UPPER(Movie.movie_number).in_(tuple(movie_numbers)))
        .tuples()
    }


def _load_page_movies(movie_numbers: set[str]) -> dict[str, Movie]:
    if not movie_numbers:
        return {}
    movies_query, _thin_cover_alias = with_movie_card_relations(Movie.select(Movie))
    return {
        movie.movie_number.strip().upper(): movie
        for movie in movies_query.where(
            fn.UPPER(Movie.movie_number).in_(tuple(movie_numbers))
        )
    }


def _load_page_video_covers(task_ids: set[int]) -> dict[int, tuple[str | None, ImageResource | None]]:
    if not task_ids:
        return {}
    result: dict[int, tuple[str | None, ImageResource | None]] = {}
    rows = (
        Media.select(Media.download_task_id, VideoItem, Image)
        .join(VideoItem, JOIN.INNER)
        .join(Image, JOIN.LEFT_OUTER, on=(VideoItem.cover_image == Image.id))
        .where(Media.download_task_id.in_(tuple(task_ids)))
        .order_by(Media.valid.desc(), Media.id.desc())
    )
    for media in rows:
        task_id = media.download_task_id
        if task_id is None or task_id in result:
            continue
        video = media.video_item
        title = (video.title or "").strip() or None
        cover = (
            ImageResource.from_attributes_model(video.cover_image)
            if video.cover_image_id is not None and video.cover_image is not None
            else None
        )
        result[int(task_id)] = (title, cover)
    return result


def list_resources(
    *,
    page: int = 1,
    page_size: int = 20,
    protocols: list[str] | None = None,
    client_id: int | None = None,
    deleted_client_only: bool = False,
    indexer_name: str | None = None,
    availability: str | None = None,
    search: str | None = None,
    include_blacklisted: bool = False,
    include_failed_only: bool = False,
) -> DownloadResourcePageResponse:
    validate_page(page, page_size, error_code="invalid_download_resource_filter")
    if client_id is not None and deleted_client_only:
        raise ApiError(
            422,
            "invalid_download_resource_filter",
            "不能同时按指定下载器和已删除下载器筛选",
        )
    normalized_protocols = _normalize_protocol_filters(protocols)
    normalized_availability = _normalize_availability_filter(availability)
    normalized_indexer = (indexer_name or "").strip() or None
    normalized_search = (search or "").strip().lower()

    groups = _aggregate_submission_records()
    blacklisted_hashes = {
        value.strip().lower()
        for (value,) in DownloadResourceBlacklist.select(
            DownloadResourceBlacklist.info_hash
        ).tuples()
        if value
    }
    clients_by_id = _load_clients_with_libraries()

    # 先按状态开关（是否包含仅失败 / 已拉黑）收缩基础集合，用于计算可选筛选值。
    base_entries: list[tuple[_AggregatedResource, bool]] = []
    available_indexer_set: set[str] = set()
    has_deleted_clients = False
    for group in groups:
        if not include_failed_only and not group.has_submitted:
            continue
        is_blacklisted = (
            group.classified.info_hash is not None
            and group.classified.info_hash in blacklisted_hashes
        )
        if not include_blacklisted and is_blacklisted:
            continue
        base_entries.append((group, is_blacklisted))
        available_indexer_set.update(group.indexer_names)
        if any(cid not in clients_by_id for cid in group.client_ids):
            has_deleted_clients = True

    available_indexers = sorted(
        name for name in available_indexer_set if name != "manual"
    )
    if "manual" in available_indexer_set:
        available_indexers.append("manual")

    base_groups = [group for group, _ in base_entries]
    (
        valid_libs_by_movie,
        active_movies,
        valid_libs_by_task,
        active_video_tasks,
    ) = _load_availability_maps(base_groups)

    movie_titles_for_search: dict[str, str] = {}
    if normalized_search:
        search_movie_numbers = {
            (group.representative.movie_number or "").strip().upper()
            for group in base_groups
            if (group.representative.movie_number or "").strip()
        }
        movie_titles_for_search = _load_movie_titles(search_movie_numbers)

    # 先应用除 protocol 之外的全部筛选，统计各协议计数，再应用 protocol 筛选。
    pre_protocol_entries: list[
        tuple[_AggregatedResource, bool, DownloadResourceAvailability, list[str]]
    ] = []
    counts = {"ed2k": 0, "magnet": 0, "torrent_magnet": 0, "http": 0}
    for group, is_blacklisted in base_entries:
        if client_id is not None and client_id not in group.client_ids:
            continue
        if deleted_client_only and not any(
            cid not in clients_by_id for cid in group.client_ids
        ):
            continue
        if normalized_indexer is not None and normalized_indexer not in group.indexer_names:
            continue

        item_availability, available_libs = _resolve_availability(
            group,
            valid_libs_by_movie=valid_libs_by_movie,
            active_movies=active_movies,
            valid_libs_by_task=valid_libs_by_task,
            active_video_tasks=active_video_tasks,
        )
        if (
            normalized_availability is not None
            and item_availability != normalized_availability
        ):
            continue

        if normalized_search:
            rep = group.representative
            movie_number = (rep.movie_number or "").strip()
            movie_title = movie_titles_for_search.get(movie_number.upper(), "")
            haystacks = (
                movie_number.lower(),
                movie_title.lower(),
                (rep.title or "").lower(),
                (rep.release_title or "").lower(),
                (group.classified.info_hash or "").lower(),
            )
            if not any(normalized_search in text for text in haystacks if text):
                continue

        counts[group.classified.protocol] += 1
        pre_protocol_entries.append(
            (group, is_blacklisted, item_availability, available_libs)
        )

    filtered = [
        entry
        for entry in pre_protocol_entries
        if normalized_protocols is None
        or entry[0].classified.protocol in normalized_protocols
    ]
    total = len(filtered)
    start = (page - 1) * page_size
    page_entries = filtered[start : start + page_size]

    page_movie_numbers = {
        (entry[0].representative.movie_number or "").strip().upper()
        for entry in page_entries
        if (entry[0].representative.movie_number or "").strip()
    }
    page_video_task_ids = {
        task_id
        for entry in page_entries
        if not (entry[0].representative.movie_number or "").strip()
        for task_id in entry[0].task_ids
    }
    movies_by_number = _load_page_movies(page_movie_numbers)
    video_meta_by_task = _load_page_video_covers(page_video_task_ids)

    items: list[DownloadResourceItemResource] = []
    for group, is_blacklisted, item_availability, available_libs in page_entries:
        rep = group.representative
        latest = group.latest_record
        movie_number = (rep.movie_number or "").strip() or None
        media_kind: Literal["jav", "video"] = "jav" if movie_number else "video"
        movie_title: str | None = None
        movie_cover: ImageResource | None = None
        movie_thin_cover: ImageResource | None = None

        if movie_number is not None:
            movie = movies_by_number.get(movie_number.upper())
            if movie is not None:
                movie_title = (movie.title or "").strip() or None
                if movie.cover_image is not None:
                    movie_cover = ImageResource.from_attributes_model(movie.cover_image)
                if movie.thin_cover_image is not None:
                    movie_thin_cover = ImageResource.from_attributes_model(
                        movie.thin_cover_image
                    )
        else:
            for task_id in sorted(group.task_ids, reverse=True):
                meta = video_meta_by_task.get(task_id)
                if meta is not None:
                    movie_title, movie_cover = meta
                    break

        client_meta = clients_by_id.get(latest.client_id)
        items.append(
            DownloadResourceItemResource(
                record_id=rep.id,
                resource_key=group.resource_key,
                media_kind=media_kind,
                movie_number=movie_number,
                movie_title=movie_title,
                movie_cover=movie_cover,
                movie_thin_cover=movie_thin_cover,
                title=rep.title,
                release_title=rep.release_title,
                protocol=group.classified.protocol,
                source_uri=rep.source_uri,
                redownload_uri=group.classified.redownload_uri,
                redownload_source_kind=group.classified.redownload_source_kind,
                info_hash=group.classified.info_hash,
                indexer_names=group.indexer_names,
                client_ids=group.client_ids,
                latest_client_id=latest.client_id,
                latest_client_name=client_meta[0] if client_meta is not None else None,
                latest_library_name=(
                    client_meta[1] or None if client_meta is not None else None
                ),
                latest_state=latest.state,
                latest_error_code=latest.error_code,
                availability=item_availability,
                available_library_names=available_libs,
                is_blacklisted=is_blacklisted,
                last_submitted_at=group.last_submitted_at,
            )
        )

    return DownloadResourcePageResponse(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
        protocol_counts=DownloadResourceProtocolCounts(**counts),
        available_indexers=available_indexers,
        has_deleted_clients=has_deleted_clients,
    )


def _related_submission_task_ids(
    record: DownloadSubmissionRecord,
    *,
    client_id: int | None = None,
    resource_key: str | None = None,
    info_hash: str | None = None,
) -> set[int]:
    """收集同一资源关联的历史 task_id；兼容老数据 resource_key 为 NULL 的记录。"""
    task_ids: set[int] = set()
    if record.task_id is not None and (client_id is None or record.client_id == client_id):
        task_ids.add(int(record.task_id))

    stored_key = (record.resource_key or "").strip()
    effective_key = resource_key if resource_key is not None else _effective_resource_key(record)
    match_conditions = []
    if stored_key:
        match_conditions.append(DownloadSubmissionRecord.resource_key == stored_key)
    elif not effective_key.startswith("record:"):
        match_conditions.append(DownloadSubmissionRecord.resource_key == effective_key)
    if info_hash is not None:
        match_conditions.append(fn.LOWER(DownloadSubmissionRecord.info_hash) == info_hash)

    if match_conditions:
        combined = match_conditions[0]
        for cond in match_conditions[1:]:
            combined = combined | cond
        query = DownloadSubmissionRecord.select(DownloadSubmissionRecord.task_id).where(
            combined,
            DownloadSubmissionRecord.task_id.is_null(False),
        )
        if client_id is not None:
            query = query.where(DownloadSubmissionRecord.client_id == client_id)
        for (task_id,) in query.tuples():
            if task_id is not None:
                task_ids.add(int(task_id))
    return task_ids


def _find_client_tasks_for_resource(
    client: DownloadClient,
    *,
    record: DownloadSubmissionRecord,
    resource_key: str,
    info_hash: str | None,
) -> list[DownloadTask]:
    task_ids = _related_submission_task_ids(
        record,
        client_id=client.id,
        resource_key=resource_key,
        info_hash=info_hash,
    )
    tasks_by_id: dict[int, DownloadTask] = {}
    if task_ids:
        for task in DownloadTask.select().where(
            DownloadTask.client == client.id,
            DownloadTask.id.in_(tuple(task_ids)),
        ):
            tasks_by_id[task.id] = task
    if info_hash is not None:
        for task in DownloadTask.select().where(
            DownloadTask.client == client.id,
            fn.LOWER(DownloadTask.remote_id) == info_hash,
        ):
            tasks_by_id[task.id] = task
    return list(tasks_by_id.values())


def _cleanup_terminal_tasks_before_redownload(
    client: DownloadClient,
    *,
    record: DownloadSubmissionRecord,
    resource_key: str,
    info_hash: str | None,
) -> int | None:
    """复用同一旧下载器重建前清理已终态旧任务（不拉黑），返回可复用的有效合集 ID。"""
    existing_tasks = _find_client_tasks_for_resource(
        client, record=record, resource_key=resource_key, info_hash=info_hash
    )
    if not existing_tasks:
        return None
    for task in existing_tasks:
        if _is_task_active(task):
            raise ApiError(
                409,
                "download_resource_task_active",
                "目标下载器已有该资源的进行中任务",
                {"task_id": task.id, "client_id": client.id},
            )

    preserved_collection_id: int | None = None
    for task in sorted(existing_tasks, key=lambda item: item.id, reverse=True):
        if (
            preserved_collection_id is None
            and task.media_kind == "video"
            and task.collection_id is not None
            and VideoCollection.get_or_none(VideoCollection.id == task.collection_id)
            is not None
        ):
            preserved_collection_id = task.collection_id

    provider = download_provider(client)
    for task in existing_tasks:
        try:
            provider.delete_task(remote_id=task.remote_id, delete_files=False)
        except ProviderOperationError as exc:
            if exc.code != "source_not_found":
                raise provider_error(exc) from exc
        task.delete_instance()
    return preserved_collection_id


def _has_valid_media_for_record(record: DownloadSubmissionRecord) -> bool:
    """口径 B：JAV 按番号检查系统内有效媒体；普通视频按同资源关联任务检查有效媒体。"""
    movie_number = (record.movie_number or "").strip().upper()
    if movie_number:
        return (
            Media.select(Media.id)
            .where(Media.valid == True, fn.UPPER(Media.movie) == movie_number)
            .exists()
        )
    task_ids = _related_submission_task_ids(
        record,
        info_hash=_normalize_info_hash(record.info_hash),
    )
    if not task_ids:
        return False
    return (
        Media.select(Media.id)
        .where(Media.valid == True, Media.download_task_id.in_(tuple(task_ids)))
        .exists()
    )


def redownload_resource(
    record_id: int,
    *,
    client_id: int,
    respect_quota_cooldown: bool = False,
) -> DownloadRequestCreateResponse:
    record = DownloadSubmissionRecord.get_or_none(
        DownloadSubmissionRecord.id == record_id
    )
    if record is None:
        raise ApiError(
            404,
            "download_resource_not_found",
            "下载资源记录不存在",
            {"record_id": record_id},
        )
    client = require_client(client_id)
    classified = _classify_record(record)
    if classified.protocol == "torrent_magnet" and classified.info_hash is None:
        raise ApiError(
            422,
            "invalid_download_resource_hash",
            "种子记录缺少有效的 BT hash，无法转换为磁力链接重投",
        )
    if classified.redownload_source_kind not in MEDIA_PROVIDER_REGISTRY.supported_source_kinds(
        client.library.provider_key
    ):
        raise ApiError(
            422,
            "download_source_unsupported",
            "当前下载器不支持该来源类型",
            {"source_kind": classified.redownload_source_kind},
        )
    if (
        classified.info_hash is not None
        and DownloadResourceBlacklist.select()
        .where(DownloadResourceBlacklist.info_hash == classified.info_hash)
        .exists()
    ):
        raise ApiError(422, "download_source_blacklisted", "该资源已被拉黑")
    if respect_quota_cooldown and is_client_quota_exhausted(client):
        raise quota_exhausted_error(client)

    movie_number = (record.movie_number or "").strip() or None
    media_kind: Literal["jav", "video"] = "jav" if movie_number else "video"
    # 所有纯本地校验须在清理旧终态任务前完成，避免无效链接或非法番号先误删旧任务。
    if media_kind == "jav":
        movie_number = request_service.resolve_manual_movie_number(movie_number)
    resolve_manual_download_source(
        classified.redownload_uri,
        source_kind=classified.redownload_source_kind,
    )

    resource_key = _effective_resource_key(record)
    preserved_collection_id = _cleanup_terminal_tasks_before_redownload(
        client,
        record=record,
        resource_key=resource_key,
        info_hash=classified.info_hash,
    )

    display_name = ((record.release_title or record.title or "").strip()[:255]) or None

    return request_service.create_manual_request(
        client_id=client.id,
        media_kind=media_kind,
        source_uri=classified.redownload_uri,
        source_kind=classified.redownload_source_kind,
        movie_number=movie_number,
        collection_id=preserved_collection_id if media_kind == "video" else None,
        display_name=display_name,
        delete_source_after_import=False,
        respect_quota_cooldown=respect_quota_cooldown,
        record_indexer_name=record.indexer_name,
        record_source_kind=classified.record_source_kind,
        record_release_title=record.release_title,
        record_description=record.description,
    )


def enqueue_batch_redownload(
    request: DownloadResourceBatchRedownloadRequest,
) -> DownloadResourceBatchRedownloadResponse:
    client = require_client(request.client_id)
    unique_ids = list(dict.fromkeys(request.record_ids))
    normalized = request.model_copy(update={"record_ids": unique_ids})
    task = task_runs.create_task_run(
        task_key=DOWNLOAD_RESOURCE_BATCH_REDOWNLOAD_TASK_KEY,
        task_name=translate(
            "tasks.download_resource_batch_redownload.title",
            client_name=client.name,
            count=len(unique_ids),
        ),
        trigger_type="manual",
        params=normalized.model_dump(mode="json"),
    )
    return DownloadResourceBatchRedownloadResponse(
        task_run_id=task.id,
        task_key=task.task_key,
        state=task.state,
    )


def execute_batch_redownload(
    reporter,
    params: dict[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    request = DownloadResourceBatchRedownloadRequest.model_validate(params)
    client = require_client(request.client_id)
    unique_ids = list(dict.fromkeys(request.record_ids))
    total = len(unique_ids)
    records_by_id = {
        record.id: record
        for record in DownloadSubmissionRecord.select().where(
            DownloadSubmissionRecord.id.in_(unique_ids)
        )
    }

    submitted_count = 0
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    quota_exhausted = False
    quota_paused_count = 0

    def _emit_progress(
        processed: int,
        *,
        text: str | None = None,
        force: bool = False,
    ) -> None:
        progress_text = text or translate(
            "tasks.download_resource_batch_redownload.progress.running",
            current=processed,
            total=total,
            submitted=submitted_count,
            skipped=len(skipped),
            failed=len(failed),
        )
        reporter.emit(
            current=processed,
            total=total,
            text=progress_text,
            summary_patch={
                "client_id": client.id,
                "client_name": client.name,
                "total": total,
                "submitted_count": submitted_count,
                "skipped_count": len(skipped),
                "failed_count": len(failed),
                "quota_paused_count": quota_paused_count,
                "quota_exhausted": quota_exhausted,
            },
            force=force,
        )

    def _localize_api_error(exc: ApiError) -> str:
        return translate(
            f"errors.{exc.code}",
            default=exc.message,
            **(exc.params or {}),
        )

    for index, record_id in enumerate(unique_ids, start=1):
        record = records_by_id.get(record_id)
        if record is None:
            skipped.append(
                {
                    "record_id": record_id,
                    "reason": "download_resource_not_found",
                    "message": translate("errors.download_resource_not_found"),
                }
            )
            _emit_progress(index)
            continue

        if request.skip_existing_media and _has_valid_media_for_record(record):
            skipped.append(
                {
                    "record_id": record.id,
                    "movie_number": (record.movie_number or "").strip() or None,
                    "title": record.release_title or record.title,
                    "reason": "existing_media",
                    "message": translate(
                        "tasks.download_resource_batch_redownload.skip.existing_media"
                    ),
                }
            )
            _emit_progress(index)
            continue

        try:
            redownload_resource(
                record.id,
                client_id=client.id,
                respect_quota_cooldown=True,
            )
        except ApiError as exc:
            if exc.code == "provider_quota_exceeded":
                quota_exhausted = True
                quota_paused_count = total - index + 1
                logger.info(
                    "Batch redownload paused due to quota exhaustion client_id={} "
                    "record_id={} remaining={}",
                    client.id,
                    record.id,
                    quota_paused_count,
                )
                _emit_progress(
                    index - 1,
                    text=translate(
                        "tasks.download_resource_batch_redownload.progress.quota_paused",
                        submitted=submitted_count,
                        remaining=quota_paused_count,
                    ),
                    force=True,
                )
                break
            localized_message = _localize_api_error(exc)
            if exc.code in _SKIPPABLE_REDOWNLOAD_ERROR_CODES:
                skipped.append(
                    {
                        "record_id": record.id,
                        "movie_number": (record.movie_number or "").strip() or None,
                        "title": record.release_title or record.title,
                        "reason": exc.code,
                        "message": localized_message,
                    }
                )
            else:
                failed.append(
                    {
                        "record_id": record.id,
                        "movie_number": (record.movie_number or "").strip() or None,
                        "title": record.release_title or record.title,
                        "code": exc.code,
                        "message": localized_message,
                    }
                )
        except Exception as exc:
            logger.warning(
                "Batch redownload failed client_id={} record_id={} detail={}",
                client.id,
                record.id,
                exc,
            )
            failed.append(
                {
                    "record_id": record.id,
                    "movie_number": (record.movie_number or "").strip() or None,
                    "title": record.release_title or record.title,
                    "code": type(exc).__name__,
                    "message": str(exc).strip() or type(exc).__name__,
                }
            )
        else:
            submitted_count += 1
            _emit_progress(index)
            if index < total and request.submit_interval_seconds > 0:
                sleep_fn(request.submit_interval_seconds)
            continue

        _emit_progress(index)

    return {
        "client_id": client.id,
        "client_name": client.name,
        "total": total,
        "submitted_count": submitted_count,
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "quota_paused_count": quota_paused_count,
        "quota_exhausted": quota_exhausted,
        "skipped": skipped,
        "failed": failed,
    }
