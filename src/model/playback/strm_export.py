import secrets
from typing import Literal

import peewee
from peewee import SQL

from src.model.base import BaseModel, JsonbField
from src.model.mixins import TimestampedMixin

STRM_EXPORT_NFO_NAMING_MOVIE = "movie_nfo"
STRM_EXPORT_NFO_NAMING_SAME_AS_STRM = "same_as_strm"
STRM_EXPORT_NFO_NAMING_BOTH = "both"

StrmExportNfoNaming = Literal["movie_nfo", "same_as_strm", "both"]

_VALID_STRM_EXPORT_NFO_NAMINGS = frozenset(
    {
        STRM_EXPORT_NFO_NAMING_MOVIE,
        STRM_EXPORT_NFO_NAMING_SAME_AS_STRM,
        STRM_EXPORT_NFO_NAMING_BOTH,
    }
)


def normalize_strm_export_nfo_naming(raw_value: str | None) -> StrmExportNfoNaming:
    """将数据库或外部传入的 NFO 命名方式规范为合法枚举，异常值回退默认 movie_nfo。"""
    if raw_value in _VALID_STRM_EXPORT_NFO_NAMINGS:
        return raw_value  # type: ignore[return-value]
    return STRM_EXPORT_NFO_NAMING_MOVIE


def generate_strm_signing_secret() -> str:
    """生成仅用于 STRM 只读代理端点的独立随机签名密钥。"""
    return secrets.token_urlsafe(32)


class StrmExportSettings(TimestampedMixin, BaseModel):
    """单账号系统的全局 STRM 导出与代理配置，全库只允许 id=1 一行。"""

    enabled = peewee.BooleanField(
        null=False,
        default=False,
        constraints=[SQL("DEFAULT FALSE")],
    )
    export_root_path = peewee.CharField(
        max_length=1024,
        null=False,
        default="",
        constraints=[SQL("DEFAULT ''")],
    )
    base_url = peewee.CharField(
        max_length=1024,
        null=False,
        default="",
        constraints=[SQL("DEFAULT ''")],
    )
    library_ids = JsonbField(
        null=False,
        default=list,
        constraints=[SQL("DEFAULT '[]'::jsonb")],
    )
    export_extrafanart = peewee.BooleanField(
        null=False,
        default=False,
        constraints=[SQL("DEFAULT FALSE")],
    )
    nfo_naming = peewee.CharField(
        max_length=32,
        null=False,
        default=STRM_EXPORT_NFO_NAMING_MOVIE,
        constraints=[SQL(f"DEFAULT '{STRM_EXPORT_NFO_NAMING_MOVIE}'")],
    )
    signing_secret = peewee.CharField(
        max_length=128,
        null=False,
        default=generate_strm_signing_secret,
    )
    secret_rotated_at = peewee.DateTimeField(null=True)

    class Meta:
        table_name = "strm_export_settings"
        constraints = [
            SQL(
                "CONSTRAINT strm_export_settings_singleton "
                "CHECK (id = 1)"
            )
        ]
