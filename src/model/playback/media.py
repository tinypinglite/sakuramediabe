import peewee
from peewee import SQL

from src.model.base import BaseModel, JsonTextField
from src.model.catalog.images import Image
from src.model.catalog.movies import Movie
from src.model.mixins import TimestampedMixin
from src.model.playback.libraries import MediaLibrary
from src.model.videos.items import VideoItem


class Media(TimestampedMixin, BaseModel):
    # 缩略图状态属于 Media 本身：MediaThumbnail 是成功产物，不能承担失败、退避和人工重试状态。
    THUMBNAIL_STATE_PENDING = "pending"
    THUMBNAIL_STATE_RETRY_WAIT = "retry_wait"
    THUMBNAIL_STATE_TERMINAL = "terminal"
    THUMBNAIL_STATE_SUCCEEDED = "succeeded"

    # 外部扫描库支持三态归属：matched（已绑定 movie/video_item）、unmatched（待匹配）、ignored（已忽略）。
    MATCH_STATUS_MATCHED = "matched"
    MATCH_STATUS_UNMATCHED = "unmatched"
    MATCH_STATUS_IGNORED = "ignored"
    VALID_MATCH_STATUSES = frozenset(
        {MATCH_STATUS_MATCHED, MATCH_STATUS_UNMATCHED, MATCH_STATUS_IGNORED}
    )

    # 已匹配 Media 归属 movie（JAV）或 video_item（非 JAV）之一；外部扫描 JAV 未匹配态二者皆空。
    movie = peewee.ForeignKeyField(
        Movie,
        field=Movie.movie_number,
        null=True,
        backref="media_items",
        on_delete="CASCADE",
        column_name="movie_number",
    )
    video_item = peewee.ForeignKeyField(
        VideoItem,
        null=True,
        backref="media_items",
        on_delete="CASCADE",
        column_name="video_item_id",
    )
    library = peewee.ForeignKeyField(
        MediaLibrary,
        backref="media_items",
        on_delete="CASCADE",
        column_name="library_id",
    )
    # storage_ref 的结构完全由 provider 定义，宿主只负责原样保存和回传。
    storage_ref = JsonTextField(default=dict)
    file_name = peewee.CharField(max_length=1024, default="")
    # 外部扫描目录结构与身份重链字段（托管库恒为 NULL）。
    scan_root_key = peewee.CharField(max_length=255, null=True)
    relative_path = peewee.CharField(max_length=2048, null=True)
    folder_path = peewee.CharField(max_length=2048, null=True)
    external_file_id = peewee.CharField(max_length=512, null=True)
    match_status = peewee.CharField(
        max_length=32,
        default=MATCH_STATUS_MATCHED,
        constraints=[SQL("DEFAULT 'matched'")],
    )
    match_error_reason = peewee.CharField(max_length=64, null=True)
    match_error_detail = peewee.TextField(null=True)
    parsed_movie_number = peewee.CharField(max_length=255, null=True)
    nfo_fingerprint = peewee.CharField(max_length=128, null=True)
    preview_image = peewee.ForeignKeyField(
        Image,
        null=True,
        backref="preview_medias",
        on_delete="SET NULL",
        column_name="preview_image_id",
    )
    resolution = peewee.CharField(max_length=32, null=True)
    file_size_bytes = peewee.BigIntegerField(default=0)
    file_hash = peewee.CharField(max_length=64, null=True, index=True)
    # 完整内容哈希只在迁移需要时补齐，后续迁移直接复用。
    content_md5 = peewee.CharField(max_length=32, null=True)
    content_sha1 = peewee.CharField(max_length=40, null=True)
    content_gcid = peewee.CharField(max_length=40, null=True)
    # 由支持该可选能力的 provider 生成；相同值代表同一位置且未变化的导入源。
    import_source_identity = peewee.CharField(max_length=512, null=True)
    # 下载导入来源快照；任务删除后 download_task_id 仍保留，不建外键。
    release_title = peewee.TextField(null=True)
    release_description = peewee.TextField(null=True)
    source_indexer = peewee.CharField(max_length=255, null=True)
    info_hash = peewee.CharField(max_length=40, null=True)
    download_task_id = peewee.IntegerField(null=True)
    # 手工接管后不再参与规则自动打标；恢复自动时由当前规则重新生成。
    is_media_tags_manually_managed = peewee.BooleanField(default=False)
    duration_seconds = peewee.IntegerField(default=0)
    # 统一存放整理后的探测结果，避免把 codec/profile/bitrate 拆成多列重复维护。
    video_info = JsonTextField(null=True)
    valid = peewee.BooleanField(default=True)
    # 失败次数与退避信息落在媒体领域，避免通用任务台账被移除后又失去收口语义。
    thumbnail_generation_state = peewee.CharField(
        max_length=32,
        default=THUMBNAIL_STATE_PENDING,
    )
    thumbnail_attempt_count = peewee.IntegerField(default=0)
    thumbnail_deferred_count = peewee.IntegerField(default=0)
    thumbnail_next_retry_at = peewee.DateTimeField(null=True)
    thumbnail_last_error_code = peewee.CharField(max_length=64, null=True)
    thumbnail_last_error = peewee.TextField(null=True)
    thumbnail_terminal_at = peewee.DateTimeField(null=True)
    # 强制重置换掉坏图后置真：跳过同 hash 收养，等一次真实生成成功后再恢复。
    thumbnail_adoption_blocked = peewee.BooleanField(default=False)

    @classmethod
    def thumbnail_reset_values(cls, state: str, **extra) -> dict:
        """构造重置缩略图生成状态与错误计数的公共更新字典。"""
        return {
            "thumbnail_generation_state": state,
            "thumbnail_attempt_count": 0,
            "thumbnail_deferred_count": 0,
            "thumbnail_next_retry_at": None,
            "thumbnail_last_error_code": None,
            "thumbnail_last_error": None,
            "thumbnail_terminal_at": None,
            **extra,
        }

    def save(self, *args, **kwargs):
        # 三态归属护栏：禁止同时归属 movie 和 video_item；
        # matched 必须归属其一；unmatched/ignored 必须二者皆空。
        if self.movie_number is not None and self.video_item_id is not None:
            raise ValueError("Media cannot belong to both movie and video_item")
        status = self.match_status or self.MATCH_STATUS_MATCHED
        if status not in self.VALID_MATCH_STATUSES:
            raise ValueError(f"Invalid media match_status: {status!r}")
        if status == self.MATCH_STATUS_MATCHED:
            if (self.movie_number is None) == (self.video_item_id is None):
                raise ValueError(
                    "Media must belong to exactly one of movie / video_item"
                )
        else:
            if self.movie_number is not None or self.video_item_id is not None:
                raise ValueError(
                    "Unmatched or ignored Media cannot be bound to movie / video_item"
                )
        return super().save(*args, **kwargs)

    class Meta:
        table_name = "media"
        indexes = (
            (("thumbnail_generation_state", "thumbnail_next_retry_at"), False),
            (("library", "import_source_identity"), False),
            (("library", "match_status", "valid"), False),
        )
        constraints = [
            SQL(
                "CONSTRAINT media_owner_match_status_check CHECK ("
                "NOT (movie_number IS NOT NULL AND video_item_id IS NOT NULL) AND ("
                "(match_status = 'matched' AND (movie_number IS NOT NULL OR video_item_id IS NOT NULL)) OR "
                "(match_status IN ('unmatched', 'ignored') AND movie_number IS NULL AND video_item_id IS NULL)"
                "))"
            )
        ]


Media.add_index(
    peewee.ModelIndex(
        Media,
        (Media.library, Media.folder_path),
        name="media_library_folder_path",
        where=Media.folder_path.is_null(False),
    )
)
Media.add_index(
    peewee.ModelIndex(
        Media,
        (Media.library, Media.external_file_id),
        name="media_library_external_file_id",
        where=Media.external_file_id.is_null(False),
    )
)
Media.add_index(
    peewee.ModelIndex(
        Media,
        (Media.library, Media.scan_root_key, Media.relative_path),
        name="media_library_scan_root_relpath",
        where=Media.relative_path.is_null(False),
    )
)


class LibraryFolderMeta(TimestampedMixin, BaseModel):
    """外部扫描媒体库目录展示元数据（自定义别名与封面，不承担成员关系）。"""

    library = peewee.ForeignKeyField(
        MediaLibrary,
        backref="folder_metas",
        on_delete="CASCADE",
        column_name="library_id",
    )
    folder_path = peewee.CharField(max_length=2048)
    display_name = peewee.CharField(max_length=255, null=True)
    cover_media = peewee.ForeignKeyField(
        Media,
        null=True,
        backref="folder_meta_covers",
        on_delete="SET NULL",
        column_name="cover_media_id",
    )
    cover_image = peewee.ForeignKeyField(
        Image,
        null=True,
        backref="folder_meta_images",
        on_delete="SET NULL",
        column_name="cover_image_id",
    )

    class Meta:
        table_name = "library_folder_meta"
        indexes = ((("library", "folder_path"), True),)


class MediaThumbnail(TimestampedMixin, BaseModel):
    IMAGE_SEARCH_INDEX_STATUS_PENDING = 0
    IMAGE_SEARCH_INDEX_STATUS_FAILED = 1
    IMAGE_SEARCH_INDEX_STATUS_SUCCESS = 2
    # 非 JAV 媒体的缩略图不参与图像检索向量索引，落明确终态避免长期滞留 PENDING。
    IMAGE_SEARCH_INDEX_STATUS_SKIPPED = 3

    media = peewee.ForeignKeyField(Media, backref="thumbnails", on_delete="CASCADE")
    image = peewee.ForeignKeyField(Image, backref="media_thumbnails", on_delete="CASCADE")
    offset = peewee.IntegerField(index=True)
    image_search_index_status = peewee.IntegerField(default=IMAGE_SEARCH_INDEX_STATUS_PENDING)

    class Meta:
        table_name = "media_thumbnail"
        indexes = ((("media", "offset"), True),)


# 待索引与失败条目占极少数，部分索引避免千万级 SUCCESS 行常驻 B-tree 引起写放大。
MediaThumbnail.add_index(
    peewee.ModelIndex(
        MediaThumbnail,
        (MediaThumbnail.image_search_index_status, MediaThumbnail.id),
        name="mediathumbnail_image_search_index_status_id",
        where=MediaThumbnail.image_search_index_status.in_(
            (
                MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
                MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED,
            )
        ),
    )
)


class MediaThumbnailArchive(TimestampedMixin, BaseModel):
    """Media 删除后按文件指纹保留的缩略图产物，供同 hash 媒体再次入库时收养。

    缩略图物理文件仍留在原 media 目录，靠这里的 Image 引用阻止清理；同一文件
    被多份拷贝反复删除时 ``(file_hash, offset)`` 保证归档幂等。
    """

    file_hash = peewee.CharField(max_length=64, index=True)
    image = peewee.ForeignKeyField(
        Image,
        backref="archived_media_thumbnails",
        on_delete="RESTRICT",
    )
    offset = peewee.IntegerField(index=True)

    class Meta:
        table_name = "media_thumbnail_archive"
        indexes = ((("file_hash", "offset"), True),)


class MediaProgress(TimestampedMixin, BaseModel):
    media = peewee.ForeignKeyField(Media, backref="progress_items", on_delete="CASCADE")
    position_seconds = peewee.IntegerField(default=0)
    last_watched_at = peewee.DateTimeField(null=True)

    class Meta:
        table_name = "media_progress"
        indexes = ((("media",), True),)


class MediaPoint(TimestampedMixin, BaseModel):
    media = peewee.ForeignKeyField(Media, null=True, backref="points", on_delete="SET NULL")
    thumbnail = peewee.ForeignKeyField(
        MediaThumbnail,
        null=True,
        backref="points",
        on_delete="SET NULL",
    )
    image = peewee.ForeignKeyField(Image, backref="media_points", on_delete="RESTRICT")
    # 来源快照不建外键，删除影片或普通视频后仍保留时刻的展示和分类信息。
    movie_number = peewee.CharField(max_length=64, null=True)
    video_item_id = peewee.IntegerField(null=True)
    offset_seconds = peewee.IntegerField(index=True)

    class Meta:
        table_name = "media_point"


class MediaClip(TimestampedMixin, BaseModel):
    # 片段是独立资产：来源 Media 被删除时只置空引用，片段记录与其物理文件都保留。
    media = peewee.ForeignKeyField(Media, null=True, backref="clips", on_delete="SET NULL")
    # 快照来源番号，便于来源 Media/Movie 删除后片段仍可归属与展示。
    movie_number = peewee.CharField(max_length=64, null=True, index=True)
    start_offset_seconds = peewee.IntegerField(index=True)
    end_offset_seconds = peewee.IntegerField(index=True)
    title = peewee.CharField(max_length=255, default="")
    # 片段产物 mp4 相对 media_clip_root_path 的路径，独立目录便于单独挂卷。
    file_path = peewee.CharField(max_length=1024)
    file_size_bytes = peewee.BigIntegerField(default=0)
    duration_seconds = peewee.IntegerField(default=0)

    class Meta:
        table_name = "media_clip"
        # 幂等去重仅在来源 media 存活期间有效：media 删除后被 SET NULL，
        # NULL 不参与唯一约束，但此时已无入口对孤立片段再建同区间，故不影响实际。
        indexes = ((("media", "start_offset_seconds", "end_offset_seconds"), True),)
