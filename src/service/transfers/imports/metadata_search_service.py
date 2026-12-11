"""按番号从全部启用元数据插件收集人工匹配候选（供入库失败人工重试使用）。"""

from __future__ import annotations

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from loguru import logger
from PIL import Image as PillowImage

from src.common import build_signed_image_url, normalize_movie_number
from src.common.errors import ApiError
from src.common.media_paths import media_image_root_path
from src.i18n.text import resolve_text
from src.metadata.errors import MetadataNotFoundError
from src.plugins.extensions.metadata import PluginMovieMetadata
from src.schema.transfers.media_import import (
    ImportMetadataCandidateResource,
    ImportMetadataSearchResponse,
    ImportMetadataSourceErrorResource,
)
from src.service.catalog.plugin_sources import MetadataSourceService

SEARCH_ASSET_DIR = "metadata-search"
SEARCH_ASSET_MAX_AGE_SECONDS = 24 * 60 * 60
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}


def _cache_local_cover(image_path: str, search_root: Path, index: int) -> str | None:
    raw_suffix = Path(image_path or "").suffix.lower()
    extension = raw_suffix if raw_suffix in _IMAGE_EXTENSIONS else ".jpg"
    target = search_root / f"{index}{extension}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image_path, target)
        with PillowImage.open(target) as image:
            image.load()
        relative_path = target.relative_to(media_image_root_path()).as_posix()
        return build_signed_image_url(relative_path)
    except Exception as exc:
        target.unlink(missing_ok=True)
        logger.warning(
            "Manual metadata plugin cover cache failed path={} detail={}",
            image_path,
            exc,
        )
        return None


def _plugin_candidate(
    plugin_id: str,
    detail: PluginMovieMetadata,
    source: dict[str, str | None],
    search_root: Path,
    index: int,
) -> ImportMetadataCandidateResource:
    return ImportMetadataCandidateResource(
        candidate_id=f"plugin:{plugin_id}:{detail.movie_number}",
        plugin_id=plugin_id,
        source_name=str(source.get("display_name") or plugin_id),
        source_id=detail.source_id,
        movie_number=detail.movie_number,
        title=detail.title,
        cover_url=_cache_local_cover(detail.cover_image_path, search_root, index),
        release_date=detail.release_date.isoformat(),
        duration_minutes=detail.duration_minutes,
    )


def search_by_number(movie_number: str) -> ImportMetadataSearchResponse:
    """按番号路由并发从适用元数据插件收集候选影片与封面预览（不下载剧照）。"""
    normalized_number = normalize_movie_number(movie_number)
    if not normalized_number:
        raise ApiError(422, "invalid_movie_number", "番号不能为空")

    search_id = uuid4().hex
    search_root = media_image_root_path() / SEARCH_ASSET_DIR / search_id
    routed_sources = list(MetadataSourceService.routed_plugin_sources(normalized_number))
    candidates: list[ImportMetadataCandidateResource] = []
    source_errors: list[ImportMetadataSourceErrorResource] = []

    def _query_one(
        index: int,
        plugin_id: str,
        plugin_name: str,
        plugin_name_i18n: dict[str, str],
    ) -> tuple[ImportMetadataCandidateResource | None, ImportMetadataSourceErrorResource | None]:
        display_name = resolve_text(plugin_name, plugin_name_i18n)
        try:
            with MetadataSourceService.fetch_plugin(
                plugin_id, normalized_number, include_plots=False
            ) as (detail, source):
                return (
                    _plugin_candidate(plugin_id, detail, source, search_root, index),
                    None,
                )
        except MetadataNotFoundError:
            return None, None
        except Exception as exc:
            logger.warning(
                "Manual metadata search plugin failed plugin={} movie_number={} detail={}",
                plugin_id,
                normalized_number,
                exc,
            )
            return (
                None,
                ImportMetadataSourceErrorResource(
                    source=plugin_id,
                    source_name=display_name,
                    reason="metadata_fetch_failed",
                    detail=str(exc),
                ),
            )

    if len(routed_sources) == 1:
        plugin_id, plugin_name, plugin_name_i18n, _source = routed_sources[0]
        candidate, error = _query_one(0, plugin_id, plugin_name, plugin_name_i18n)
        if candidate is not None:
            candidates.append(candidate)
        if error is not None:
            source_errors.append(error)
    elif routed_sources:
        with ThreadPoolExecutor(max_workers=min(len(routed_sources), 6)) as pool:
            futures = [
                pool.submit(_query_one, idx, pid, pname, pname_i18n)
                for idx, (pid, pname, pname_i18n, _source) in enumerate(routed_sources)
            ]
            for future in futures:
                candidate, error = future.result()
                if candidate is not None:
                    candidates.append(candidate)
                if error is not None:
                    source_errors.append(error)

    if not candidates:
        shutil.rmtree(search_root, ignore_errors=True)
    return ImportMetadataSearchResponse(
        movie_number=normalized_number,
        candidates=candidates,
        source_errors=source_errors,
    )


def resolve_candidate_reference(candidate_id: str) -> dict[str, str]:
    parts = (candidate_id or "").strip().split(":")
    if len(parts) == 3 and parts[0] == "plugin":
        _, plugin_id, movie_number = parts
        if (
            plugin_id
            and movie_number
            and MetadataSourceService.is_plugin_enabled(plugin_id)
        ):
            return {
                "plugin_id": plugin_id,
                "movie_number": normalize_movie_number(movie_number),
            }
    raise ApiError(422, "invalid_metadata_candidate", "元数据候选无效或已失效")


@contextmanager
def fetch_candidate(candidate_id: str):
    reference = resolve_candidate_reference(candidate_id)
    with MetadataSourceService.fetch_plugin(
        reference["plugin_id"], reference["movie_number"]
    ) as (detail, source):
        if normalize_movie_number(detail.movie_number) != normalize_movie_number(
            reference["movie_number"]
        ):
            raise ApiError(422, "metadata_candidate_mismatch", "元数据候选番号不匹配")
        yield detail, source


def cleanup_search_assets() -> int:
    root = media_image_root_path() / SEARCH_ASSET_DIR
    if not root.is_dir() or root.is_symlink():
        return 0
    now = time.time()
    deleted = 0
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        try:
            stale = now - child.stat().st_mtime > SEARCH_ASSET_MAX_AGE_SECONDS
        except OSError:
            continue
        if not stale:
            continue
        shutil.rmtree(child, ignore_errors=True)
        deleted += 1
    try:
        root.rmdir()
    except OSError:
        pass
    return deleted
