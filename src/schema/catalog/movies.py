from datetime import date, datetime
from enum import Enum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from src.plugins.extensions.metadata import MetadataField
from src.schema.catalog.actors import ImageResource
from src.schema.common.base import NonBlankStr, NonBlankStrList, SchemaModel
from src.schema.common.batch import MAX_BATCH_ITEMS
from src.schema.common.media import MediaSummaryResource, MediaThumbnailGenerationState
from src.schema.common.playlists import PlaylistSummaryResource


class MovieListStatus(str, Enum):
    ALL = "all"
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"
    PLAYABLE = "playable"


class MovieWatchStatus(str, Enum):
    # 按影片聚合的观看状态：已看与在看的判定口径见 movie_watch_service。
    ALL = "all"
    UNWATCHED = "unwatched"
    WATCHING = "watching"
    WATCHED = "watched"


class MovieSubtitleStatus(str, Enum):
    # 按影片是否存在有效登记的外挂字幕筛选。
    ALL = "all"
    HAS_SUBTITLE = "has_subtitle"
    NO_SUBTITLE = "no_subtitle"


class MovieCollectionType(str, Enum):
    ALL = "all"
    SINGLE = "single"


class TagMatchMode(str, Enum):
    # 多个标签筛选时的组合关系：OR 命中任意一个，AND 须同时包含全部。
    OR = "or"
    AND = "and"


class MovieCollectionMarkType(str, Enum):
    COLLECTION = "collection"
    SINGLE = "single"


class MovieNumberSource(str, Enum):
    # 按番号来源筛选：ALL 不限制，REGULAR 排除 FC2，FC2 仅 FC2（番号以 FC2 开头）。
    ALL = "all"
    REGULAR = "regular"
    FC2 = "fc2"


class MovieActorCountBucket(str, Enum):
    # 出演人数档位（不区分性别，按关联演员总数统计）。
    ONE = "1"
    TWO = "2"
    THREE = "3"
    FOUR_PLUS = "4+"


class MovieActorSubscriptionStatus(str, Enum):
    # 按出演女优订阅状态过滤影片：SUBSCRIBED 至少 1 位已订阅，UNSUBSCRIBED 有演员且全员未订阅。
    ALL = "all"
    SUBSCRIBED = "subscribed"
    UNSUBSCRIBED = "unsubscribed"


class MovieReviewSort(str, Enum):
    RECENTLY = "recently"
    HOTLY = "hotly"


class MovieInteractionDistributionResource(SchemaModel):
    # p999 表示 P99.9；评分等小数值保留 float，计数保留 int。
    p999: int | float | None = None
    max: int | float | None = None


class MovieInteractionFilterOptionsResource(SchemaModel):
    movie_count: int
    heat: MovieInteractionDistributionResource
    heat_version: str | None = None


class MovieWatchProgressResource(SchemaModel):
    # 列表卡片用的影片级进度摘要：位置/时长取最近观看的媒体；
    # finished 为影片级口径（任一媒体看完即已看），与 watch_status 筛选一致。
    media_id: int
    position_seconds: int
    duration_seconds: int
    last_watched_at: datetime | None = None
    finished: bool = False


class MovieWatchStateRequest(SchemaModel):
    state: Literal["watched", "unwatched"]


class MovieWatchStateResource(SchemaModel):
    movie_number: str
    state: Literal["watched", "unwatched"]


class MovieListItemResource(SchemaModel):
    # 影片主键：番号是对外主标识，但统一 action 协议的 resource_ids 收的是整数 id，
    # 所以影片卡片一律带上它，详情页与各列表页都能直接发起资源任务操作。
    id: int
    metadata_source: dict[str, str | None] | None = None
    movie_number: str
    title: str
    series_id: int | None = None
    series_name: str | None = None
    cover_image: ImageResource | None = None
    thin_cover_image: ImageResource | None = None
    release_date: str | None = None
    duration_minutes: int
    interaction_stats: dict[str, int | float] | None = None
    stats_source: str | None = None
    stats_updated_at: datetime | None = None
    heat: int = 0
    is_collection: bool
    is_subscribed: bool
    is_blacklisted: bool = False
    can_play: bool = False
    media_count: int = 0
    media_items: list[MediaSummaryResource] = Field(default_factory=list)
    actor_names: list[str] = Field(default_factory=list)
    # 影片级观看进度摘要；列表服务挂载，未挂载时为 None。
    watch_progress: MovieWatchProgressResource | None = None

    @field_validator("release_date", mode="before")
    @classmethod
    def serialize_release_date(cls, value):
        if value is None or value == "":
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return value


class MovieListItemWithRatingResource(MovieListItemResource):
    # 个人评分总分（1-5）；未评分保持 None，前端据此显示评分角标。
    my_score: float | None = None
    # 维度 id -> 分值；仅已评分列表（rated=true）填充，供紧凑列表展示维度摘要。
    my_rating_values: dict[str, int] = Field(default_factory=dict)


class SimilarMovieListItemResource(MovieListItemResource):
    similarity_score: float = 0.0


class MovieActorResource(SchemaModel):
    id: int
    name: str
    alias_name: str = Field()
    display_name: str
    gender: int
    is_subscribed: bool = Field()
    profile_image: ImageResource | None = None


class TagResource(SchemaModel):
    tag_id: int
    name: str


class TagListItemResource(SchemaModel):
    tag_id: int = Field(validation_alias="id")
    name: str
    movie_count: int = 0


class MovieMakerOptionResource(SchemaModel):
    name: str
    movie_count: int = 0


class MovieSeriesOptionResource(SchemaModel):
    series_id: int
    name: str
    movie_count: int = 0


class MovieMediaProgressResource(SchemaModel):
    last_position_seconds: int
    last_watched_at: datetime | None = None
    # 单条媒体是否看完；影片级已看 = 任一媒体 finished。
    finished: bool = False


class MovieMediaPointResource(SchemaModel):
    point_id: int
    # 孤儿时刻（来源媒体已删除且尚未被认领）为 None。
    media_id: int | None = None
    thumbnail_id: int | None
    offset_seconds: int
    image: ImageResource


class MovieMediaResource(MediaSummaryResource):
    play_url: str
    playback_deliveries: list[Literal["proxy", "redirect"]]
    thumbnail_generation_state: MediaThumbnailGenerationState = (
        MediaThumbnailGenerationState.PENDING
    )
    release_title: str | None = None
    release_description: str | None = None
    source_indexer: str | None = None
    info_hash: str | None = None
    download_task_id: int | None = None
    progress: MovieMediaProgressResource | None = None
    points: list[MovieMediaPointResource] = Field(default_factory=list)


class MovieMergePlaybackCandidateResource(SchemaModel):
    library_id: int
    library_name: str
    provider_key: str
    segment_count: int


class MovieMergedPlaybackResource(SchemaModel):
    play_url: str


class MovieRankingResource(SchemaModel):
    # 影片上榜记录；同一榜单的每个周期（日/周/月榜、TOP250 年份等）各占一条。
    source_key: str
    source_name: str
    board_key: str
    board_name: str
    period: str
    rank: int


class MovieDetailResource(MovieListItemResource):
    actors: list[MovieActorResource]
    # 演员表被人工编辑后为 True：元数据刷新不会再覆盖演员关联，直到用户恢复自动管理。
    is_actors_manually_managed: bool = False
    tags: list[TagResource]
    summary: str
    maker_name: str | None = None
    director_name: str | None = None
    plot_images: list[ImageResource] = Field(default_factory=list)
    media_items: list[MovieMediaResource] = Field(default_factory=list)
    # 影片级时刻：各媒体时刻 + 孤儿时刻，前端按它整体展示。
    points: list[MovieMediaPointResource] = Field(default_factory=list)
    merge_playback_candidates: list[MovieMergePlaybackCandidateResource] = Field(
        default_factory=list
    )
    playlists: list[PlaylistSummaryResource] = Field(default_factory=list)
    favorite_playlist_id: int | None = None
    rankings: list[MovieRankingResource] = Field(default_factory=list)


class MovieReviewResource(SchemaModel):
    id: int = 0
    score: int = 0
    content: str = ""
    created_at: datetime | None = None
    username: str = ""
    like_count: int = 0
    watch_count: int = 0


class MovieNumberParseRequest(SchemaModel):
    query: NonBlankStr


class MovieNumberParseResponse(SchemaModel):
    query: str
    parsed: bool
    movie_number: str | None = None
    reason: str | None = None


class MovieMetadataImportRequest(SchemaModel):
    movie_number: NonBlankStr


class MovieManualScrapeSourceResource(SchemaModel):
    plugin_id: str
    display_name: str
    matches_movie_number: bool
    supported_number_kinds: list[str] | None = None
    supported_prefixes: list[str] = Field(default_factory=list)
    excluded_prefixes: list[str] = Field(default_factory=list)
    provided_fields: list[MetadataField] = Field(default_factory=list)


class MovieManualScrapePreviewRequest(SchemaModel):
    plugin_id: NonBlankStr
    query_movie_number: str | None = Field(default=None, max_length=255)

    @field_validator("query_movie_number", mode="before")
    @classmethod
    def clean_query_movie_number(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class MovieManualScrapeActorResource(SchemaModel):
    name: str
    alias_names: list[str] = Field(default_factory=list)
    gender: int = 0


class MovieManualScrapePreviewResource(SchemaModel):
    preview_id: str
    expires_at: datetime
    movie_number: str
    queried_movie_number: str
    source: dict[str, str | None]
    available_fields: list[MetadataField] = Field(default_factory=list)
    title: str | None = None
    summary: str = ""
    release_date: str | None = None
    duration_minutes: int | None = None
    maker_name: str | None = None
    director_name: str | None = None
    series_name: str | None = None
    actors: list[MovieManualScrapeActorResource] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    cover_image_url: str | None = None
    plot_image_urls: list[str] = Field(default_factory=list)
    cover_image_warning: str | None = None
    failed_plot_image_count: int = 0


class MovieManualScrapeApplyRequest(SchemaModel):
    preview_id: NonBlankStr
    fields: list[MetadataField] = Field(min_length=1)

    @field_validator("fields")
    @classmethod
    def deduplicate_fields(cls, value: list[MetadataField]) -> list[MetadataField]:
        return list(dict.fromkeys(value))


class MovieSeriesListRequest(SchemaModel):
    series_id: int = Field(ge=1)
    sort: str | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=100)


class MovieCollectionMarkRequest(SchemaModel):
    movie_numbers: NonBlankStrList = Field(min_length=1, max_length=MAX_BATCH_ITEMS)
    collection_type: MovieCollectionMarkType


class MovieCollectionMarkResponse(SchemaModel):
    requested_count: int
    updated_count: int


class MovieCollectionStatusResource(SchemaModel):
    movie_number: str
    is_collection: bool


MAX_COLLECTION_RULE_ITEMS = 500


class MovieCollectionRuleSettingsResource(SchemaModel):
    duration_threshold_minutes: int | None = None
    number_prefixes: list[str] = Field(default_factory=list)
    number_suffixes: list[str] = Field(default_factory=list)
    tag_names: list[str] = Field(default_factory=list)


class MovieCollectionRuleSettingsUpdateResponse(MovieCollectionRuleSettingsResource):
    recalculation_queued: bool = False


class MovieCollectionRuleSettingsUpdateRequest(SchemaModel):
    duration_threshold_minutes: int | None = Field(default=None, ge=1, le=100000)
    number_prefixes: list[str] | None = Field(
        default=None, max_length=MAX_COLLECTION_RULE_ITEMS
    )
    number_suffixes: list[str] | None = Field(
        default=None, max_length=MAX_COLLECTION_RULE_ITEMS
    )
    tag_names: list[str] | None = Field(
        default=None, max_length=MAX_COLLECTION_RULE_ITEMS
    )

    @model_validator(mode="after")
    def _reject_null_lists(self) -> "MovieCollectionRuleSettingsUpdateRequest":
        for field_name in ("number_prefixes", "number_suffixes", "tag_names"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class MovieCollectionPrefixRequest(SchemaModel):
    prefix: str


class MovieCollectionPrefixPreviewResource(SchemaModel):
    prefix: str
    already_exists: bool
    matched_total: int
    will_mark_count: int
    already_collection_count: int
    skipped_owned_count: int


class MovieCollectionPrefixAddResource(SchemaModel):
    prefix: str
    updated_count: int
    updated_movie_numbers: list[str] = Field(default_factory=list)


class MovieSubscriptionBatchRequest(SchemaModel):
    movie_numbers: NonBlankStrList = Field(min_length=1, max_length=MAX_BATCH_ITEMS)


class MovieBlacklistBatchRequest(SchemaModel):
    movie_numbers: NonBlankStrList = Field(min_length=1, max_length=MAX_BATCH_ITEMS)


class MovieSubscriptionSkippedItem(SchemaModel):
    movie_number: str
    reason: str


class MovieSubscriptionBatchResponse(SchemaModel):
    requested_count: int
    updated_count: int
    skipped_count: int = 0
    skipped: list[MovieSubscriptionSkippedItem] = Field(default_factory=list)
