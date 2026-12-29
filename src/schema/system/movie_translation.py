"""内置影片翻译设置与单部翻译接口 schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from src.schema.common.base import SchemaModel

TranslationApiType = Literal["chat_completions", "responses"]
TranslationReasoningEffort = Literal["none", "low", "medium", "high", "max", "auto"]
TranslationTargetLanguage = Literal["zh-CN", "en"]
TranslationFieldStatus = Literal[
    "pending",
    "translated",
    "skipped",
    "failed",
    "exhausted",
]
SummaryBackfillStatus = Literal[
    "pending",
    "found",
    "not_found",
    "skipped",
    "failed",
    "exhausted",
]


class MovieTranslationSettingsResource(SchemaModel):
    enabled: bool = False
    has_api_key: bool = False
    base_url: str
    model: str
    api_type: TranslationApiType
    reasoning_effort: TranslationReasoningEffort
    timeout_seconds: float
    min_release_year: int | None = None
    target_language: TranslationTargetLanguage = "zh-CN"
    updated_at: datetime | None = None


class MovieTranslationSettingsUpdateRequest(SchemaModel):
    enabled: bool | None = None
    # None 表示保留现有密钥；空字符串表示清空；非空字符串表示更新。
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_type: TranslationApiType | None = None
    reasoning_effort: TranslationReasoningEffort | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)
    # 显式传 null 可关闭年份下限过滤。
    min_release_year: int | None = None
    target_language: TranslationTargetLanguage | None = None


class MovieTranslationTestRequest(SchemaModel):
    """可选草稿覆盖字段；未传字段回落到当前已保存配置。"""

    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_type: TranslationApiType | None = None
    reasoning_effort: TranslationReasoningEffort | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)
    target_language: TranslationTargetLanguage | None = None


class MovieTranslationTestResource(SchemaModel):
    ok: bool
    duration_ms: int
    sample_output: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class MovieTranslationResetResource(SchemaModel):
    reset_count: int = 0


class MovieTranslateRequest(SchemaModel):
    force: bool = True
    backfill_summary: bool = True


class MovieTranslateResultResource(SchemaModel):
    movie_number: str
    title: str
    summary: str
    title_translated: bool = False
    summary_translated: bool = False
    summary_backfilled: bool = False
    title_status: str
    summary_status: str
    error_message: str | None = None
