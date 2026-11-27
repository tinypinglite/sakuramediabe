from datetime import datetime

from pydantic import Field

from src.schema.catalog.actors import ImageResource
from src.schema.common.base import NonBlankStr, SchemaModel
from src.schema.common.batch import MAX_BATCH_ITEMS
from src.schema.playback.clips import MediaClipResource


class ClipCollectionCreateRequest(SchemaModel):
    name: NonBlankStr
    description: str = ""


class ClipCollectionUpdateRequest(SchemaModel):
    name: NonBlankStr | None = None
    description: str | None = None


class ClipCollectionResource(SchemaModel):
    id: int
    name: str
    description: str = ""
    clip_count: int = 0
    # 合集封面取第一个片段的封面；空合集或来源缺失时为空。
    cover_image: ImageResource | None = None
    created_at: datetime
    updated_at: datetime


class ClipCollectionClipItemResource(MediaClipResource):
    position: int


class ClipCollectionSetClipsRequest(SchemaModel):
    # 幂等地把合集成员设置为这个有序列表，既覆盖重排也覆盖批量设置成员。
    clip_ids: list[int] = Field(max_length=MAX_BATCH_ITEMS)
