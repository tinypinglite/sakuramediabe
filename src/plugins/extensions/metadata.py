"""按番号交付影片元数据；支持番号路由、字段能力声明、两阶段图片按需下载与演员影片列表。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.common.movie_numbers import (
    MOVIE_NUMBER_KINDS,
    MovieNumberKind,
    classify_movie_number,
    normalize_movie_number,
)
from src.plugins.contracts import PluginExtension

METADATA_SOURCE_EXTENSION_KEY = "catalog.metadata_source"
METADATA_SOURCE_HOST_API_VERSION = 18
METADATA_SOURCE_V2_HOST_API_VERSION = 20

MetadataField = Literal[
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
]

ALL_METADATA_FIELDS: frozenset[MetadataField] = frozenset(
    {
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
    }
)

MetadataFieldGroup = Literal[
    "base",
    "title",
    "summary",
    "images",
    "actors",
    "tags",
]

METADATA_FIELD_GROUPS: tuple[MetadataFieldGroup, ...] = (
    "base",
    "title",
    "summary",
    "images",
    "actors",
    "tags",
)

METADATA_GROUP_FIELDS: dict[MetadataFieldGroup, tuple[MetadataField, ...]] = {
    "base": (
        "release_date",
        "duration_minutes",
        "maker_name",
        "director_name",
        "series_name",
    ),
    "title": ("title",),
    "summary": ("summary",),
    "images": ("cover_image", "plot_images"),
    "actors": ("actors",),
    "tags": ("tags",),
}

METADATA_FIELD_TO_GROUP: dict[MetadataField, MetadataFieldGroup] = {
    field: group
    for group, fields in METADATA_GROUP_FIELDS.items()
    for field in fields
}

_IMAGE_FIELDS: frozenset[MetadataField] = frozenset({"cover_image", "plot_images"})


def _parse_iso_date(value: Any) -> date:
    if isinstance(value, str):
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    elif type(value) is date:
        return value
    raise ValueError("release_date 必须是 YYYY-MM-DD 日期")


def _clean_tag_list(value: list[str]) -> list[str]:
    return list(dict.fromkeys(tag.strip() for tag in value if tag.strip()))


def _clean_optional_text(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class PluginMetadataActor(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    name: str = Field(min_length=1)
    alias_names: list[str] = Field(default_factory=list)
    # 0 未知、1 女、2 男；插件不知道时保持未知，宿主不猜测。
    gender: int = Field(default=0, ge=0, le=2, strict=True)


class PluginImageRef(BaseModel):
    """阶段 1 返回的图片引用；由插件在阶段 3 自行下载，宿主不直接请求外部 URL。"""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    url: str = Field(min_length=1, max_length=2048)
    referer: str | None = Field(default=None, max_length=2048)
    # 可选插件私有提示（如原图推导线索或候选标记），宿主原样回传给 download_image。
    hint: str | None = Field(default=None, max_length=512)

    @field_validator("referer", "hint", mode="before")
    @classmethod
    def _empty_optional(cls, value: Any) -> Any:
        return _clean_optional_text(value)


class PluginMovieMetadata(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    movie_number: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1)
    release_date: date
    duration_minutes: int = Field(gt=0, strict=True)
    cover_image_path: str = Field(min_length=1)
    summary: str = ""
    maker_name: str | None = Field(default=None, max_length=255)
    director_name: str | None = Field(default=None, max_length=255)
    series_name: str | None = Field(default=None, max_length=255)
    actors: list[PluginMetadataActor] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    plot_image_paths: list[str] = Field(default_factory=list)
    source_url: str | None = None
    source_id: str | None = None

    @field_validator("release_date", mode="before")
    @classmethod
    def validate_date(cls, value: Any) -> date:
        return _parse_iso_date(value)

    @field_validator("actors", "tags", "plot_image_paths", mode="before")
    @classmethod
    def empty_lists(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("summary", mode="before")
    @classmethod
    def empty_summary(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, value: list[str]) -> list[str]:
        return _clean_tag_list(value)


class PluginMovieMetadataDraft(BaseModel):
    """两阶段抓取阶段 1 的纯文本与图片引用草稿；所有内容字段均可缺省。"""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    movie_number: str = Field(min_length=1, max_length=255)
    title: str | None = Field(default=None, min_length=1)
    release_date: date | None = None
    duration_minutes: int | None = Field(default=None, gt=0, strict=True)
    cover_image: PluginImageRef | None = None
    summary: str = ""
    maker_name: str | None = Field(default=None, max_length=255)
    director_name: str | None = Field(default=None, max_length=255)
    series_name: str | None = Field(default=None, max_length=255)
    actors: list[PluginMetadataActor] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    plot_images: list[PluginImageRef] = Field(default_factory=list)
    source_url: str | None = None
    source_id: str | None = None

    @field_validator(
        "title",
        "maker_name",
        "director_name",
        "series_name",
        "source_url",
        "source_id",
        mode="before",
    )
    @classmethod
    def _empty_optional_text(cls, value: Any) -> Any:
        return _clean_optional_text(value)

    @field_validator("release_date", mode="before")
    @classmethod
    def _validate_optional_date(cls, value: Any) -> date | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return _parse_iso_date(value)

    @field_validator("actors", "tags", "plot_images", mode="before")
    @classmethod
    def _empty_lists(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("summary", mode="before")
    @classmethod
    def _empty_summary(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, value: list[str]) -> list[str]:
        return _clean_tag_list(value)


class PluginActorRef(BaseModel):
    """宿主传给插件的最小演员身份；外部来源 ID 由插件自行缓存。"""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    actor_id: int = Field(gt=0, strict=True)
    name: str = Field(min_length=1, max_length=255)
    alias_names: list[str] = Field(default_factory=list)
    # 0 未知、1 女、2 男；插件可按来源能力决定是否处理。
    gender: int = Field(default=0, ge=0, le=2, strict=True)

    @field_validator("alias_names", mode="before")
    @classmethod
    def empty_alias_names(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("alias_names")
    @classmethod
    def clean_alias_names(cls, value: list[str]) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for name in value:
            normalized = (name or "").strip()
            key = normalized.casefold()
            if not normalized or key in seen:
                continue
            seen.add(key)
            names.append(normalized)
        return names


class PluginActorMovieQuery(BaseModel):
    """演员影片列表的一页请求；游标只在本次同步内有效。"""

    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    actor: PluginActorRef
    cursor: str | None = Field(default=None, max_length=512)
    # incremental 由插件自行决定增量范围；full 表示宿主显式要求全量。
    mode: Literal["incremental", "full"] = "incremental"

    @field_validator("cursor", mode="before")
    @classmethod
    def empty_cursor(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value


class PluginActorMoviePage(BaseModel):
    """演员影片列表的一页番号结果。"""

    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    movie_numbers: list[str] = Field(default_factory=list, max_length=500)
    next_cursor: str | None = Field(default=None, max_length=512)

    @field_validator("next_cursor", mode="before")
    @classmethod
    def empty_next_cursor(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("movie_numbers", mode="before")
    @classmethod
    def empty_movie_numbers(cls, value: Any) -> Any:
        return [] if value is None else value

    @field_validator("movie_numbers")
    @classmethod
    def clean_movie_numbers(cls, value: list[str]) -> list[str]:
        numbers: list[str] = []
        seen: set[str] = set()
        for number in value:
            normalized = (number or "").strip()
            if not normalized:
                continue
            if len(normalized) > 255:
                raise ValueError("movie_number 长度不能超过 255")
            key = normalized.casefold()
            if key in seen:
                continue
            seen.add(key)
            numbers.append(normalized)
        return numbers


def _normalize_prefixes(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raise TypeError("番号前缀集合必须是字符串序列")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise TypeError("番号前缀必须是字符串")
        prefix = item.strip().upper()
        if not prefix or prefix in seen:
            continue
        seen.add(prefix)
        normalized.append(prefix)
    return tuple(normalized)


class PluginMetadataSource(BaseModel):
    """按番号交付影片元数据，支持番号路由、字段能力声明、两阶段抓取与演员影片列表。

    - 旧协议（Host API 18）：仅提供 ``fetch_movie``；
    - 新协议（Host API 20）：提供 ``fetch_metadata`` + ``download_image``，可与 ``fetch_movie`` 共存。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    fetch_movie: Callable[[str], PluginMovieMetadata | None] | None = None
    fetch_metadata: Callable[[str], PluginMovieMetadataDraft | None] | None = None
    # 参数 (image_ref, target_path)：插件下载并写入 target_path（或其同目录文件），返回实际文件路径。
    download_image: Callable[[PluginImageRef, Path], Path] | None = None
    # None 表示插件不支持该能力；回调返回 None 表示无法识别演员。
    fetch_actor_movies: (
        Callable[[PluginActorMovieQuery], PluginActorMoviePage | None] | None
    ) = None

    # 番号路由声明；基于宿主 normalize_movie_number 与 classify_movie_number 判定。
    supported_number_kinds: tuple[MovieNumberKind, ...] | None = None
    supported_prefixes: tuple[str, ...] = ()
    excluded_prefixes: tuple[str, ...] = ()

    # 字段能力声明；未声明的旧插件默认视为全字段。
    provided_fields: frozenset[MetadataField] = ALL_METADATA_FIELDS

    @field_validator("supported_number_kinds", mode="before")
    @classmethod
    def _clean_supported_kinds(cls, value: Any) -> tuple[MovieNumberKind, ...] | None:
        if value is None:
            return None
        if isinstance(value, str):
            raise TypeError("supported_number_kinds 必须是番号类别序列")
        result: list[MovieNumberKind] = []
        seen: set[str] = set()
        for item in value:
            if item not in MOVIE_NUMBER_KINDS:
                raise ValueError(f"不支持的番号类别: {item!r}")
            if item not in seen:
                seen.add(item)
                result.append(item)
        if not result:
            raise ValueError("supported_number_kinds 不能为空；不限制请传 None")
        return tuple(result)

    @field_validator("supported_prefixes", "excluded_prefixes", mode="before")
    @classmethod
    def _clean_prefixes(cls, value: Any) -> tuple[str, ...]:
        return _normalize_prefixes(value)

    @field_validator("provided_fields", mode="before")
    @classmethod
    def _clean_provided_fields(cls, value: Any) -> frozenset[MetadataField]:
        if value is None:
            return ALL_METADATA_FIELDS
        if isinstance(value, str):
            raise TypeError("provided_fields 必须是字段名集合")
        items = frozenset(value)
        if not items:
            raise ValueError("provided_fields 不能为空")
        invalid = items - ALL_METADATA_FIELDS
        if invalid:
            raise ValueError(f"未知的元数据字段声明: {sorted(invalid)}")
        return items

    @model_validator(mode="after")
    def _validate_callbacks(self) -> PluginMetadataSource:
        if self.fetch_movie is None and self.fetch_metadata is None:
            raise ValueError("必须至少提供 fetch_movie 或 fetch_metadata 回调之一")
        if (
            self.fetch_metadata is not None
            and (_IMAGE_FIELDS & self.provided_fields)
            and self.download_image is None
        ):
            raise ValueError(
                "提供 fetch_metadata 且声明图片字段时必须同时提供 download_image 回调"
            )
        return self


def metadata_source_provided_fields(source: Any) -> frozenset[MetadataField]:
    """读取元数据源声明的字段集合；兼容未声明该属性的旧对象或测试替身。"""
    declared = getattr(source, "provided_fields", None)
    if declared is None:
        return ALL_METADATA_FIELDS
    return frozenset(declared) & ALL_METADATA_FIELDS


def metadata_source_supports_group(source: Any, group: MetadataFieldGroup) -> bool:
    return bool(
        metadata_source_provided_fields(source) & set(METADATA_GROUP_FIELDS[group])
    )


def metadata_source_matches_number(source: Any, movie_number: str) -> bool:
    """判断元数据源是否适用于给定番号（基于宿主归一化与分类结果）。"""
    normalized = normalize_movie_number(movie_number)
    if not normalized:
        return False
    excluded_prefixes = getattr(source, "excluded_prefixes", ()) or ()
    if any(normalized.startswith(prefix) for prefix in excluded_prefixes):
        return False
    supported_kinds = getattr(source, "supported_number_kinds", None)
    if (
        supported_kinds is not None
        and classify_movie_number(normalized) not in supported_kinds
    ):
        return False
    supported_prefixes = getattr(source, "supported_prefixes", ()) or ()
    return not (
        supported_prefixes
        and not any(normalized.startswith(prefix) for prefix in supported_prefixes)
    )


def validate_metadata_extension(
    *, plugin_id: str, extension: PluginExtension
) -> PluginMetadataSource:
    return PluginMetadataSource.model_validate(extension.data)
