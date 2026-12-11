"""元数据源字段优先配置单例表。"""

from peewee import SQL

from src.model.base import BaseModel, JsonbField
from src.model.mixins import TimestampedMixin


class MetadataSourceSettings(TimestampedMixin, BaseModel):
    """全局元数据源字段优先配置单例（id = 1），供 API 与 APS 实时共享。"""

    field_priorities = JsonbField(
        null=False,
        default=dict,
        constraints=[SQL("DEFAULT '{}'::jsonb")],
        verbose_name="字段优先源配置",
    )

    class Meta:
        table_name = "metadata_source_settings"
        constraints = [
            SQL("CONSTRAINT metadata_source_settings_singleton CHECK (id = 1)")
        ]
