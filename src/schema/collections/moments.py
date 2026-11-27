from datetime import datetime

from pydantic import Field

from src.schema.catalog.actors import ImageResource
from src.schema.common.base import NonBlankStr, SchemaModel
from src.schema.common.batch import MAX_BATCH_ITEMS
from src.schema.playback.media import MediaPointListItemResource


class MomentCollectionCreateRequest(SchemaModel):
    name: NonBlankStr
    description: str = ""


class MomentCollectionUpdateRequest(SchemaModel):
    name: NonBlankStr | None = None
    description: str | None = None


class MomentCollectionResource(SchemaModel):
    id: int
    name: str
    description: str = ""
    point_count: int = 0
    cover_image: ImageResource | None = None
    created_at: datetime
    updated_at: datetime


class MomentCollectionPointItemResource(MediaPointListItemResource):
    position: int


class MomentCollectionSetPointsRequest(SchemaModel):
    point_ids: list[int] = Field(max_length=MAX_BATCH_ITEMS)


class MomentCollectionSummary(SchemaModel):
    id: int
    name: str
