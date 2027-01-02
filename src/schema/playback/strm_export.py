from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from src.model.playback.strm_export import (
    STRM_EXPORT_NFO_NAMING_MOVIE,
    StrmExportNfoNaming,
)
from src.schema.common.base import SchemaModel, _reject_bool_in_int_list
from src.schema.system.activity import TaskRunResource


class StrmExportSettingsResource(SchemaModel):
    enabled: bool
    export_root_path: str
    base_url: str
    library_ids: list[int] = Field(default_factory=list)
    export_extrafanart: bool
    nfo_naming: StrmExportNfoNaming = STRM_EXPORT_NFO_NAMING_MOVIE
    secret_rotated_at: datetime | None = None
    cron_expr: str
    last_task_run: TaskRunResource | None = None


class StrmExportSettingsUpdateRequest(SchemaModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        from_attributes=True,
    )

    enabled: bool | None = None
    export_root_path: str | None = Field(default=None, max_length=1024)
    base_url: str | None = Field(default=None, max_length=1024)
    library_ids: Annotated[list[int] | None, BeforeValidator(_reject_bool_in_int_list)] = None
    export_extrafanart: bool | None = None
    nfo_naming: StrmExportNfoNaming | None = None

    @field_validator("library_ids")
    @classmethod
    def _normalize_library_ids(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        if any(item <= 0 for item in value):
            raise ValueError("library_ids must all be positive integers")
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _reject_explicit_nulls(self):
        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


__all__ = [
    "StrmExportSettingsResource",
    "StrmExportSettingsUpdateRequest",
]
