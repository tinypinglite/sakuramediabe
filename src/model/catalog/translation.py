"""影片翻译原文/状态附属表与翻译服务配置单例表。"""

import peewee
from peewee import SQL

from src.model.base import BaseModel
from src.model.catalog.movies import Movie
from src.model.mixins import TimestampedMixin

TRANSLATION_STATUS_PENDING = "pending"
TRANSLATION_STATUS_TRANSLATED = "translated"
TRANSLATION_STATUS_SKIPPED = "skipped"
TRANSLATION_STATUS_FAILED = "failed"
TRANSLATION_STATUS_EXHAUSTED = "exhausted"

BACKFILL_STATUS_PENDING = "pending"
BACKFILL_STATUS_FOUND = "found"
BACKFILL_STATUS_NOT_FOUND = "not_found"
BACKFILL_STATUS_SKIPPED = "skipped"
BACKFILL_STATUS_FAILED = "failed"
BACKFILL_STATUS_EXHAUSTED = "exhausted"

DEFAULT_TRANSLATION_BASE_URL = "https://api.deepseek.com"
DEFAULT_TRANSLATION_MODEL = "deepseek-flash"
DEFAULT_TRANSLATION_API_TYPE = "chat_completions"
DEFAULT_TRANSLATION_REASONING_EFFORT = "none"
DEFAULT_TRANSLATION_TIMEOUT_SECONDS = 60.0
DEFAULT_TRANSLATION_MIN_RELEASE_YEAR = 2015
DEFAULT_TRANSLATION_TARGET_LANGUAGE = "zh-CN"


class MovieTranslation(TimestampedMixin, BaseModel):
    """影片 1:1 翻译原文、翻译状态与存量补简介状态表（不改动 movie 主表列）。"""

    movie = peewee.ForeignKeyField(
        Movie,
        primary_key=True,
        backref="translation_record",
        on_delete="CASCADE",
        verbose_name="影片",
    )
    raw_title = peewee.TextField(null=False, default="", verbose_name="原始标题")
    raw_summary = peewee.TextField(null=False, default="", verbose_name="原始简介")
    title_status = peewee.CharField(
        max_length=16,
        null=False,
        default=TRANSLATION_STATUS_PENDING,
        verbose_name="标题翻译状态",
    )
    summary_status = peewee.CharField(
        max_length=16,
        null=False,
        default=TRANSLATION_STATUS_PENDING,
        verbose_name="简介翻译状态",
    )
    title_attempts = peewee.IntegerField(null=False, default=0, verbose_name="标题翻译重试次数")
    summary_attempts = peewee.IntegerField(null=False, default=0, verbose_name="简介翻译重试次数")
    title_error = peewee.TextField(null=False, default="", verbose_name="标题翻译最近错误")
    summary_error = peewee.TextField(null=False, default="", verbose_name="简介翻译最近错误")
    summary_backfill_status = peewee.CharField(
        max_length=16,
        null=False,
        default=BACKFILL_STATUS_PENDING,
        verbose_name="存量补简介状态",
    )
    summary_backfill_attempts = peewee.IntegerField(
        null=False, default=0, verbose_name="存量补简介重试次数"
    )
    summary_backfill_error = peewee.TextField(
        null=False, default="", verbose_name="存量补简介最近错误"
    )
    translated_at = peewee.DateTimeField(null=True, verbose_name="最近翻译完成时间")

    class Meta:
        table_name = "movie_translation"


MovieTranslation.add_index(
    peewee.ModelIndex(
        MovieTranslation,
        (MovieTranslation.movie,),
        name="movie_translation_pending_idx",
        where=MovieTranslation.title_status.in_(
            (TRANSLATION_STATUS_PENDING, TRANSLATION_STATUS_FAILED)
        )
        | MovieTranslation.summary_status.in_(
            (TRANSLATION_STATUS_PENDING, TRANSLATION_STATUS_FAILED)
        ),
    )
)

MovieTranslation.add_index(
    peewee.ModelIndex(
        MovieTranslation,
        (MovieTranslation.movie,),
        name="movie_translation_backfill_pending_idx",
        where=MovieTranslation.summary_backfill_status.in_(
            (BACKFILL_STATUS_PENDING, BACKFILL_STATUS_FAILED)
        ),
    )
)


class MovieTranslationSettings(TimestampedMixin, BaseModel):
    """内置影片标题与简介翻译服务单例配置表（id = 1）。"""

    enabled = peewee.BooleanField(null=False, default=False, verbose_name="启用翻译")
    api_key = peewee.CharField(max_length=512, null=False, default="", verbose_name="API 密钥")
    base_url = peewee.CharField(
        max_length=1024,
        null=False,
        default=DEFAULT_TRANSLATION_BASE_URL,
        verbose_name="翻译服务地址",
    )
    model = peewee.CharField(
        max_length=255,
        null=False,
        default=DEFAULT_TRANSLATION_MODEL,
        verbose_name="翻译模型",
    )
    api_type = peewee.CharField(
        max_length=32,
        null=False,
        default=DEFAULT_TRANSLATION_API_TYPE,
        verbose_name="API 类型",
    )
    reasoning_effort = peewee.CharField(
        max_length=16,
        null=False,
        default=DEFAULT_TRANSLATION_REASONING_EFFORT,
        verbose_name="思考强度",
    )
    timeout_seconds = peewee.FloatField(
        null=False,
        default=DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
        verbose_name="单次翻译超时秒数",
    )
    min_release_year = peewee.IntegerField(
        null=True,
        default=DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
        verbose_name="批处理最早发行年份",
    )
    target_language = peewee.CharField(
        max_length=16,
        null=False,
        default=DEFAULT_TRANSLATION_TARGET_LANGUAGE,
        constraints=[SQL(f"DEFAULT '{DEFAULT_TRANSLATION_TARGET_LANGUAGE}'")],
        verbose_name="翻译目标语言",
    )

    class Meta:
        table_name = "movie_translation_settings"
        constraints = [
            SQL("CONSTRAINT movie_translation_settings_singleton CHECK (id = 1)")
        ]
