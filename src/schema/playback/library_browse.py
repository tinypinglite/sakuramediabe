"""外部扫描媒体库目录浏览、目录自定义元数据与未匹配池 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from src.schema.catalog.actors import ImageResource
from src.schema.common.base import SchemaModel, UniquePositiveIntList
from src.schema.common.pagination import PageResponse
from src.schema.videos.items import VideoCollectionRef


class LibraryFolderBreadcrumbResource(SchemaModel):
    name: str
    path: str


class LibraryFolderMetaResource(SchemaModel):
    folder_path: str
    display_name: str | None = None
    cover_media_id: int | None = None
    cover_image: ImageResource | None = None


class LibraryFolderMetaUpsertRequest(SchemaModel):
    folder_path: str = Field(min_length=1, max_length=2048)
    display_name: str | None = Field(default=None, max_length=255)
    cover_media_id: int | None = Field(default=None, gt=0)


class LibrarySubfolderCardResource(SchemaModel):
    name: str
    display_name: str | None = None
    path: str
    item_count: int = 0
    child_folder_count: int = 0
    total_duration_seconds: int = 0
    cover_image: ImageResource | None = None
    cover_media_id: int | None = None


class LibraryFolderMediaItemResource(SchemaModel):
    media_id: int
    kind: Literal["jav", "video", "unmatched"]
    movie_number: str | None = None
    video_item_id: int | None = None
    title: str
    file_name: str
    relative_path: str
    folder_path: str
    duration_seconds: int = 0
    file_size_bytes: int = 0
    resolution: str | None = None
    valid: bool = True
    match_status: Literal["matched", "unmatched", "ignored"] = "matched"
    match_error_reason: str | None = None
    parsed_movie_number: str | None = None
    cover_image: ImageResource | None = None
    thin_cover_image: ImageResource | None = None
    play_url: str | None = None
    play_provider_key: str | None = None
    collections: list[VideoCollectionRef] = Field(default_factory=list)
    created_at: datetime


class LibraryFolderBrowseResource(SchemaModel):
    library_id: int
    library_name: str
    library_mode: Literal["managed", "external_scan"]
    content_kind: Literal["jav", "video"] | None = None
    current_path: str
    breadcrumbs: list[LibraryFolderBreadcrumbResource] = Field(default_factory=list)
    folder_meta: LibraryFolderMetaResource | None = None
    total_descendant_items: int = 0
    direct_item_count: int = 0
    subfolders: list[LibrarySubfolderCardResource] = Field(default_factory=list)
    items: PageResponse[LibraryFolderMediaItemResource]


class UnmatchedMediaResource(SchemaModel):
    media_id: int
    library_id: int
    file_name: str
    relative_path: str
    folder_path: str
    file_size_bytes: int = 0
    duration_seconds: int = 0
    resolution: str | None = None
    valid: bool = True
    match_status: Literal["unmatched", "ignored"] = "unmatched"
    match_error_reason: str | None = None
    match_error_detail: str | None = None
    parsed_movie_number: str | None = None
    preview_image: ImageResource | None = None
    play_url: str | None = None
    play_provider_key: str | None = None
    playback_deliveries: list[Literal["proxy", "redirect"]] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class UnmatchedMetadataSearchRequest(SchemaModel):
    movie_number: str = Field(min_length=1, max_length=255)


class UnmatchedMediaMatchRequest(SchemaModel):
    candidate_id: str | None = Field(default=None, min_length=1, max_length=1024)
    movie_number: str | None = Field(default=None, min_length=1, max_length=255)


class UnmatchedMediaMatchResponse(SchemaModel):
    media_id: int
    movie_id: int
    movie_number: str


class UnmatchedCreateMovieRequest(SchemaModel):
    movie_number: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=1024)
    summary: str = Field(default="", max_length=20000)
    release_date: str | None = Field(default=None, max_length=32)
    maker_name: str | None = Field(default=None, max_length=255)
    director_name: str | None = Field(default=None, max_length=255)
    series_name: str | None = Field(default=None, max_length=255)
    actor_names: list[str] = Field(default_factory=list)
    tag_names: list[str] = Field(default_factory=list)
    use_preview_as_cover: bool = True


class UnmatchedRetryRequest(SchemaModel):
    media_ids: UniquePositiveIntList | None = None


class UnmatchedStatusUpdateRequest(SchemaModel):
    media_ids: UniquePositiveIntList = Field(min_length=1)
    match_status: Literal["ignored", "unmatched"]


class UnmatchedStatusUpdateResponse(SchemaModel):
    updated_count: int
