"""Requests and task results for moving managed media between libraries."""

from typing import Any, Literal

from pydantic import Field

from src.schema.common.base import (
    SchemaModel,
    StrictPositiveInt,
    UniquePositiveIntList,
)
from src.schema.common.batch import MAX_BATCH_ITEMS


class MediaStorageTransferSelectionRequest(SchemaModel):
    media_ids: UniquePositiveIntList = Field(min_length=1, max_length=MAX_BATCH_ITEMS)


class MediaStorageTransferCandidatesRequest(MediaStorageTransferSelectionRequest):
    pass


class MediaStorageTransferRequest(MediaStorageTransferSelectionRequest):
    target_library_id: StrictPositiveInt


class MediaStorageTransferLibraryResource(SchemaModel):
    id: int
    name: str


class MediaStorageTransferCandidatesResponse(SchemaModel):
    source_library: MediaStorageTransferLibraryResource
    targets: list[MediaStorageTransferLibraryResource] = Field(default_factory=list)


class MediaStorageTransferAcceptedResponse(SchemaModel):
    task_run_id: int
    task_key: str
    state: str


class MediaStorageTransferFileResource(SchemaModel):
    media_id: int
    file_name: str
    movie_number: str | None = None
    size_bytes: int = 0
    status: Literal[
        "pending",
        "transferred",
        "skipped",
        "failed",
        "cleanup_incomplete",
        "unexecuted",
    ] = "pending"
    reason_code: str | None = None
    # 目标端文件已确认并切换媒体归属；源文件是否清理成功需结合 status 判断。
    target_committed: bool = False


class MediaStorageTransferResult(SchemaModel):
    transferred_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    cleanup_incomplete_count: int = 0
    unexecuted_media_ids: list[int] = Field(default_factory=list)
    issues: list[dict[str, Any]] = Field(default_factory=list)
    files: list[MediaStorageTransferFileResource] = Field(default_factory=list)
    reason_code: str | None = None
