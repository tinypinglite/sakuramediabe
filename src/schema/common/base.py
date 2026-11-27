from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Literal, TypeVar

from playhouse.shortcuts import model_to_dict
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationInfo,
    field_serializer,
)
from pydantic_core import PydanticCustomError
from typing_extensions import Self

from src.common.runtime_time import serialize_runtime_local_value

TSchemaModel = TypeVar("TSchemaModel", bound="SchemaModel")


def _strip_str(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


def _require_non_blank(value: str, info: ValidationInfo) -> str:
    if not value:
        raise ValueError(f"{info.field_name} cannot be blank")
    return value


def _reject_bool_positive_int(value: object, info: ValidationInfo) -> object:
    if isinstance(value, bool):
        raise PydanticCustomError("positive_integer", f"{info.field_name} 必须为正整数")
    return value


def _reject_bool_in_int_list(value: object, info: ValidationInfo) -> object:
    if isinstance(value, (list, tuple)) and any(isinstance(item, bool) for item in value):
        raise ValueError(f"{info.field_name} 必须全部为正整数")
    return value


def _check_unique_positive_int_list(value: list[int], info: ValidationInfo) -> list[int]:
    if any(item <= 0 for item in value):
        raise ValueError(f"{info.field_name} 必须全部为正整数")
    if len(set(value)) != len(value):
        raise ValueError(f"{info.field_name} 不可重复")
    return value


def _normalize_non_blank_str_list(
    value: list[str],
    info: ValidationInfo,
    *,
    unique: bool = False,
) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = (item or "").strip()
        if not text:
            raise ValueError(f"{info.field_name} item cannot be blank")
        if unique and text in seen:
            raise ValueError(f"{info.field_name} 不可重复")
        seen.add(text)
        normalized.append(text)
    return normalized


def _normalize_unique_non_blank_str_list(
    value: list[str],
    info: ValidationInfo,
) -> list[str]:
    return _normalize_non_blank_str_list(value, info, unique=True)


StrippedStr = Annotated[str, BeforeValidator(_strip_str)]
NonBlankStr = Annotated[str, BeforeValidator(_strip_str), AfterValidator(_require_non_blank)]
StrictPositiveInt = Annotated[
    int,
    BeforeValidator(_reject_bool_positive_int),
    Field(gt=0),
]
UniquePositiveIntList = Annotated[
    list[int],
    BeforeValidator(_reject_bool_in_int_list),
    AfterValidator(_check_unique_positive_int_list),
]
NonBlankStrList = Annotated[list[str], AfterValidator(_normalize_non_blank_str_list)]
UniqueNonBlankStrList = Annotated[
    list[str],
    AfterValidator(_normalize_unique_non_blank_str_list),
]


class SchemaModel(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        from_attributes=True,
    )

    @field_serializer("*", when_used="json", check_fields=False)
    def serialize_runtime_datetime(self, value):
        return serialize_runtime_local_value(value)

    @classmethod
    def from_attributes_model(cls, obj) -> Self:
        return cls.model_validate(obj, from_attributes=True)

    @classmethod
    def from_peewee_model(
        cls,
        obj,
        *,
        recurse: bool = False,
        backrefs: bool = False,
        extra: dict | None = None,
    ) -> Self:
        payload = model_to_dict(obj, recurse=recurse, backrefs=backrefs)
        if extra:
            payload.update(extra)
        return cls.model_validate(payload)

    @classmethod
    def from_items(
        cls,
        iterable: Iterable,
        *,
        mode: Literal["attributes", "peewee_dict"] = "attributes",
        recurse: bool = False,
        backrefs: bool = False,
    ) -> list[Self]:
        if mode == "peewee_dict":
            return [
                cls.from_peewee_model(item, recurse=recurse, backrefs=backrefs)
                for item in iterable
            ]
        return [cls.from_attributes_model(item) for item in iterable]
