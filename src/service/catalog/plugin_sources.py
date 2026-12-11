"""目录域插件扩展来源注册表：元数据（路由/并发拼接/两阶段下载）、影评与互动数。"""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from loguru import logger
from PIL import Image as PillowImage
from PIL import UnidentifiedImageError

from src.common import normalize_movie_number
from src.config.config import settings
from src.i18n import SUPPORTED_LANGUAGES, translate
from src.i18n.text import resolve_text
from src.metadata.errors import MetadataNotFoundError
from src.plugins.extensions import collect_extension_sources, filter_enabled_sources
from src.plugins.extensions.metadata import (
    METADATA_FIELD_TO_GROUP,
    METADATA_SOURCE_EXTENSION_KEY,
    MetadataField,
    MetadataFieldGroup,
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
    metadata_source_matches_number,
    metadata_source_provided_fields,
    validate_metadata_extension,
)
from src.plugins.extensions.reviews import (
    REVIEWS_EXTENSION_KEY,
    PluginMovieReview,
    validate_reviews_extension,
)
from src.plugins.extensions.stats import (
    STATS_SOURCE_EXTENSION_KEY,
    PluginMovieStatsField,
    PluginMovieStatsSource,
    validate_stats_extension,
)
from src.service.catalog import metadata_source_settings_service
from src.service.helpers import find_movie_by_number

LEGACY_STATS_SOURCE = "legacy:host"
LEGACY_HEAT_VERSION = "host:v6"

# DMM/netcdn 常见占位图（如 90x122 now_printing.jpg）精确哈希与保守尺寸下限；
# 仅在宽和高同时小于下限时判为无效缩略/占位图，避免误杀合法图。
_PLACEHOLDER_IMAGE_MD5S = frozenset({"f591f3826a1085af5cdeeca250b2c97a"})
_MIN_VALID_IMAGE_EDGE = 150

_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MAX_SUFFIX_LENGTH = 8
_METADATA_FETCH_MAX_WORKERS = 8
_SINGLE_SOURCE_TIMEOUT_SECONDS = 45.0

_ORDERED_METADATA_FIELDS: tuple[MetadataField, ...] = (
    "title",
    "release_date",
    "duration_minutes",
    "cover_image",
    "summary",
    "maker_name",
    "director_name",
    "series_name",
    "actors",
    "tags",
    "plot_images",
)
_REQUIRED_METADATA_FIELDS: frozenset[MetadataField] = frozenset(
    {"title", "release_date", "duration_minutes", "cover_image"}
)
_ALWAYS_SUPPLEMENT_FIELDS: frozenset[MetadataField] = (
    _REQUIRED_METADATA_FIELDS | frozenset({"plot_images"})
)

_METADATA_EXECUTOR = ThreadPoolExecutor(
    max_workers=_METADATA_FETCH_MAX_WORKERS,
    thread_name_prefix="metadata-source",
)

_LEGACY_FIELD_SPECS = (
    ("score", "float", "stats.fields.score", None),
    ("score_number", "int", "stats.fields.score_number", None),
    ("watched_count", "int", "stats.fields.watched_count", None),
    ("want_watch_count", "int", "stats.fields.want_watch_count", None),
    ("comment_count", "int", "stats.fields.comment_count", None),
)


def _find_enabled_source(sources, plugin_id: str):
    return next((entry for entry in sources if entry[0] == plugin_id), None)


def _image_suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if 1 < len(suffix) <= _MAX_SUFFIX_LENGTH and suffix in _IMAGE_SUFFIXES:
        return suffix
    return ".jpg"


@dataclass(frozen=True)
class MetadataSourceFailure:
    plugin_id: str
    source_name: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            "source": self.plugin_id,
            "source_name": self.source_name,
            "reason": "metadata_fetch_failed",
            "detail": self.detail,
        }


class MetadataSourceError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        failures: tuple[MetadataSourceFailure, ...] = (),
    ):
        self.failures = failures
        super().__init__(message)


@dataclass(frozen=True)
class MetadataFetchOutcome:
    detail: PluginMovieMetadata
    source: dict[str, str | None]
    source_errors: tuple[MetadataSourceFailure, ...] = ()
    field_sources: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ManualScrapeFetchResult:
    """手动刮削单源预览结果：允许部分字段缺失，图片已下载至指定暂存目录。"""

    draft: PluginMovieMetadataDraft
    source: dict[str, str | None]
    cover_file: str | None = None
    plot_files: tuple[str, ...] = ()
    cover_image_warning: str | None = None
    failed_plot_image_count: int = 0


@dataclass
class _FetchedCandidate:
    plugin_id: str
    display_name: str
    source: Any
    source_meta: dict[str, str | None]
    draft: PluginMovieMetadataDraft
    # 兼容 Host API 18 旧插件：fetch_movie 已下载落盘的图片路径。
    preloaded_cover_path: Path | None = None
    preloaded_plot_paths: tuple[Path, ...] = ()
    owned_paths: set[Path] = field(default_factory=set)

    def has_cover(self) -> bool:
        return self.preloaded_cover_path is not None or self.draft.cover_image is not None

    def has_plots(self) -> bool:
        return bool(self.preloaded_plot_paths) or bool(self.draft.plot_images)

    def has_field(self, field_name: MetadataField) -> bool:
        if field_name == "cover_image":
            return self.has_cover()
        if field_name == "plot_images":
            return self.has_plots()
        if field_name == "summary":
            return bool(self.draft.summary.strip())
        if field_name in ("actors", "tags"):
            return bool(getattr(self.draft, field_name))
        return getattr(self.draft, field_name) is not None


class MetadataSourceService:
    sources = ()

    @classmethod
    def import_by_number(
        cls,
        movie_number,
        import_service,
        *,
        force_subscribed=False,
    ):
        existing = find_movie_by_number(movie_number)
        if existing is not None:
            return existing, False
        with cls.fetch(movie_number) as outcome:
            return import_service.import_movie(
                outcome.detail,
                outcome.source,
                force_subscribed=force_subscribed,
            )

    @classmethod
    def register(cls, registrations):
        cls.sources = collect_extension_sources(
            registrations, METADATA_SOURCE_EXTENSION_KEY, validate_metadata_extension
        )

    @classmethod
    def enabled_plugin_sources(cls):
        """按宿主配置顺序返回当前启用且已注册的元数据插件。"""
        return filter_enabled_sources(cls.sources, settings.plugins.enabled)

    @classmethod
    def routed_plugin_sources(cls, movie_number: str):
        """按番号路由声明过滤适用元数据源，保留全局配置顺序。"""
        return tuple(
            entry
            for entry in cls.enabled_plugin_sources()
            if metadata_source_matches_number(entry[3], movie_number)
        )

    @classmethod
    def enabled_actor_movie_sources(cls):
        """按启用顺序返回声明了演员影片列表能力的元数据插件。"""
        return tuple(
            entry
            for entry in cls.enabled_plugin_sources()
            if getattr(entry[3], "fetch_actor_movies", None) is not None
        )

    @classmethod
    def is_plugin_enabled(cls, plugin_id: str) -> bool:
        return _find_enabled_source(cls.enabled_plugin_sources(), plugin_id) is not None

    @staticmethod
    def _plugin_tmp_root(plugin_id: str) -> Path:
        plugin_dir = Path(settings.plugins.root_dir) / plugin_id
        root = plugin_dir / "data" / "metadata-tmp"
        root.resolve().relative_to(plugin_dir.resolve())
        return root

    @staticmethod
    def _delivery_paths(detail: PluginMovieMetadata, root: Path) -> Iterator[Path]:
        request_dir = None
        resolved_root = root.resolve()
        for raw in [detail.cover_image_path, *detail.plot_image_paths]:
            path = Path(raw).resolve()
            relative = path.relative_to(resolved_root)
            if len(relative.parts) < 2 or not path.is_file():
                raise ValueError("图片必须是 metadata-tmp/<请求目录>/ 内的普通文件")
            current_dir = relative.parts[0]
            if request_dir is not None and current_dir != request_dir:
                raise ValueError("同一结果的图片必须来自同一请求目录")
            request_dir = current_dir
            yield path

    @staticmethod
    def _validate_delivery_file(path: Path, request_dir: Path) -> Path:
        resolved = path.resolve()
        resolved_dir = request_dir.resolve()
        resolved.relative_to(resolved_dir)
        if not resolved.is_file():
            raise ValueError("插件交付的图片文件不存在或不是普通文件")
        return resolved

    @staticmethod
    def _cleanup_delivery(paths: set[Path]):
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("元数据交付文件清理失败 path={} detail={}", path, exc)
        for directory in {path.parent for path in paths}:
            try:
                directory.rmdir()
            except OSError:
                pass

    @staticmethod
    def _validate_image_file(path: Path) -> str | None:
        try:
            raw = path.read_bytes()
        except OSError:
            return translate("catalog.image_validation.invalid")
        if hashlib.md5(raw).hexdigest() in _PLACEHOLDER_IMAGE_MD5S:
            return translate("catalog.image_validation.placeholder")
        try:
            with PillowImage.open(BytesIO(raw)) as image:
                image.load()
                width, height = image.size
        except (UnidentifiedImageError, OSError, PillowImage.DecompressionBombError):
            return translate("catalog.image_validation.invalid")
        if width < _MIN_VALID_IMAGE_EDGE and height < _MIN_VALID_IMAGE_EDGE:
            return translate(
                "catalog.image_validation.too_small",
                width=width,
                height=height,
            )
        return None

    @staticmethod
    def _merge_supplement(
        primary: PluginMovieMetadata,
        supplement: PluginMovieMetadata,
    ) -> tuple[PluginMovieMetadata, set[Path], tuple[str, ...]]:
        updates: dict[str, object] = {}
        adopted_paths: set[Path] = set()
        if not primary.plot_image_paths and supplement.plot_image_paths:
            updates["plot_image_paths"] = list(supplement.plot_image_paths)
            adopted_paths.update(
                Path(raw).resolve() for raw in supplement.plot_image_paths
            )
        if not primary.summary.strip() and supplement.summary.strip():
            updates["summary"] = supplement.summary
        for field_name in ("maker_name", "director_name", "series_name"):
            if not getattr(primary, field_name) and getattr(supplement, field_name):
                updates[field_name] = getattr(supplement, field_name)
        if not primary.actors and supplement.actors:
            updates["actors"] = list(supplement.actors)
        if not primary.tags and supplement.tags:
            updates["tags"] = list(supplement.tags)
        if not updates:
            return primary, adopted_paths, ()
        return (
            primary.model_copy(update=updates),
            adopted_paths,
            tuple(updates.keys()),
        )

    @classmethod
    def _download_source_image(
        cls,
        *,
        plugin_id: str,
        source: Any,
        image_ref: PluginImageRef,
        request_dir: Path,
        filename: str,
    ) -> Path:
        downloader = getattr(source, "download_image", None)
        if not callable(downloader):
            raise TypeError(f"元数据插件未实现 download_image: {plugin_id}")
        request_dir.mkdir(parents=True, exist_ok=True)
        target_path = request_dir / filename
        downloaded = Path(downloader(image_ref, target_path))
        return cls._validate_delivery_file(downloaded, request_dir)

    @staticmethod
    def _draft_from_legacy_metadata(
        detail: PluginMovieMetadata,
    ) -> PluginMovieMetadataDraft:
        return PluginMovieMetadataDraft(
            movie_number=detail.movie_number,
            title=detail.title,
            release_date=detail.release_date,
            duration_minutes=detail.duration_minutes,
            cover_image=None,
            summary=detail.summary,
            maker_name=detail.maker_name,
            director_name=detail.director_name,
            series_name=detail.series_name,
            actors=list(detail.actors),
            tags=list(detail.tags),
            plot_images=[],
            source_url=detail.source_url,
            source_id=detail.source_id,
        )

    @staticmethod
    def _wrap_source_error(
        plugin_id: str, display_name: str, exc: Exception
    ) -> MetadataSourceError:
        return MetadataSourceError(
            f"{display_name}: {type(exc).__name__}: {exc}",
            failures=(
                MetadataSourceFailure(
                    plugin_id=plugin_id,
                    source_name=display_name,
                    detail=str(exc),
                ),
            ),
        )

    @classmethod
    def _discard_downloaded(cls, path: Path | None, *, cleanup_empty_dir: bool) -> None:
        if path is None:
            return
        if cleanup_empty_dir:
            cls._cleanup_delivery({path})
        else:
            path.unlink(missing_ok=True)

    @classmethod
    def _download_validated_cover(
        cls,
        *,
        plugin_id: str,
        source: Any,
        movie_number: str,
        image_ref: PluginImageRef,
        request_dir: Path,
        strict: bool,
        cleanup_empty_dir: bool = True,
    ) -> tuple[Path | None, str | None]:
        """下载并校验封面图；strict=True 时失败抛出异常，否则返回本地化 warning。"""
        downloaded: Path | None = None
        try:
            downloaded = cls._download_source_image(
                plugin_id=plugin_id,
                source=source,
                image_ref=image_ref,
                request_dir=request_dir,
                filename=f"cover{_image_suffix(image_ref.url)}",
            )
            issue = cls._validate_image_file(downloaded)
            if issue is not None:
                cls._discard_downloaded(downloaded, cleanup_empty_dir=cleanup_empty_dir)
                if strict:
                    raise ValueError(f"封面图片无效: {issue}")
                return None, issue
            return downloaded, None
        except Exception as exc:
            cls._discard_downloaded(downloaded, cleanup_empty_dir=cleanup_empty_dir)
            if strict:
                raise
            logger.warning(
                "手动刮削封面下载失败 plugin={} movie_number={} detail={}",
                plugin_id,
                movie_number,
                exc,
            )
            return None, translate("catalog.image_validation.download_failed")

    @classmethod
    def _download_validated_plots(
        cls,
        *,
        plugin_id: str,
        source: Any,
        movie_number: str,
        plot_refs: Sequence[PluginImageRef],
        request_dir: Path,
        cleanup_empty_dir: bool = True,
    ) -> tuple[list[Path], int]:
        """逐张下载并校验剧照，忽略损坏或占位图并返回有效路径与失败计数。"""
        valid_paths: list[Path] = []
        failed_count = 0
        for index, plot_ref in enumerate(plot_refs, start=1):
            downloaded: Path | None = None
            try:
                downloaded = cls._download_source_image(
                    plugin_id=plugin_id,
                    source=source,
                    image_ref=plot_ref,
                    request_dir=request_dir,
                    filename=f"plot-{index:02d}{_image_suffix(plot_ref.url)}",
                )
                issue = cls._validate_image_file(downloaded)
                if issue is not None:
                    logger.warning(
                        "忽略无效剧照 plugin={} movie_number={} path={} reason={}",
                        plugin_id,
                        movie_number,
                        downloaded,
                        issue,
                    )
                    cls._discard_downloaded(
                        downloaded, cleanup_empty_dir=cleanup_empty_dir
                    )
                    failed_count += 1
                    continue
                valid_paths.append(downloaded)
            except Exception as exc:
                cls._discard_downloaded(
                    downloaded, cleanup_empty_dir=cleanup_empty_dir
                )
                failed_count += 1
                logger.warning(
                    "剧照下载失败 plugin={} movie_number={} url={} detail={}",
                    plugin_id,
                    movie_number,
                    plot_ref.url,
                    exc,
                )
        return valid_paths, failed_count

    @classmethod
    def _fetch_legacy_delivery(
        cls,
        *,
        plugin_id: str,
        source: Any,
        movie_number: str,
        owned_paths: set[Path],
        verify_number: bool = True,
    ) -> tuple[PluginMovieMetadata, list[Path]]:
        """调用旧协议 fetch_movie 并校验交付路径；将全部交付文件登记进 owned_paths 供回收。"""
        result = source.fetch_movie(movie_number)
        if result is None:
            raise MetadataNotFoundError("movie", movie_number)
        detail = PluginMovieMetadata.model_validate(result)
        root = cls._plugin_tmp_root(plugin_id)
        ordered_paths = list(cls._delivery_paths(detail, root))
        owned_paths.update(ordered_paths)
        if verify_number and normalize_movie_number(
            detail.movie_number
        ) != normalize_movie_number(movie_number):
            raise ValueError("插件返回的番号与请求不匹配")
        return detail, ordered_paths

    @classmethod
    def _load_draft(
        cls,
        plugin_id: str,
        name: str,
        name_i18n: dict[str, str],
        source: Any,
        movie_number: str,
        *,
        verify_number: bool = True,
    ) -> _FetchedCandidate:
        display_name = resolve_text(name, name_i18n)
        try:
            result = source.fetch_metadata(movie_number)
            if result is None:
                raise MetadataNotFoundError("movie", movie_number)
            draft = PluginMovieMetadataDraft.model_validate(result)
            if verify_number and normalize_movie_number(
                draft.movie_number
            ) != normalize_movie_number(movie_number):
                raise ValueError("插件返回的番号与请求不匹配")
        except MetadataNotFoundError:
            raise
        except Exception as exc:
            logger.warning(
                "元数据插件失败 plugin={} movie_number={} detail={}",
                plugin_id,
                movie_number,
                exc,
            )
            raise cls._wrap_source_error(plugin_id, display_name, exc) from exc
        return _FetchedCandidate(
            plugin_id=plugin_id,
            display_name=display_name,
            source=source,
            source_meta={
                "plugin_id": plugin_id,
                "display_name": display_name,
                "source_id": draft.source_id,
                "source_url": draft.source_url,
            },
            draft=draft,
        )

    @classmethod
    def _load_plugin(
        cls,
        plugin_id: str,
        movie_number: str,
        *,
        include_plots: bool = True,
    ):
        entry = _find_enabled_source(cls.enabled_plugin_sources(), plugin_id)
        if entry is None:
            raise MetadataSourceError(f"元数据插件未启用或未注册: {plugin_id}")
        _plugin_id, name, name_i18n, source = entry
        display_name = resolve_text(name, name_i18n)

        # 新两阶段协议优先：只下载封面（及按需剧照），避免多余图片 IO。
        if callable(getattr(source, "fetch_metadata", None)):
            candidate = cls._load_draft(
                plugin_id, name, name_i18n, source, movie_number
            )
            draft = candidate.draft
            paths: set[Path] = set()
            try:
                if (
                    not draft.title
                    or draft.release_date is None
                    or draft.duration_minutes is None
                    or draft.cover_image is None
                ):
                    raise ValueError("插件返回的元数据缺少必填字段")
                request_dir = cls._plugin_tmp_root(plugin_id) / uuid4().hex
                cover_path, _warning = cls._download_validated_cover(
                    plugin_id=plugin_id,
                    source=source,
                    movie_number=movie_number,
                    image_ref=draft.cover_image,
                    request_dir=request_dir,
                    strict=True,
                )
                assert cover_path is not None
                paths.add(cover_path)

                valid_plot_paths: list[str] = []
                if include_plots and draft.plot_images:
                    downloaded_plots, _failed = cls._download_validated_plots(
                        plugin_id=plugin_id,
                        source=source,
                        movie_number=movie_number,
                        plot_refs=draft.plot_images,
                        request_dir=request_dir,
                    )
                    paths.update(downloaded_plots)
                    valid_plot_paths = [str(path) for path in downloaded_plots]

                detail = PluginMovieMetadata(
                    movie_number=draft.movie_number,
                    title=draft.title,
                    release_date=draft.release_date,
                    duration_minutes=draft.duration_minutes,
                    cover_image_path=str(cover_path),
                    summary=draft.summary,
                    maker_name=draft.maker_name,
                    director_name=draft.director_name,
                    series_name=draft.series_name,
                    actors=list(draft.actors),
                    tags=list(draft.tags),
                    plot_image_paths=valid_plot_paths,
                    source_url=draft.source_url,
                    source_id=draft.source_id,
                )
            except MetadataNotFoundError:
                cls._cleanup_delivery(paths)
                raise
            except Exception as exc:
                cls._cleanup_delivery(paths)
                logger.warning(
                    "元数据插件失败 plugin={} movie_number={} detail={}",
                    plugin_id,
                    movie_number,
                    exc,
                )
                raise cls._wrap_source_error(plugin_id, display_name, exc) from exc
            return detail, candidate.source_meta, paths

        # 旧协议（Host API 18）兼容路径。
        paths = set()
        try:
            detail, ordered_paths = cls._fetch_legacy_delivery(
                plugin_id=plugin_id,
                source=source,
                movie_number=movie_number,
                owned_paths=paths,
                verify_number=True,
            )
            cover_path = ordered_paths[0]
            cover_issue = cls._validate_image_file(cover_path)
            if cover_issue is not None:
                raise ValueError(f"封面图片无效: {cover_issue}")
            valid_plot_raws: list[str] = []
            invalid_plot_paths: set[Path] = set()
            for raw_plot, plot_path in zip(
                detail.plot_image_paths, ordered_paths[1:], strict=True
            ):
                plot_issue = cls._validate_image_file(plot_path)
                if plot_issue is not None:
                    logger.warning(
                        "忽略无效剧照 plugin={} movie_number={} path={} reason={}",
                        plugin_id,
                        movie_number,
                        plot_path,
                        plot_issue,
                    )
                    invalid_plot_paths.add(plot_path)
                    continue
                valid_plot_raws.append(raw_plot)
            if invalid_plot_paths:
                removable = invalid_plot_paths - {cover_path}
                cls._cleanup_delivery(removable)
                paths.difference_update(removable)
                detail = detail.model_copy(
                    update={"plot_image_paths": valid_plot_raws}
                )
        except MetadataNotFoundError:
            cls._cleanup_delivery(paths)
            raise
        except Exception as exc:
            cls._cleanup_delivery(paths)
            logger.warning(
                "元数据插件失败 plugin={} movie_number={} detail={}",
                plugin_id,
                movie_number,
                exc,
            )
            raise cls._wrap_source_error(plugin_id, display_name, exc) from exc
        return (
            detail,
            {
                "plugin_id": plugin_id,
                "display_name": display_name,
                "source_id": detail.source_id,
                "source_url": detail.source_url,
            },
            paths,
        )

    @classmethod
    @contextmanager
    def fetch_plugin(
        cls,
        plugin_id: str,
        movie_number: str,
        *,
        include_plots: bool = True,
    ):
        """只调用指定插件，并在调用方消费完结果后清理插件交付文件。"""
        if include_plots:
            detail, source, paths = cls._load_plugin(plugin_id, movie_number)
        else:
            detail, source, paths = cls._load_plugin(
                plugin_id, movie_number, include_plots=False
            )
        try:
            yield detail, source
        finally:
            cls._cleanup_delivery(paths)

    @classmethod
    def fetch_plugin_manual(
        cls,
        plugin_id: str,
        movie_number: str,
        staging_dir: Path,
    ) -> ManualScrapeFetchResult:
        """手动刮削单个启用源：允许返回部分字段，跳过严格番号等值拦截，图片直接落至暂存目录。"""
        entry = _find_enabled_source(cls.enabled_plugin_sources(), plugin_id)
        if entry is None:
            raise MetadataSourceError(f"元数据插件未启用或未注册: {plugin_id}")
        _pid, name, name_i18n, source = entry
        display_name = resolve_text(name, name_i18n)
        staging_dir.mkdir(parents=True, exist_ok=True)
        resolved_staging = staging_dir.resolve()

        if callable(getattr(source, "fetch_metadata", None)):
            candidate = cls._load_draft(
                plugin_id,
                name,
                name_i18n,
                source,
                movie_number,
                verify_number=False,
            )
            draft = candidate.draft
            can_download = callable(getattr(source, "download_image", None))

            cover_file: str | None = None
            cover_warning: str | None = None
            if draft.cover_image is not None and can_download:
                downloaded_cover, cover_warning = cls._download_validated_cover(
                    plugin_id=plugin_id,
                    source=source,
                    movie_number=movie_number,
                    image_ref=draft.cover_image,
                    request_dir=resolved_staging,
                    strict=False,
                    cleanup_empty_dir=False,
                )
                if downloaded_cover is not None:
                    cover_file = downloaded_cover.relative_to(
                        resolved_staging
                    ).as_posix()

            plot_files: list[str] = []
            failed_plot_count = 0
            if draft.plot_images and can_download:
                downloaded_plots, failed_plot_count = cls._download_validated_plots(
                    plugin_id=plugin_id,
                    source=source,
                    movie_number=movie_number,
                    plot_refs=draft.plot_images,
                    request_dir=resolved_staging,
                    cleanup_empty_dir=False,
                )
                plot_files = [
                    path.relative_to(resolved_staging).as_posix()
                    for path in downloaded_plots
                ]

            return ManualScrapeFetchResult(
                draft=draft,
                source=candidate.source_meta,
                cover_file=cover_file,
                plot_files=tuple(plot_files),
                cover_image_warning=cover_warning,
                failed_plot_image_count=failed_plot_count,
            )

        # 旧协议（Host API 18）兼容路径：从插件交付目录复制有效图片到暂存目录并立即回收交付目录。
        paths: set[Path] = set()
        try:
            detail, ordered_paths = cls._fetch_legacy_delivery(
                plugin_id=plugin_id,
                source=source,
                movie_number=movie_number,
                owned_paths=paths,
                verify_number=False,
            )

            cover_src = ordered_paths[0]
            cover_file = None
            cover_warning = cls._validate_image_file(cover_src)
            if cover_warning is None:
                cover_name = f"cover{_image_suffix(cover_src.name)}"
                shutil.copyfile(cover_src, resolved_staging / cover_name)
                cover_file = cover_name

            plot_files = []
            failed_plot_count = 0
            for index, plot_src in enumerate(ordered_paths[1:], start=1):
                if cls._validate_image_file(plot_src) is not None:
                    failed_plot_count += 1
                    continue
                plot_name = f"plot-{index:02d}{_image_suffix(plot_src.name)}"
                shutil.copyfile(plot_src, resolved_staging / plot_name)
                plot_files.append(plot_name)

            return ManualScrapeFetchResult(
                draft=cls._draft_from_legacy_metadata(detail),
                source={
                    "plugin_id": plugin_id,
                    "display_name": display_name,
                    "source_id": detail.source_id,
                    "source_url": detail.source_url,
                },
                cover_file=cover_file,
                plot_files=tuple(plot_files),
                cover_image_warning=cover_warning,
                failed_plot_image_count=failed_plot_count,
            )
        except MetadataNotFoundError:
            raise
        except Exception as exc:
            logger.warning(
                "手动刮削元数据插件失败 plugin={} movie_number={} detail={}",
                plugin_id,
                movie_number,
                exc,
            )
            raise cls._wrap_source_error(plugin_id, display_name, exc) from exc
        finally:
            cls._cleanup_delivery(paths)

    @classmethod
    def test_plugin_metadata(
        cls,
        plugin_id: str,
        movie_number: str,
    ) -> dict[str, Any]:
        """测试单个元数据插件：新协议仅验证文本解析与封面下载，避免白下全套剧照。"""
        entry = _find_enabled_source(cls.enabled_plugin_sources(), plugin_id)
        if entry is None:
            raise MetadataSourceError(f"元数据插件未启用或未注册: {plugin_id}")
        _pid, name, name_i18n, source = entry
        if callable(getattr(source, "fetch_metadata", None)):
            candidate = cls._load_draft(
                plugin_id, name, name_i18n, source, movie_number
            )
            draft = candidate.draft
            paths: set[Path] = set()
            try:
                if (
                    not draft.title
                    or draft.release_date is None
                    or draft.duration_minutes is None
                    or draft.cover_image is None
                ):
                    raise ValueError("插件返回的元数据缺少必填字段")
                request_dir = cls._plugin_tmp_root(plugin_id) / uuid4().hex
                cover_path, _warning = cls._download_validated_cover(
                    plugin_id=plugin_id,
                    source=source,
                    movie_number=movie_number,
                    image_ref=draft.cover_image,
                    request_dir=request_dir,
                    strict=True,
                )
                assert cover_path is not None
                paths.add(cover_path)
                return {
                    "movie_number": draft.movie_number,
                    "title": draft.title,
                    "release_date": draft.release_date,
                    "duration_minutes": draft.duration_minutes,
                    "actor_count": len(draft.actors),
                    "tag_count": len(draft.tags),
                    "image_count": 1 + len(draft.plot_images),
                    "source_url": draft.source_url,
                }
            finally:
                cls._cleanup_delivery(paths)

        with cls.fetch_plugin(plugin_id, movie_number) as (detail, _source):
            return {
                "movie_number": detail.movie_number,
                "title": detail.title,
                "release_date": detail.release_date,
                "duration_minutes": detail.duration_minutes,
                "actor_count": len(detail.actors),
                "tag_count": len(detail.tags),
                "image_count": 1 + len(detail.plot_image_paths),
                "source_url": detail.source_url,
            }

    @classmethod
    def _effective_orders(
        cls,
        routed_sources: Sequence[tuple[str, str, dict[str, str], Any]],
        field_priorities: dict[MetadataFieldGroup, list[str]],
    ) -> dict[MetadataField, list[str]]:
        entry_by_id = {entry[0]: entry for entry in routed_sources}
        routed_ids = [entry[0] for entry in routed_sources]
        orders: dict[MetadataField, list[str]] = {}
        for field_name in _ORDERED_METADATA_FIELDS:
            group = METADATA_FIELD_TO_GROUP[field_name]
            preferred = [
                pid for pid in field_priorities.get(group, ()) if pid in entry_by_id
            ]
            combined = list(dict.fromkeys([*preferred, *routed_ids]))
            orders[field_name] = [
                pid
                for pid in combined
                if field_name in metadata_source_provided_fields(entry_by_id[pid][3])
            ]
        return orders

    @classmethod
    def _load_candidate(
        cls,
        entry: tuple[str, str, dict[str, str], Any],
        movie_number: str,
    ) -> _FetchedCandidate:
        plugin_id, name, name_i18n, source = entry
        if callable(getattr(source, "fetch_metadata", None)):
            return cls._load_draft(plugin_id, name, name_i18n, source, movie_number)
        detail, source_meta, paths = cls._load_plugin(plugin_id, movie_number)
        return _FetchedCandidate(
            plugin_id=plugin_id,
            display_name=str(
                source_meta.get("display_name") or resolve_text(name, name_i18n)
            ),
            source=source,
            source_meta=source_meta,
            draft=cls._draft_from_legacy_metadata(detail),
            preloaded_cover_path=Path(detail.cover_image_path).resolve(),
            preloaded_plot_paths=tuple(
                Path(raw).resolve() for raw in detail.plot_image_paths
            ),
            owned_paths=set(paths),
        )

    @classmethod
    def _fetch_wave(
        cls,
        entries: Sequence[tuple[str, str, dict[str, str], Any]],
        movie_number: str,
    ) -> tuple[list[_FetchedCandidate], list[MetadataSourceFailure]]:
        if not entries:
            return [], []
        if len(entries) == 1:
            try:
                return [cls._load_candidate(entries[0], movie_number)], []
            except MetadataNotFoundError:
                return [], []
            except MetadataSourceError as exc:
                return [], list(exc.failures)

        futures = [
            (entry, _METADATA_EXECUTOR.submit(cls._load_candidate, entry, movie_number))
            for entry in entries
        ]
        hits: list[_FetchedCandidate] = []
        failures: list[MetadataSourceFailure] = []
        for entry, future in futures:
            plugin_id, name, name_i18n, _source = entry
            display_name = resolve_text(name, name_i18n)
            try:
                hits.append(future.result(timeout=_SINGLE_SOURCE_TIMEOUT_SECONDS))
            except MetadataNotFoundError:
                continue
            except MetadataSourceError as exc:
                failures.extend(exc.failures)
            except FutureTimeoutError:
                logger.warning(
                    "元数据插件并发抓取超时 plugin={} movie_number={} timeout={}s",
                    plugin_id,
                    movie_number,
                    _SINGLE_SOURCE_TIMEOUT_SECONDS,
                )
                failures.append(
                    MetadataSourceFailure(
                        plugin_id=plugin_id,
                        source_name=display_name,
                        detail=f"请求超时 ({int(_SINGLE_SOURCE_TIMEOUT_SECONDS)}s)",
                    )
                )
            except Exception as exc:
                logger.warning(
                    "元数据插件并发抓取失败 plugin={} movie_number={} detail={}",
                    plugin_id,
                    movie_number,
                    exc,
                )
                failures.append(
                    MetadataSourceFailure(
                        plugin_id=plugin_id,
                        source_name=display_name,
                        detail=str(exc),
                    )
                )
        return hits, failures

    @staticmethod
    def _plan_next_wave(
        *,
        effective_orders: dict[MetadataField, list[str]],
        attempted: set[str],
        candidates: dict[str, _FetchedCandidate],
    ) -> list[str]:
        wave: list[str] = []
        seen: set[str] = set()
        for field_name in _ORDERED_METADATA_FIELDS:
            order = effective_orders[field_name]
            must_fill = field_name in _ALWAYS_SUPPLEMENT_FIELDS
            for pid in order:
                if pid in candidates:
                    if candidates[pid].has_field(field_name) or not must_fill:
                        break
                    # 必填字段或剧照在当前命中源中仍为空，继续向后找备胎源。
                    continue
                if pid in attempted:
                    # 已经尝试过且失败或未找到，跳过。
                    continue
                if pid not in seen:
                    seen.add(pid)
                    wave.append(pid)
                break
        return wave

    @classmethod
    def _download_candidate_cover(
        cls,
        candidate: _FetchedCandidate,
        *,
        movie_number: str,
        failures: list[MetadataSourceFailure],
    ) -> tuple[Path | None, Path | None]:
        if candidate.preloaded_cover_path is not None:
            return candidate.preloaded_cover_path, None
        cover_ref = candidate.draft.cover_image
        if cover_ref is None:
            return None, None
        request_dir = cls._plugin_tmp_root(candidate.plugin_id) / uuid4().hex
        try:
            downloaded, _warning = cls._download_validated_cover(
                plugin_id=candidate.plugin_id,
                source=candidate.source,
                movie_number=movie_number,
                image_ref=cover_ref,
                request_dir=request_dir,
                strict=True,
            )
            return downloaded, request_dir
        except Exception as exc:
            logger.warning(
                "元数据封面下载失败 plugin={} movie_number={} detail={}",
                candidate.plugin_id,
                movie_number,
                exc,
            )
            failures.append(
                MetadataSourceFailure(
                    plugin_id=candidate.plugin_id,
                    source_name=candidate.display_name,
                    detail=str(exc),
                )
            )
            return None, None

    @classmethod
    def _download_candidate_plots(
        cls,
        candidate: _FetchedCandidate,
        *,
        movie_number: str,
        reuse_dir: Path | None = None,
    ) -> list[Path]:
        if candidate.preloaded_plot_paths:
            return list(candidate.preloaded_plot_paths)
        if not candidate.draft.plot_images:
            return []
        request_dir = reuse_dir or (
            cls._plugin_tmp_root(candidate.plugin_id) / uuid4().hex
        )
        valid_paths, _failed = cls._download_validated_plots(
            plugin_id=candidate.plugin_id,
            source=candidate.source,
            movie_number=movie_number,
            plot_refs=candidate.draft.plot_images,
            request_dir=request_dir,
        )
        return valid_paths

    @classmethod
    def fetch_summary_only(
        cls,
        movie_number: str,
    ) -> tuple[str | None, str | None, tuple[MetadataSourceFailure, ...]]:
        """仅按番号路由向声明了 summary 的启用源抓取简介文本（零图片下载）。

        返回值 ``(summary, plugin_id, failures)``：
        - ``summary`` 非空：成功取得简介；
        - ``summary is None`` 且 ``failures`` 为空：全部适用源均未收录或无简介；
        - ``summary is None`` 且 ``failures`` 非空：存在请求/解析失败，调用方应重试而非标为未找到。
        """
        routed_sources = cls.routed_plugin_sources(movie_number)
        if not routed_sources:
            return None, None, ()
        field_priorities = metadata_source_settings_service.get_field_priorities()
        orders = cls._effective_orders(routed_sources, field_priorities)
        summary_ids = orders.get("summary", [])
        if not summary_ids:
            return None, None, ()

        entry_by_id = {entry[0]: entry for entry in routed_sources}
        failures: list[MetadataSourceFailure] = []
        for plugin_id in summary_ids:
            entry = entry_by_id[plugin_id]
            candidate: _FetchedCandidate | None = None
            try:
                candidate = cls._load_candidate(entry, movie_number)
            except MetadataNotFoundError:
                continue
            except MetadataSourceError as exc:
                failures.extend(exc.failures)
                continue
            try:
                summary_text = candidate.draft.summary.strip()
                if summary_text:
                    return summary_text, plugin_id, tuple(failures)
            finally:
                if candidate.owned_paths:
                    cls._cleanup_delivery(candidate.owned_paths)
        return None, None, tuple(failures)

    @classmethod
    @contextmanager
    def fetch(cls, movie_number: str):
        enabled_sources = cls.enabled_plugin_sources()
        if not enabled_sources:
            raise MetadataSourceError(translate("errors.metadata_source_unavailable"))

        routed_sources = cls.routed_plugin_sources(movie_number)
        if not routed_sources:
            raise MetadataNotFoundError("movie", movie_number)

        entry_by_id = {entry[0]: entry for entry in routed_sources}
        routed_ids = [entry[0] for entry in routed_sources]
        field_priorities = metadata_source_settings_service.get_field_priorities()
        effective_orders = cls._effective_orders(routed_sources, field_priorities)

        attempted: set[str] = set()
        candidates: dict[str, _FetchedCandidate] = {}
        failures: list[MetadataSourceFailure] = []
        all_owned_paths: set[Path] = set()

        def _fetch_ids(plugin_ids: Sequence[str]) -> None:
            pending_entries = [
                entry_by_id[pid] for pid in plugin_ids if pid not in attempted
            ]
            if not pending_entries:
                return
            for entry in pending_entries:
                attempted.add(entry[0])
            hits, wave_failures = cls._fetch_wave(pending_entries, movie_number)
            failures.extend(wave_failures)
            for candidate in hits:
                candidates[candidate.plugin_id] = candidate
                all_owned_paths.update(candidate.owned_paths)

        try:
            # 第一波最小覆盖集并发 + 后续按需补漏。
            while True:
                wave_ids = cls._plan_next_wave(
                    effective_orders=effective_orders,
                    attempted=attempted,
                    candidates=candidates,
                )
                if not wave_ids:
                    break
                _fetch_ids(wave_ids)

            if not candidates:
                if failures:
                    raise MetadataSourceError(
                        "; ".join(item.detail for item in failures),
                        failures=tuple(failures),
                    )
                raise MetadataNotFoundError("movie", movie_number)

            # 阶段 3：按需下载最终封面（首选源封面失效时直接切次优源引用，零二次爬页）。
            cover_path: Path | None = None
            cover_plugin_id: str | None = None
            cover_request_dir: Path | None = None

            def _try_resolve_cover() -> bool:
                nonlocal cover_path, cover_plugin_id, cover_request_dir
                for pid in effective_orders["cover_image"]:
                    cand = candidates.get(pid)
                    if cand is None or not cand.has_cover():
                        continue
                    resolved, req_dir = cls._download_candidate_cover(
                        cand, movie_number=movie_number, failures=failures
                    )
                    if resolved is not None:
                        all_owned_paths.add(resolved)
                        cover_path = resolved
                        cover_plugin_id = pid
                        cover_request_dir = req_dir
                        return True
                return False

            if not _try_resolve_cover():
                for pid in effective_orders["cover_image"]:
                    if pid in attempted:
                        continue
                    _fetch_ids([pid])
                    if pid in candidates and _try_resolve_cover():
                        break

            # 阶段 3：按需下载最终剧照（失败或全部占位图时切次优源）。
            plot_paths: list[Path] = []
            plot_plugin_id: str | None = None
            tried_plot_plugins: set[str] = set()

            def _try_resolve_plots() -> bool:
                nonlocal plot_paths, plot_plugin_id
                for pid in effective_orders["plot_images"]:
                    if pid in tried_plot_plugins:
                        continue
                    cand = candidates.get(pid)
                    if cand is None or not cand.has_plots():
                        continue
                    tried_plot_plugins.add(pid)
                    reuse_dir = cover_request_dir if pid == cover_plugin_id else None
                    downloaded = cls._download_candidate_plots(
                        cand, movie_number=movie_number, reuse_dir=reuse_dir
                    )
                    if downloaded:
                        all_owned_paths.update(downloaded)
                        plot_paths = downloaded
                        plot_plugin_id = pid
                        return True
                return False

            if not _try_resolve_plots():
                for pid in effective_orders["plot_images"]:
                    if pid in attempted:
                        continue
                    _fetch_ids([pid])
                    if pid in candidates and _try_resolve_plots():
                        break

            def _pick_scalar(field_name: MetadataField) -> tuple[Any, str | None]:
                for pid in effective_orders[field_name]:
                    cand = candidates.get(pid)
                    if cand is None:
                        continue
                    val = getattr(cand.draft, field_name)
                    if field_name == "summary":
                        if isinstance(val, str) and val.strip():
                            return val, pid
                    elif val is not None:
                        return val, pid
                return ("" if field_name == "summary" else None), None

            def _pick_list(field_name: MetadataField) -> tuple[list[Any], str | None]:
                for pid in effective_orders[field_name]:
                    cand = candidates.get(pid)
                    if cand is None:
                        continue
                    val = getattr(cand.draft, field_name)
                    if val:
                        return list(val), pid
                return [], None

            title, title_src = _pick_scalar("title")
            release_date, release_src = _pick_scalar("release_date")
            duration_minutes, duration_src = _pick_scalar("duration_minutes")
            summary, summary_src = _pick_scalar("summary")
            maker_name, maker_src = _pick_scalar("maker_name")
            director_name, director_src = _pick_scalar("director_name")
            series_name, series_src = _pick_scalar("series_name")
            actors, actors_src = _pick_list("actors")
            tags, tags_src = _pick_list("tags")

            missing_required: list[str] = []
            if not title:
                missing_required.append("title")
            if release_date is None:
                missing_required.append("release_date")
            if duration_minutes is None:
                missing_required.append("duration_minutes")
            if cover_path is None:
                missing_required.append("cover_image")

            if missing_required:
                if failures:
                    raise MetadataSourceError(
                        "; ".join(item.detail for item in failures),
                        failures=tuple(failures),
                    )
                raise MetadataSourceError(
                    f"合并后的元数据缺少必填字段: {', '.join(missing_required)}"
                )

            # 主源身份：优先采用 base 槽位（发行日/全局顺序）的首个命中源，保持扁平 dict 兼容。
            primary_pid = release_src or next(
                (pid for pid in routed_ids if pid in candidates),
                next(iter(candidates)),
            )
            primary_candidate = candidates[primary_pid]
            primary_source = dict(primary_candidate.source_meta)

            field_sources: dict[str, str] = {}
            for fname, fsrc in (
                ("title", title_src),
                ("release_date", release_src),
                ("duration_minutes", duration_src),
                ("cover_image", cover_plugin_id),
                ("summary", summary_src),
                ("maker_name", maker_src),
                ("director_name", director_src),
                ("series_name", series_src),
                ("actors", actors_src),
                ("tags", tags_src),
                ("plot_images", plot_plugin_id),
            ):
                if fsrc:
                    field_sources[fname] = fsrc

            merged_detail = PluginMovieMetadata(
                movie_number=primary_candidate.draft.movie_number,
                title=title,
                release_date=release_date,
                duration_minutes=duration_minutes,
                cover_image_path=str(cover_path),
                summary=summary or "",
                maker_name=maker_name,
                director_name=director_name,
                series_name=series_name,
                actors=[
                    actor
                    if isinstance(actor, PluginMetadataActor)
                    else PluginMetadataActor.model_validate(actor)
                    for actor in actors
                ],
                tags=tags,
                plot_image_paths=[str(p) for p in plot_paths],
                source_url=primary_candidate.draft.source_url,
                source_id=primary_candidate.draft.source_id,
            )

            adopted_paths: set[Path] = {cover_path, *plot_paths}
            unadopted_paths = all_owned_paths - adopted_paths
            if unadopted_paths:
                cls._cleanup_delivery(unadopted_paths)
                all_owned_paths.difference_update(unadopted_paths)

            if len(set(field_sources.values())) > 1:
                logger.info(
                    "元数据多源拼接完成 movie_number={} primary={} sources={}",
                    movie_number,
                    primary_pid,
                    field_sources,
                )

            yield MetadataFetchOutcome(
                detail=merged_detail,
                source=primary_source,
                source_errors=tuple(failures),
                field_sources=field_sources,
            )
        finally:
            cls._cleanup_delivery(all_owned_paths)


class MovieReviewsUnavailable(RuntimeError):
    pass


class MovieReviewSourceService:
    sources = ()

    @classmethod
    def register(cls, registrations):
        cls.sources = collect_extension_sources(
            registrations, REVIEWS_EXTENSION_KEY, validate_reviews_extension
        )

    @classmethod
    def enabled_sources(cls):
        return filter_enabled_sources(cls.sources, settings.plugins.enabled)

    @classmethod
    def bound_source(cls):
        plugin_id = settings.plugins.review_source
        if not plugin_id:
            return None
        entry = _find_enabled_source(cls.enabled_sources(), plugin_id)
        if entry is None:
            raise MovieReviewsUnavailable(f"绑定的评论来源不可用: {plugin_id}")
        return entry

    @classmethod
    def available_sources(cls):
        return cls.enabled_sources()

    @classmethod
    def fetch(
        cls,
        movie_number: str,
        *,
        page: int,
        page_size: int,
        sort: str,
    ) -> list[PluginMovieReview]:
        bound = cls.bound_source()
        if bound is None:
            return []
        plugin_id, name, name_i18n, source = bound
        display_name = resolve_text(name, name_i18n)
        try:
            result = source.fetch_reviews(movie_number, page, page_size, sort)
        except Exception as exc:
            logger.warning(
                "Movie review source failed plugin={} movie_number={} detail={}",
                plugin_id,
                movie_number,
                exc,
            )
            raise MovieReviewsUnavailable(
                f"{display_name}: {type(exc).__name__}"
            ) from exc
        if result is None:
            return []
        return [PluginMovieReview.model_validate(item) for item in result]


class MovieStatsSourceUnavailable(RuntimeError):
    pass


class MovieStatsSourceService:
    sources = ()

    @classmethod
    def register(cls, registrations):
        cls.sources = collect_extension_sources(
            registrations, STATS_SOURCE_EXTENSION_KEY, validate_stats_extension
        )

    @classmethod
    def enabled_sources(cls):
        return filter_enabled_sources(cls.sources, settings.plugins.enabled)

    @classmethod
    def _bound_entry(cls):
        plugin_id = settings.plugins.stats_source
        if not plugin_id:
            raise MovieStatsSourceUnavailable("未绑定互动数来源")
        entry = _find_enabled_source(cls.enabled_sources(), plugin_id)
        if entry is None:
            raise MovieStatsSourceUnavailable(f"绑定的互动数来源不可用: {plugin_id}")
        return entry

    @classmethod
    def bound_source(cls) -> tuple[str, PluginMovieStatsSource]:
        plugin_id, _name, _name_i18n, source = cls._bound_entry()
        return plugin_id, source

    @classmethod
    def describe_bound_source(cls) -> dict | None:
        try:
            plugin_id, name, name_i18n, source = cls._bound_entry()
        except MovieStatsSourceUnavailable:
            return None
        return {
            "plugin_id": plugin_id,
            "display_name": name,
            "display_name_i18n": name_i18n,
            "heat_version": source.heat_version,
            "fields": source.fields,
        }

    @classmethod
    def legacy_fields(cls) -> list[PluginMovieStatsField]:
        return [
            PluginMovieStatsField(
                key=key,
                value_type=value_type,
                label_i18n={
                    locale: translate(label_key, locale=locale)
                    for locale in SUPPORTED_LANGUAGES
                },
                max=max_value,
            )
            for key, value_type, label_key, max_value in _LEGACY_FIELD_SPECS
        ]
