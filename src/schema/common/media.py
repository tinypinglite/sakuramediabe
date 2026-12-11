from enum import Enum
from typing import Any

from pydantic import Field

from src.schema.common.base import SchemaModel
from src.schema.common.media_tags import MediaTagBriefResource


class MediaThumbnailGenerationState(str, Enum):
    # 由 Media 持久化：成功产物仍在 MediaThumbnail，状态用于列表筛选与详情/运维展示。
    PENDING = "pending"
    RETRY_WAIT = "retry_wait"
    TERMINAL = "terminal"
    SUCCEEDED = "succeeded"


class MediaSummaryResource(SchemaModel):
    media_id: int = Field(validation_alias="id")
    library_id: int | None = None
    library_name: str | None = None
    library_mode: str = "managed"
    provider_key: str | None = None
    file_name: str = ""
    resolution: str | None = None
    file_size_bytes: int = 0
    duration_seconds: int = 0
    video_info: dict[str, Any] | None = None
    valid: bool = True
    tags: list[MediaTagBriefResource] = Field(default_factory=list)
    is_media_tags_manually_managed: bool = False
