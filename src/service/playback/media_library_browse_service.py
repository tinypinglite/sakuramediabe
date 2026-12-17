"""外部扫描媒体库目录投影浏览（合集卡 / 分季 / 面包屑下钻）与目录自定义元数据。"""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any

from peewee import JOIN

from src.common import build_signed_media_url
from src.common.errors import ApiError
from src.common.movie_numbers import number_contains_keyword
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_MODE_EXTERNAL_SCAN,
    Image,
    LibraryFolderMeta,
    Media,
    MediaLibrary,
    Movie,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderUnavailableError,
)
from src.schema.catalog.actors import ImageResource
from src.schema.common.pagination import PageResponse
from src.schema.playback.library_browse import (
    LibraryFolderBreadcrumbResource,
    LibraryFolderBrowseResource,
    LibraryFolderMediaItemResource,
    LibraryFolderMetaResource,
    LibraryFolderMetaUpsertRequest,
    LibrarySubfolderCardResource,
)
from src.service.helpers import validate_page
from src.service.playback.provider_helpers import require_library
from src.service.videos import video_item_service

DIRECT_SUBFOLDER_SENTINEL = "__direct__"
ROOT_PREFIX = "root:"


def _normalize_folder_path(raw: str | None) -> str:
    cleaned = (raw or "").strip().replace("\\", "/").strip("/")
    if not cleaned:
        return ""
    parts = [part for part in cleaned.split("/") if part]
    if any(part in (".", "..") or "\x00" in part for part in parts):
        raise ApiError(422, "invalid_folder_path", "无效的目录路径")
    return "/".join(parts)


def _scan_root_map(library: MediaLibrary) -> list[dict[str, str]]:
    roots = (library.library_config or {}).get("scan_roots")
    if not isinstance(roots, list):
        return []
    result: list[dict[str, str]] = []
    for item in roots:
        if isinstance(item, dict) and item.get("root_key"):
            result.append(
                {
                    "root_key": str(item["root_key"]),
                    "display_path": str(item.get("display_path") or item["root_key"]),
                }
            )
    return result


def _virtual_folder_path(
    media: Media, *, multi_root: bool
) -> str:
    base = (media.folder_path or "").strip("/")
    if multi_root and media.scan_root_key:
        root_seg = f"{ROOT_PREFIX}{media.scan_root_key}"
        return f"{root_seg}/{base}" if base else root_seg
    return base


def _virtual_relative_path(
    media: Media, *, multi_root: bool
) -> str:
    rel = (media.relative_path or media.file_name or "").strip("/")
    if multi_root and media.scan_root_key:
        return f"{ROOT_PREFIX}{media.scan_root_key}/{rel}" if rel else f"{ROOT_PREFIX}{media.scan_root_key}"
    return rel


def _segment_display_name(
    segment: str, root_labels: dict[str, str]
) -> str:
    if segment.startswith(ROOT_PREFIX):
        key = segment[len(ROOT_PREFIX) :]
        label = root_labels.get(key)
        if label:
            return PurePosixPath(label).name or label
        return key
    return segment


def _cover_for_media(media: Media) -> tuple[ImageResource | None, ImageResource | None]:
    if media.movie_number and media.movie is not None:
        cover = (
            ImageResource.from_attributes_model(media.movie.cover_image)
            if media.movie.cover_image_id is not None
            else None
        )
        thin = (
            ImageResource.from_attributes_model(media.movie.thin_cover_image)
            if media.movie.thin_cover_image_id is not None
            else None
        )
        return cover, thin
    if media.video_item_id and media.video_item is not None:
        cover = (
            ImageResource.from_attributes_model(media.video_item.cover_image)
            if media.video_item.cover_image_id is not None
            else None
        )
        return cover, None
    if media.preview_image_id is not None:
        return ImageResource.from_attributes_model(media.preview_image), None
    return None, None


def _media_display_title(media: Media) -> str:
    if media.movie_number and media.movie is not None:
        return media.movie.title or media.movie_number
    if media.video_item_id and media.video_item is not None:
        return media.video_item.title or media.file_name
    return media.file_name


def _media_kind(media: Media) -> str:
    if media.movie_number:
        return "jav"
    if media.video_item_id:
        return "video"
    return "unmatched"


def _sort_key_for_media(media: Media, sort_field: str):
    if sort_field == "created_at":
        return (media.created_at, media.id)
    if sort_field == "duration":
        return (media.duration_seconds, media.id)
    if sort_field == "file_size":
        return (media.file_size_bytes, media.id)
    return (_media_display_title(media).casefold(), media.file_name.casefold(), media.id)


def _parse_sort(raw_sort: str | None) -> tuple[str, bool]:
    normalized = (raw_sort or "").strip().lower() or "name:asc"
    field, _, direction = normalized.partition(":")
    if field not in {"name", "title", "created_at", "duration", "file_size"}:
        raise ApiError(422, "invalid_folder_sort", f"不支持的排序字段: {raw_sort}")
    if field == "title":
        field = "name"
    if direction not in {"", "asc", "desc"}:
        raise ApiError(422, "invalid_folder_sort", f"不支持的排序方向: {raw_sort}")
    reverse = direction == "desc" if direction else (field != "name")
    return field, reverse


def _load_library_medias(library: MediaLibrary) -> list[Media]:
    movie_cover = Image.alias()
    movie_thin = Image.alias()
    video_cover = Image.alias()
    preview_img = Image.alias()
    return list(
        Media.select(
            Media,
            Movie,
            movie_cover,
            movie_thin,
            VideoItem,
            video_cover,
            preview_img,
        )
        .join(Movie, JOIN.LEFT_OUTER, on=(Media.movie == Movie.movie_number))
        .join(
            movie_cover,
            JOIN.LEFT_OUTER,
            on=(Movie.cover_image == movie_cover.id),
            attr="cover_image",
        )
        .switch(Movie)
        .join(
            movie_thin,
            JOIN.LEFT_OUTER,
            on=(Movie.thin_cover_image == movie_thin.id),
            attr="thin_cover_image",
        )
        .switch(Media)
        .join(VideoItem, JOIN.LEFT_OUTER)
        .join(
            video_cover,
            JOIN.LEFT_OUTER,
            on=(VideoItem.cover_image == video_cover.id),
            attr="cover_image",
        )
        .switch(Media)
        .join(
            preview_img,
            JOIN.LEFT_OUTER,
            on=(Media.preview_image == preview_img.id),
            attr="preview_image",
        )
        .where(
            Media.library == library.id,
            Media.valid == True,
            (
                Media.match_status == Media.MATCH_STATUS_MATCHED
                if library.content_kind == LIBRARY_CONTENT_KIND_JAV
                else Media.match_status != Media.MATCH_STATUS_IGNORED
            ),
        )
        .order_by(Media.created_at.desc(), Media.id.desc())
    )


def browse_folders(
    library_id: int,
    *,
    path: str = "",
    include_descendant_items: bool | None = None,
    subfolder: str | None = None,
    query: str | None = None,
    sort: str | None = None,
    page: int = 1,
    page_size: int = 40,
) -> LibraryFolderBrowseResource:
    library = require_library(library_id)
    validate_page(
        page,
        page_size,
        error_code="invalid_folder_browse_filter",
        max_page_size=200,
    )
    current_path = _normalize_folder_path(path)
    sub_filter = (
        DIRECT_SUBFOLDER_SENTINEL
        if (subfolder or "").strip() == DIRECT_SUBFOLDER_SENTINEL
        else _normalize_folder_path(subfolder)
    )
    sort_field, sort_reverse = _parse_sort(sort)
    keyword = (query or "").strip().casefold()

    roots = _scan_root_map(library)
    multi_root = len(roots) > 1
    root_labels = {r["root_key"]: r["display_path"] for r in roots}

    all_medias = _load_library_medias(library)
    media_by_id = {m.id: m for m in all_medias}

    meta_rows = {
        row.folder_path: row
        for row in LibraryFolderMeta.select(LibraryFolderMeta, Image)
        .join(Image, JOIN.LEFT_OUTER, on=(LibraryFolderMeta.cover_image == Image.id))
        .where(LibraryFolderMeta.library == library.id)
    }

    prefix = f"{current_path}/" if current_path else ""
    descendant_medias: list[tuple[Media, str, str]] = []
    direct_medias: list[tuple[Media, str, str]] = []
    subfolder_buckets: dict[str, list[tuple[Media, str]]] = defaultdict(list)
    subfolder_children: dict[str, set[str]] = defaultdict(set)

    for media in all_medias:
        v_folder = _virtual_folder_path(media, multi_root=multi_root)
        v_rel = _virtual_relative_path(media, multi_root=multi_root)
        if current_path:
            if v_folder == current_path:
                direct_medias.append((media, v_folder, v_rel))
                descendant_medias.append((media, v_folder, v_rel))
            elif v_folder.startswith(prefix):
                descendant_medias.append((media, v_folder, v_rel))
                rest = v_folder[len(prefix) :]
                parts = rest.split("/")
                child_seg = parts[0]
                child_path = f"{prefix}{child_seg}"
                subfolder_buckets[child_path].append((media, v_folder))
                if len(parts) > 1:
                    subfolder_children[child_path].add(parts[1])
        else:
            descendant_medias.append((media, v_folder, v_rel))
            if not v_folder:
                direct_medias.append((media, v_folder, v_rel))
            else:
                parts = v_folder.split("/")
                child_seg = parts[0]
                subfolder_buckets[child_seg].append((media, v_folder))
                if len(parts) > 1:
                    subfolder_children[child_seg].add(parts[1])

    # 构造子目录合集卡（带自动或自定义封面）
    subfolders: list[LibrarySubfolderCardResource] = []
    for child_path in sorted(subfolder_buckets.keys(), key=lambda p: p.casefold()):
        bucket = subfolder_buckets[child_path]
        seg_name = child_path.rsplit("/", 1)[-1]
        meta = meta_rows.get(child_path)

        cover_img: ImageResource | None = None
        cover_media_id: int | None = None
        if meta is not None:
            if meta.cover_image_id is not None:
                cover_img = ImageResource.from_attributes_model(meta.cover_image)
            elif meta.cover_media_id is not None and meta.cover_media_id in media_by_id:
                c_img, _ = _cover_for_media(media_by_id[meta.cover_media_id])
                if c_img is not None:
                    cover_img = c_img
                    cover_media_id = meta.cover_media_id
        if cover_img is None:
            for m, _ in bucket:
                c_img, _ = _cover_for_media(m)
                if c_img is not None:
                    cover_img = c_img
                    cover_media_id = m.id
                    break

        subfolders.append(
            LibrarySubfolderCardResource(
                name=_segment_display_name(seg_name, root_labels),
                display_name=meta.display_name if meta is not None else None,
                path=child_path,
                item_count=len(bucket),
                child_folder_count=len(subfolder_children.get(child_path, ())),
                total_duration_seconds=sum(m.duration_seconds for m, _ in bucket),
                cover_image=cover_img,
                cover_media_id=cover_media_id,
            )
        )

    # 选择展示的视频条目集合：未显式指定 include_descendant_items 时，
    # 单层分季目录（所有子目录均为叶子目录）自动默认聚合全部子孙视频。
    is_leaf_season_level = (
        bool(current_path)
        and bool(subfolders)
        and all(sf.child_folder_count == 0 for sf in subfolders)
    )
    effective_include_descendants = (
        is_leaf_season_level
        if include_descendant_items is None
        else include_descendant_items
    )
    if effective_include_descendants:
        if sub_filter == DIRECT_SUBFOLDER_SENTINEL:
            selected = direct_medias
        elif sub_filter:
            target_sub = (
                sub_filter
                if not current_path or sub_filter.startswith(prefix)
                else f"{prefix}{sub_filter}"
            )
            target_sub_prefix = f"{target_sub}/"
            selected = [
                item
                for item in descendant_medias
                if item[1] == target_sub or item[1].startswith(target_sub_prefix)
            ]
        else:
            selected = descendant_medias
    else:
        selected = direct_medias

    if keyword:
        selected = [
            item
            for item in selected
            if keyword in _media_display_title(item[0]).casefold()
            or keyword in item[0].file_name.casefold()
            or keyword in item[2].casefold()
            or (
                item[0].movie_number
                and (
                    keyword in item[0].movie_number.casefold()
                    or number_contains_keyword(item[0].movie_number, keyword)
                )
            )
        ]

    selected.sort(
        key=lambda item: _sort_key_for_media(item[0], sort_field),
        reverse=sort_reverse,
    )
    total_items = len(selected)
    start = (page - 1) * page_size
    page_slice = selected[start : start + page_size]

    try:
        bundle = MEDIA_PROVIDER_REGISTRY.require(library.provider_key)
        default_delivery = bundle.playback_deliveries[0]
    except ProviderUnavailableError:
        default_delivery = None

    video_ids = [m.video_item_id for m, _, _ in page_slice if m.video_item_id is not None]
    collections_map = video_item_service.collections_by_video_id(video_ids)

    item_resources: list[LibraryFolderMediaItemResource] = []
    for media, v_folder, v_rel in page_slice:
        cover_img, thin_img = _cover_for_media(media)
        play_url = (
            build_signed_media_url(media.id, delivery=default_delivery)
            if media.valid and default_delivery is not None
            else None
        )
        item_resources.append(
            LibraryFolderMediaItemResource(
                media_id=media.id,
                kind=_media_kind(media),  # type: ignore[arg-type]
                movie_number=media.movie_number,
                video_item_id=media.video_item_id,
                title=_media_display_title(media),
                file_name=media.file_name,
                relative_path=v_rel,
                folder_path=v_folder,
                duration_seconds=media.duration_seconds,
                file_size_bytes=media.file_size_bytes,
                resolution=media.resolution,
                valid=media.valid,
                match_status=media.match_status,  # type: ignore[arg-type]
                match_error_reason=media.match_error_reason,
                parsed_movie_number=media.parsed_movie_number,
                cover_image=cover_img,
                thin_cover_image=thin_img,
                play_url=play_url,
                play_provider_key=library.provider_key,
                collections=(
                    collections_map.get(media.video_item_id, [])
                    if media.video_item_id is not None
                    else []
                ),
                created_at=media.created_at,
            )
        )

    # 面包屑
    breadcrumbs = [LibraryFolderBreadcrumbResource(name=library.name, path="")]
    if current_path:
        acc: list[str] = []
        for seg in current_path.split("/"):
            acc.append(seg)
            seg_path = "/".join(acc)
            seg_meta = meta_rows.get(seg_path)
            seg_name = (
                seg_meta.display_name
                if seg_meta is not None and seg_meta.display_name
                else _segment_display_name(seg, root_labels)
            )
            breadcrumbs.append(
                LibraryFolderBreadcrumbResource(name=seg_name, path=seg_path)
            )

    current_meta_row = meta_rows.get(current_path) if current_path else None
    current_meta: LibraryFolderMetaResource | None = None
    if current_path:
        c_cover: ImageResource | None = None
        c_media_id: int | None = None
        if current_meta_row is not None:
            if current_meta_row.cover_image_id is not None:
                c_cover = ImageResource.from_attributes_model(current_meta_row.cover_image)
            elif (
                current_meta_row.cover_media_id is not None
                and current_meta_row.cover_media_id in media_by_id
            ):
                c_cover, _ = _cover_for_media(media_by_id[current_meta_row.cover_media_id])
                c_media_id = current_meta_row.cover_media_id
        if c_cover is None:
            for m, _, _ in descendant_medias:
                c_img, _ = _cover_for_media(m)
                if c_img is not None:
                    c_cover = c_img
                    c_media_id = m.id
                    break
        current_meta = LibraryFolderMetaResource(
            folder_path=current_path,
            display_name=(
                current_meta_row.display_name if current_meta_row is not None else None
            ),
            cover_media_id=c_media_id,
            cover_image=c_cover,
        )

    return LibraryFolderBrowseResource(
        library_id=library.id,
        library_name=library.name,
        library_mode=library.library_mode,  # type: ignore[arg-type]
        content_kind=library.content_kind,  # type: ignore[arg-type]
        current_path=current_path,
        breadcrumbs=breadcrumbs,
        folder_meta=current_meta,
        total_descendant_items=len(descendant_medias),
        direct_item_count=len(direct_medias),
        subfolders=subfolders,
        items=PageResponse[LibraryFolderMediaItemResource](
            items=item_resources,
            page=page,
            page_size=page_size,
            total=total_items,
        ),
    )


def upsert_folder_meta(
    library_id: int, payload: LibraryFolderMetaUpsertRequest
) -> LibraryFolderMetaResource:
    library = require_library(library_id)
    folder_path = _normalize_folder_path(payload.folder_path)
    if not folder_path:
        raise ApiError(422, "invalid_folder_path", "目录路径不能为空")

    roots = _scan_root_map(library)
    multi_root = len(roots) > 1

    cover_media: Media | None = None
    if payload.cover_media_id is not None:
        cover_media = Media.get_or_none(
            Media.id == payload.cover_media_id, Media.library == library.id
        )
        if cover_media is None:
            raise ApiError(404, "media_not_found", "封面媒体不存在或不属于该媒体库")
        v_folder = _virtual_folder_path(cover_media, multi_root=multi_root)
        if v_folder != folder_path and not v_folder.startswith(f"{folder_path}/"):
            raise ApiError(
                422,
                "folder_cover_media_out_of_scope",
                "所选封面媒体不在目标目录范围内",
            )

    display_name = (
        payload.display_name.strip() or None
        if payload.display_name is not None
        else None
    )

    existing = LibraryFolderMeta.get_or_none(
        LibraryFolderMeta.library == library.id,
        LibraryFolderMeta.folder_path == folder_path,
    )
    obsolete_image_paths: set[str] = set()
    if existing is None:
        existing = LibraryFolderMeta.create(
            library=library,
            folder_path=folder_path,
            display_name=display_name,
            cover_media=cover_media,
        )
    else:
        old_cover_image = (
            existing.cover_image
            if payload.cover_media_id is not None and existing.cover_image_id is not None
            else None
        )
        if payload.display_name is not None:
            existing.display_name = display_name
        if payload.cover_media_id is not None:
            existing.cover_media = cover_media
            existing.cover_image = None
        existing.save()
        if old_cover_image is not None:
            from src.service.catalog import image_cleanup_service

            obsolete_image_paths |= image_cleanup_service.delete_image_record_if_unused(
                old_cover_image
            )
    if obsolete_image_paths:
        from src.service.catalog import image_cleanup_service

        image_cleanup_service.delete_obsolete_image_files(obsolete_image_paths)

    cover_img: ImageResource | None = None
    if existing.cover_image_id is not None:
        cover_img = ImageResource.from_attributes_model(existing.cover_image)
    else:
        resolved_cover_media = cover_media
        if resolved_cover_media is None and existing.cover_media_id is not None:
            resolved_cover_media = Media.get_or_none(
                Media.id == existing.cover_media_id
            )
        if resolved_cover_media is not None:
            cover_img, _ = _cover_for_media(resolved_cover_media)
    return LibraryFolderMetaResource(
        folder_path=existing.folder_path,
        display_name=existing.display_name,
        cover_media_id=existing.cover_media_id,
        cover_image=cover_img,
    )


def delete_folder_meta(library_id: int, *, folder_path: str) -> None:
    library = require_library(library_id)
    normalized = _normalize_folder_path(folder_path)
    if not normalized:
        raise ApiError(422, "invalid_folder_path", "目录路径不能为空")
    existing = LibraryFolderMeta.get_or_none(
        LibraryFolderMeta.library == library.id,
        LibraryFolderMeta.folder_path == normalized,
    )
    if existing is None:
        return
    old_cover_image = existing.cover_image if existing.cover_image_id is not None else None
    existing.delete_instance()
    if old_cover_image is not None:
        from src.service.catalog import image_cleanup_service

        obsolete_paths = image_cleanup_service.delete_image_record_if_unused(
            old_cover_image
        )
        image_cleanup_service.delete_obsolete_image_files(obsolete_paths)


__all__ = [
    "DIRECT_SUBFOLDER_SENTINEL",
    "browse_folders",
    "delete_folder_meta",
    "upsert_folder_meta",
]
