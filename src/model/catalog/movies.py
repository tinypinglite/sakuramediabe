import peewee
from peewee import SQL

from src.model.base import BaseModel, JsonbField
from src.model.catalog.actors import Actor
from src.model.catalog.images import Image
from src.model.catalog.tags import Tag
from src.model.mixins import TimestampedMixin

# 受保护字段白名单（v2-lite 字段主权）：插件可写字段的宿主固定名单。
# 开放文案、厂商/导演、合集判定与屏蔽状态；宿主刷新和人工修改均收敛走 gateway。
# 屏蔽写入还需校验订阅状态。后续每个可写字段必须由第一个
# 真实插件提出、补 MOVIE_FIELD_CODECS 类型校验、并收敛对应宿主写点后才加入。
# 白名单非空后，已持久化 Movie 的裸 save() 会被护栏拒绝。
PROTECTED_MOVIE_FIELDS: frozenset[str] = frozenset(
    {"title", "summary", "maker_name", "director_name", "is_collection", "is_blacklisted"}
)

# 图片引用不属于受保护字段（不进裸 save 护栏、不走字段 codec），但同样支持接管：
# field_owners 用这两个保留 key 记录图片 owner，值为 plugin:<id>（影片图片目前只有
# 插件显式写入口；host:manual 是保留值，与演员头像共用同一约定）。插件显式写图时
# 写入 owner，宿主自动刷新只在"没有图的格子"里补图。
MOVIE_IMAGE_FIELDS: frozenset[str] = frozenset({"cover_image", "plot_images"})
# 演员表是关系集合而非标量列；用户编辑后 field_owners 用这个保留 key 记为
# host:manual，元数据刷新看到标记就不再全量替换 movie_actor。
MOVIE_ACTOR_LIST_FIELD: str = "actors"
MOVIE_OWNER_TRACKED_FIELDS: frozenset[str] = PROTECTED_MOVIE_FIELDS | MOVIE_IMAGE_FIELDS

# 受保护字段 codec：字段名 -> 接受的值类型；开放写入前必须补上（v2-lite 文档约定）。
MOVIE_FIELD_CODECS: dict[str, type] = {
    "title": str,
    "summary": str,
    "maker_name": str,
    "director_name": str,
    "is_collection": bool,
    "is_blacklisted": bool,
}


class MovieSeries(TimestampedMixin, BaseModel):
    name = peewee.CharField(max_length=255, unique=True, index=True, verbose_name="系列名称")

    def save(self, *args, **kwargs):
        # 系列名称统一去除首尾空白，避免同一系列产生重复实体。
        self.name = (self.name or "").strip()
        return super().save(*args, **kwargs)

    class Meta:
        table_name = "movie_series"


class Movie(TimestampedMixin, BaseModel):
    COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING = 0
    COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED = 1
    COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS = 2

    metadata_source = JsonbField(null=True)
    movie_number = peewee.CharField(max_length=255, unique=True, index=True, verbose_name="番号")
    title = peewee.TextField(verbose_name="标题")
    release_date = peewee.DateTimeField(verbose_name="发布时间", index=True, null=True)
    duration_minutes = peewee.IntegerField(verbose_name="时长", default=0, index=True)
    cover_image = peewee.ForeignKeyField(
        Image,
        null=True,
        backref="movies_as_cover",
        on_delete="SET NULL",
        verbose_name="封面图片",
    )
    cover_image_search_index_status = peewee.IntegerField(
        default=COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
        constraints=[SQL("DEFAULT 0")],
        verbose_name="封面图搜索引状态",
    )
    thin_cover_image = peewee.ForeignKeyField(
        Image,
        null=True,
        backref="movies_as_thin_cover",
        on_delete="SET NULL",
        verbose_name="竖封面图片",
    )
    summary = peewee.TextField(verbose_name="描述", default="")
    series = peewee.ForeignKeyField(
        MovieSeries,
        null=True,
        backref="movies",
        on_delete="SET NULL",
        verbose_name="系列",
    )
    maker_name = peewee.CharField(max_length=255, verbose_name="厂商名称", null=True)
    director_name = peewee.CharField(max_length=255, verbose_name="导演名称", null=True)
    # 互动数是来源插件声明的动态字段，JSONB 只用于展示；heat 是唯一可排序/筛选的标量。
    interaction_stats = JsonbField(null=True, verbose_name="互动数快照")
    stats_source = peewee.CharField(
        max_length=64, null=True, verbose_name="互动数来源"
    )
    stats_updated_at = peewee.DateTimeField(
        null=True, verbose_name="互动数更新时间"
    )
    heat_version = peewee.CharField(
        max_length=128, null=True, verbose_name="热度公式版本"
    )
    heat = peewee.IntegerField(null=False, default=0)
    is_collection = peewee.BooleanField(null=False, default=False, index=True)
    is_subscribed = peewee.BooleanField(null=False, default=False, index=True)
    is_blacklisted = peewee.BooleanField(null=False, default=False, index=True)
    # 用户删除订阅影片最后一份 Media 后置真，直到新一轮下载请求成功受理。
    # 它用于区分“曾入库后媒体被删”和“导入失败且从未产出媒体”两类零 Media 状态。
    media_replacement_pending = peewee.BooleanField(null=False, default=False)
    subscribed_at = peewee.DateTimeField(null=True, index=True)
    # 订阅资源查询是影片领域状态：保留可见进度与重试预算，不再依赖通用资源任务台账。
    subscription_search_state = peewee.CharField(
        max_length=32, default="pending", index=True
    )
    subscription_search_attempt_count = peewee.IntegerField(default=0)
    subscription_search_retry_round = peewee.IntegerField(default=0)
    subscription_search_last_attempted_at = peewee.DateTimeField(null=True)
    subscription_search_last_succeeded_at = peewee.DateTimeField(null=True)
    subscription_search_next_retry_at = peewee.DateTimeField(null=True)
    subscription_search_error_code = peewee.CharField(max_length=64, null=True)
    subscription_search_last_error = peewee.TextField(null=True)
    subscription_search_last_error_at = peewee.DateTimeField(null=True)
    # v2-lite 字段主权：字段 -> owner 映射（缺键代表自动宿主管理，host:manual 代表人工）；
    # mutation_revision 只表示受保护字段及其 owner 的版本，不是整条 Movie 的全局版本。
    # constraints 里的服务端 DEFAULT 与 v0.5.0 收敛迁移对齐，保证新库（initdb 渲染）
    # 与 v0.4.21 存量库（迁移 ALTER）schema 同构，裸 INSERT 也有兜底。
    field_owners = JsonbField(
        null=False,
        default=dict,
        constraints=[SQL("DEFAULT '{}'::jsonb")],
        verbose_name="受保护字段 owner 映射",
    )
    mutation_revision = peewee.BigIntegerField(
        null=False,
        default=0,
        constraints=[SQL("DEFAULT 0")],
        verbose_name="受保护字段版本",
    )
    multi_version_processed_snapshot = peewee.TextField(
        null=True,
        verbose_name="多版本已处理快照",
    )

    @staticmethod
    def resolve_series(series_name: str | None) -> MovieSeries | None:
        normalized_name = (series_name or "").strip()
        if not normalized_name:
            return None
        # 影片只保存系列外键，名称来源统一汇聚到 MovieSeries 表。
        series, _ = MovieSeries.get_or_create(name=normalized_name)
        return series

    @classmethod
    def create(cls, **query):
        if "series_name" in query:
            query["series"] = cls.resolve_series(query.pop("series_name"))
        return super().create(**query)

    def save(self, *args, **kwargs):
        # movie_number 存元数据插件给出的规范原样，只去首尾空白、不做任何归一化改写：
        # 分隔符与大小写都是有效信息（一本道 072625_001 与加勒比 072625-001 是两部不同影片，
        # 东热 n0646 的规范写法就是小写）。系统内部各处番号副本列只允许拷贝本列；
        # 人工输入的匹配统一走 service_helpers.find_movie_by_number（大小写不敏感 + 分隔符候选）。
        self.movie_number = (self.movie_number or "").strip()
        self._guard_protected_field_write(
            only=kwargs.get("only"),
            force_insert=kwargs.get("force_insert", False),
        )
        return super().save(*args, **kwargs)

    @classmethod
    def update(cls, *args, **kwargs):
        # 与 save(only=...) 同级的运行时护栏：批量 UPDATE 同样禁止写受保护字段。
        # peewee 的 __data dict 与 kwargs 会合并，两侧都要检查，杜绝混合调用绕过。
        written_fields: set[str] = set()
        if args and isinstance(args[0], dict):
            written_fields.update(
                key.name if isinstance(key, peewee.Field) else key
                for key in args[0]
            )
        written_fields.update(kwargs)
        protected = PROTECTED_MOVIE_FIELDS & written_fields
        if protected:
            raise RuntimeError(
                f"受保护字段禁止直接 UPDATE: {sorted(protected)}"
            )
        return super().update(*args, **kwargs)

    def _guard_protected_field_write(self, *, only, force_insert: bool) -> None:
        # 护栏只约束已持久化行的写路径：新建 INSERT 由 DB 服务端默认值兜底，不受此限。
        if force_insert or self._pk is None or not PROTECTED_MOVIE_FIELDS:
            return
        if not only:
            # 未传 only 的 save() 会把 _data 全列写回，可能覆盖插件刚写入的受保护字段，
            # 因此一旦开放任何字段就必须显式窄更新。
            raise RuntimeError(
                f"已持久化 Movie 的 save() 必须传 only（受保护字段: {sorted(PROTECTED_MOVIE_FIELDS)}）"
            )
        written_field_names: set[str] = set()
        for field in only:
            if isinstance(field, peewee.Field):
                written_field_names.add(field.name)
            elif isinstance(field, str):
                # peewee 的 save(only=...) 接受字段名字符串，同样纳入护栏。
                written_field_names.add(field)
        protected = PROTECTED_MOVIE_FIELDS & written_field_names
        if protected:
            raise RuntimeError(
                f"受保护字段禁止直接写入: {sorted(protected)}"
            )

    @property
    def series_name(self) -> str | None:
        if self.series_id is None:
            return None
        try:
            series = self.series
        except MovieSeries.DoesNotExist:
            return None
        return series.name if series is not None else None

    class Meta:
        table_name = "movie"
        constraints = [
            SQL(
                "CONSTRAINT movie_subscription_blacklist_exclusive "
                "CHECK (NOT (is_subscribed AND is_blacklisted))"
            )
        ]


# 人工输入按番号点查统一走 UPPER(movie_number) 等值匹配（movie_number_match_expression），
# 函数索引保证它不退化为顺扫；索引名保持与历史 schema 兼容。
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (peewee.fn.UPPER(Movie.movie_number),),
        name="movie_movie_number_upper",
    )
)

# 影片卡片列表排序用的复合索引：nullable 排序字段（release_date / subscribed_at）经
# build_ordered_expressions 渲染为 ``DESC NULLS LAST``，索引与排序表达式同向，planner 直接
# Index Scan 取页内行，避免全表扫 + 全量排序；反向扫描同时服务 asc 方向。
# 索引名保持与历史 schema 兼容，避免存量库重复创建同义索引。
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (
            peewee.Ordering(Movie.release_date, "DESC", nulls="last"),
            peewee.Ordering(Movie.id, "DESC", nulls="last"),
        ),
        name="movie_release_date_sort",
    )
)
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (
            peewee.Ordering(Movie.subscribed_at, "DESC", nulls="last"),
            peewee.Ordering(Movie.id, "DESC", nulls="last"),
        ),
        name="movie_subscribed_at_sort",
    )
)
# 热度是跨来源唯一可比较的互动指标，保留复合排序索引。
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (
            peewee.Ordering(Movie.heat, "DESC"),
            peewee.Ordering(Movie.id, "DESC"),
        ),
        name="movie_heat_sort",
    )
)
# 订阅影片总数是高频状态摘要；部分索引只覆盖有效订阅，避免计数回表。
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (Movie.id,),
        name="movie_subscribed_active",
        where=(Movie.is_subscribed == True) & (Movie.is_blacklisted == False),
    )
)
# 漫游与推荐按导演/厂商筛选 30 万级片库时避免全表扫描。
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (Movie.director_name,),
        name="movie_director_name",
    )
)
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (Movie.maker_name,),
        name="movie_maker_name",
    )
)
Movie.add_index(
    peewee.ModelIndex(
        Movie,
        (Movie.cover_image_search_index_status, Movie.id),
        name="movie_cover_image_search_index_status_id",
        where=Movie.cover_image.is_null(False)
        & Movie.cover_image_search_index_status.in_(
            (
                Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
                Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED,
            )
        ),
    )
)


class MovieActor(BaseModel):
    movie = peewee.ForeignKeyField(Movie, backref="movie_actor_links", on_delete="CASCADE")
    actor = peewee.ForeignKeyField(Actor, backref="movie_actor_links", on_delete="CASCADE")

    class Meta:
        table_name = "movie_actor"
        indexes = ((("movie", "actor"), True),)


class MovieTag(BaseModel):
    movie = peewee.ForeignKeyField(Movie, backref="movie_tag_links", on_delete="CASCADE")
    tag = peewee.ForeignKeyField(Tag, backref="movie_tag_links", on_delete="CASCADE")

    class Meta:
        table_name = "movie_tag"
        indexes = ((("movie", "tag"), True),)


class MoviePlotImage(BaseModel):
    IMAGE_SEARCH_INDEX_STATUS_PENDING = 0
    IMAGE_SEARCH_INDEX_STATUS_FAILED = 1
    IMAGE_SEARCH_INDEX_STATUS_SUCCESS = 2

    movie = peewee.ForeignKeyField(Movie, backref="plot_image_links", on_delete="CASCADE")
    image = peewee.ForeignKeyField(Image, backref="movie_plot_links", on_delete="CASCADE")
    image_search_index_status = peewee.IntegerField(default=IMAGE_SEARCH_INDEX_STATUS_PENDING)

    class Meta:
        table_name = "movie_plot_image"
        indexes = ((("movie", "image"), True),)


MoviePlotImage.add_index(
    peewee.ModelIndex(
        MoviePlotImage,
        (MoviePlotImage.image_search_index_status, MoviePlotImage.id),
        name="movieplotimage_image_search_index_status_id",
        where=MoviePlotImage.image_search_index_status.in_(
            (
                MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_PENDING,
                MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_FAILED,
            )
        ),
    )
)


class Subtitle(TimestampedMixin, BaseModel):
    SOURCE_KIND_EXTERNAL_SCAN = "external_scan"
    SOURCE_KIND_IMPORT = "import"
    SOURCE_KIND_PLUGIN = "plugin"
    SOURCE_KIND_LEGACY = "legacy"

    movie = peewee.ForeignKeyField(Movie, backref="subtitle_items", on_delete="CASCADE")
    file_path = peewee.CharField(max_length=1024)
    display_name = peewee.CharField(max_length=255, null=True)
    source_kind = peewee.CharField(
        max_length=32,
        default=SOURCE_KIND_LEGACY,
        constraints=[SQL("DEFAULT 'legacy'")],
    )
    source_library_id = peewee.IntegerField(null=True)
    source_key = peewee.CharField(max_length=1024, null=True)
    source_fingerprint = peewee.CharField(max_length=128, null=True)
    content_sha256 = peewee.CharField(max_length=64, null=True)

    class Meta:
        table_name = "subtitle"
        indexes = (
            (("movie", "file_path"), True),
            (("movie", "source_kind", "source_library_id"), False),
        )


class MovieCollectionRuleSettings(TimestampedMixin, BaseModel):
    """内置合集影片判定规则单例（id = 1），供入库、快捷加前缀与重算实时共享。"""

    DEFAULT_DURATION_THRESHOLD_MINUTES = 300
    DEFAULT_NUMBER_PREFIXES: tuple[str, ...] = ("CJOB", "DVAJ", "OFJE", "REBD")

    duration_threshold_minutes = peewee.IntegerField(null=True, default=DEFAULT_DURATION_THRESHOLD_MINUTES)
    number_prefixes = JsonbField(null=False, default=lambda: list(MovieCollectionRuleSettings.DEFAULT_NUMBER_PREFIXES), constraints=[SQL("DEFAULT '[\"CJOB\", \"DVAJ\", \"OFJE\", \"REBD\"]'::jsonb")])
    number_suffixes = JsonbField(null=False, default=list, constraints=[SQL("DEFAULT '[]'::jsonb")])
    tag_names = JsonbField(null=False, default=list, constraints=[SQL("DEFAULT '[]'::jsonb")])

    class Meta:
        table_name = "movie_collection_rule_settings"
        constraints = [SQL("CONSTRAINT movie_collection_rule_settings_singleton CHECK (id = 1)")]
