"""目录域插件扩展来源注册表：元数据、影评与互动数。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from PIL import Image as PillowImage

from src.common import normalize_movie_number
from src.config.config import settings
from src.i18n import SUPPORTED_LANGUAGES, translate
from src.i18n.text import resolve_text
from src.metadata.errors import MetadataNotFoundError
from src.plugins.extensions import collect_extension_sources, filter_enabled_sources
from src.plugins.extensions.metadata import (
    METADATA_SOURCE_EXTENSION_KEY,
    PluginMovieMetadata,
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
from src.service.helpers import find_movie_by_number

LEGACY_STATS_SOURCE = "legacy:host"
LEGACY_HEAT_VERSION = "host:v6"

_LEGACY_FIELD_SPECS = (
    ("score", "float", "stats.fields.score", None),
    ("score_number", "int", "stats.fields.score_number", None),
    ("watched_count", "int", "stats.fields.watched_count", None),
    ("want_watch_count", "int", "stats.fields.want_watch_count", None),
    ("comment_count", "int", "stats.fields.comment_count", None),
)


def _find_enabled_source(sources, plugin_id: str):
    return next((entry for entry in sources if entry[0] == plugin_id), None)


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

    @classmethod
    def _load_plugin(cls, plugin_id: str, movie_number: str):
        entry = _find_enabled_source(cls.enabled_plugin_sources(), plugin_id)
        if entry is None:
            raise MetadataSourceError(f"元数据插件未启用或未注册: {plugin_id}")
        _plugin_id, name, name_i18n, source = entry
        display_name = resolve_text(name, name_i18n)
        paths: set[Path] = set()
        try:
            result = source.fetch_movie(movie_number)
            if result is None:
                raise MetadataNotFoundError("movie", movie_number)
            detail = PluginMovieMetadata.model_validate(result)
            plugin_dir = Path(settings.plugins.root_dir) / plugin_id
            root = plugin_dir / "data" / "metadata-tmp"
            root.resolve().relative_to(plugin_dir.resolve())
            paths.update(cls._delivery_paths(detail, root))
            if normalize_movie_number(detail.movie_number) != normalize_movie_number(
                movie_number
            ):
                raise ValueError("插件返回的番号与请求不匹配")
            for path in paths:
                with PillowImage.open(path) as image:
                    image.load()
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
            raise MetadataSourceError(
                f"{display_name}: {type(exc).__name__}: {exc}",
                failures=(
                    MetadataSourceFailure(
                        plugin_id=plugin_id,
                        source_name=display_name,
                        detail=str(exc),
                    ),
                ),
            ) from exc
        return detail, {
            "plugin_id": plugin_id,
            "display_name": display_name,
            "source_id": detail.source_id,
            "source_url": detail.source_url,
        }, paths

    @classmethod
    @contextmanager
    def fetch_plugin(cls, plugin_id: str, movie_number: str):
        """只调用指定插件，并在调用方消费完结果后清理插件交付文件。"""
        detail, source, paths = cls._load_plugin(plugin_id, movie_number)
        try:
            yield detail, source
        finally:
            cls._cleanup_delivery(paths)

    @classmethod
    @contextmanager
    def fetch(cls, movie_number: str):
        failures: list[MetadataSourceFailure] = []
        sources = cls.enabled_plugin_sources()
        if not sources:
            raise MetadataSourceError(translate("errors.metadata_source_unavailable"))
        for plugin_id, _name, _name_i18n, _source in sources:
            try:
                detail, source, paths = cls._load_plugin(plugin_id, movie_number)
            except MetadataNotFoundError:
                continue
            except MetadataSourceError as exc:
                failures.extend(exc.failures)
                continue
            try:
                yield MetadataFetchOutcome(
                    detail=detail,
                    source=source,
                    source_errors=tuple(failures),
                )
            finally:
                cls._cleanup_delivery(paths)
            return
        if failures:
            raise MetadataSourceError(
                "; ".join(item.detail for item in failures),
                failures=tuple(failures),
            )
        raise MetadataNotFoundError("movie", movie_number)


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
