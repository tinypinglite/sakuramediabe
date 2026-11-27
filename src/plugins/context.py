"""插件访问宿主能力的稳定门面。

具体 service/provider 在方法内懒导入，避免插件加载阶段反向依赖任务注册表。
插件只允许使用本类方法与 ``src.plugins.types`` 中的公开类型。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from src.plugins.types import (
    ACTOR_SNAPSHOT_FIELDS,
    MOVIE_SNAPSHOT_FIELDS,
    ActorPage,
    ActorSnapshot,
    MoviePage,
    MovieQueryFilters,
    MovieSnapshot,
    PluginBrowseEntry,
    PluginBrowsePage,
    PluginCollection,
    PluginDownloadCandidate,
    PluginDownloadResult,
    PluginDownloadTarget,
    PluginDownloadTask,
    PluginImportBatch,
    PluginImportStatus,
    PluginLibrary,
    PluginMediaPresence,
    PluginMediaSnapshot,
    PluginNotification,
    PluginSubscription,
    PluginSubscriptionPage,
    PluginSubscriptionStatusCounts,
    PluginVideoPage,
    PluginVideoSnapshot,
    SubtitleAsset,
    SubtitleContent,
    TagSnapshot,
)


class ActorApi:
    """context.actors：演员只读快照、资料 patch 与头像覆盖写入，不暴露 ORM。"""

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    @staticmethod
    def _to_snapshot(actor) -> ActorSnapshot:
        return ActorSnapshot(
            actor_id=actor.id,
            revision=actor.mutation_revision,
            values=MappingProxyType({name: getattr(actor, name) for name in ACTOR_SNAPSHOT_FIELDS}),
            owners=MappingProxyType(dict(actor.field_owners or {})),
        )

    def get(self, actor_id: int) -> ActorSnapshot | None:
        from src.model import Actor

        actor = Actor.resolve_canonical(actor_id)
        return self._to_snapshot(actor) if actor is not None else None

    def list_page(self, *, after_id: int = 0, limit: int = 500) -> ActorPage:
        if type(after_id) is not int or after_id < 0:
            raise ValueError("after_id 必须是非负整数")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间")
        from src.model import Actor

        rows = list(
            Actor.select()
            .where(Actor.id > after_id, Actor.merged_into.is_null())
            .order_by(Actor.id)
            .limit(limit + 1)
        )
        page = rows[:limit]
        return ActorPage(
            items=tuple(self._to_snapshot(actor) for actor in page),
            next_cursor=page[-1].id if len(rows) > limit else None,
        )

    def patch(self, actor_id: int, fields: dict[str, Any], expected_revision: int) -> bool:
        from src.model import Actor
        from src.service.catalog.actor_ownership_gateway import ActorOwnershipGateway

        canonical = Actor.resolve_canonical(actor_id)
        if canonical is None:
            return False
        return ActorOwnershipGateway.patch_plugin(
            canonical.id, self._plugin_id, fields, expected_revision
        )

    def set_profile_image(
        self, actor_id: int, image_path: str, expected_revision: int
    ) -> bool:
        """用插件交付的本地图片替换演员头像并取得 owner。

        ``image_path`` 必须位于插件自己的 ``data/`` 目录内；人工上传的头像覆盖
        或别的插件已持有时返回 False 且零修改。
        """
        from src.service.catalog.actor_service import ActorService

        return ActorService.set_profile_image_override(
            actor_id, self._plugin_id, image_path, expected_revision
        )

    def clear_profile_image(self, actor_id: int, expected_revision: int) -> bool:
        """移除插件自己写入的头像覆盖，回到宿主原头像；人工覆盖不受影响。"""
        from src.service.catalog.actor_service import ActorService

        return ActorService.clear_profile_image_override(
            actor_id, self._plugin_id, expected_revision
        )


class MovieApi:
    """``context.movies``：影片只读快照与受保护字段 patch（v2-lite 契约 v2）。

    读取和 patch 都不暴露 ORM 对象；写入只经 MovieOwnershipGateway，插件拿不到
    任何可写句柄。字段 owner 与 revision 语义见 v2-lite 设计文档第 3/4 节。
    """

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    @classmethod
    def _to_snapshot(cls, movie) -> MovieSnapshot:
        return cls._to_snapshots([movie])[0]

    @staticmethod
    def _to_snapshots(movies) -> list[MovieSnapshot]:
        from src.model import Actor, MovieActor, MovieSeries, MovieTag, Tag

        if not movies:
            return []
        movie_ids = [movie.id for movie in movies]
        actors = {movie_id: [] for movie_id in movie_ids}
        tags = {movie_id: [] for movie_id in movie_ids}
        # 一页内批量读取关联，避免每部影片/每位演员单独查询。
        for link in (
            MovieActor.select(MovieActor, Actor).join(Actor)
            .where(MovieActor.movie.in_(movie_ids))
            .order_by(MovieActor.movie, MovieActor.actor)
        ):
            actors[link.movie_id].append(ActorApi._to_snapshot(link.actor))
        for link in (
            MovieTag.select(MovieTag, Tag).join(Tag)
            .where(MovieTag.movie.in_(movie_ids))
            .order_by(MovieTag.movie, MovieTag.tag)
        ):
            tags[link.movie_id].append(TagSnapshot(tag_id=link.tag_id, name=link.tag.name))
        series_ids = {movie.series_id for movie in movies if movie.series_id is not None}
        series_names = {
            series.id: series.name
            for series in MovieSeries.select().where(MovieSeries.id.in_(series_ids))
        } if series_ids else {}
        return [
            MovieSnapshot(
                movie_id=movie.id,
                revision=movie.mutation_revision,
                values=MappingProxyType({
                    name: series_names.get(movie.series_id) if name == "series_name"
                    else (
                        MappingProxyType(dict(movie.interaction_stats))
                        if name == "interaction_stats"
                        and movie.interaction_stats is not None
                        else getattr(movie, name)
                    )
                    for name in MOVIE_SNAPSHOT_FIELDS
                }),
                owners=MappingProxyType(dict(movie.field_owners or {})),
                actors=tuple(actors[movie.id]),
                tags=tuple(tags[movie.id]),
            )
            for movie in movies
        ]

    def get(self, movie_id: int) -> MovieSnapshot | None:
        """按内部 id 读取影片快照；不存在返回 None。"""
        from src.model import Movie

        movie = Movie.get_or_none(Movie.id == movie_id)
        if movie is None:
            return None
        return self._to_snapshot(movie)

    def find_by_numbers(self, numbers) -> list[MovieSnapshot]:
        """按番号批量查找（大小写不敏感 + 分隔符候选，与人工输入点查同语义）。

        结果按输入顺序去重返回；找不到的番号跳过。
        """
        from src.common.service_helpers import find_movie_by_number

        movies = []
        seen_ids: set[int] = set()
        for number in numbers:
            movie = find_movie_by_number(number)
            if movie is None or movie.id in seen_ids:
                continue
            seen_ids.add(movie.id)
            movies.append(movie)
        return self._to_snapshots(movies)

    def list_page(self, *, after_id: int = 0, limit: int = 500) -> MoviePage:
        """按 Movie.id 游标分页遍历全库，返回不可变影片快照。"""
        if after_id < 0:
            raise ValueError("after_id 不能小于 0")
        if not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间")

        from src.model import Movie

        rows = list(
            Movie.select()
            .where(Movie.id > after_id)
            .order_by(Movie.id)
            .limit(limit + 1)
        )
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        return MoviePage(
            items=tuple(self._to_snapshots(page_rows)),
            next_cursor=page_rows[-1].id if has_more else None,
        )

    @staticmethod
    def _coerce_query_filters(
        filters: MovieQueryFilters | Mapping[str, Any] | None,
    ) -> MovieQueryFilters:
        if filters is None:
            return MovieQueryFilters()
        if isinstance(filters, MovieQueryFilters):
            return filters
        if isinstance(filters, Mapping):
            values = dict(filters)
            tag_ids = values.get("tag_ids", ())
            values["tag_ids"] = () if tag_ids is None else tuple(tag_ids)
            return MovieQueryFilters(**values)
        raise TypeError("filters 必须是 MovieQueryFilters、Mapping 或 None")

    def query(
        self,
        filters: MovieQueryFilters | Mapping[str, Any] | None = None,
        *,
        after_id: int = 0,
        limit: int = 500,
    ) -> MoviePage:
        """按宿主影片筛选逻辑游标查询，返回不可变快照。"""
        if type(after_id) is not int or after_id < 0:
            raise ValueError("after_id 必须是非负整数")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间")

        query_filters = self._coerce_query_filters(filters)
        from src.model import Movie
        from src.schema.catalog.movies import (
            MovieCollectionType,
            MovieListStatus,
            MovieNumberSource,
            TagMatchMode,
        )
        from src.service.catalog.movie_service import MovieService

        try:
            tag_match = TagMatchMode(query_filters.tag_match)
            status = MovieListStatus(query_filters.status)
            collection_type = MovieCollectionType(query_filters.collection_type)
            number_source = MovieNumberSource(query_filters.number_source)
        except ValueError as exc:
            raise ValueError(f"影片查询筛选值无效: {exc}") from exc

        if query_filters.status != "all" and (
            query_filters.subscribed is not None or query_filters.playable is not None
        ):
            raise ValueError("status 不能与 subscribed/playable 同时使用")
        if query_filters.subscribed is not None:
            if type(query_filters.subscribed) is not bool:
                raise ValueError("subscribed 必须是布尔值")
            status = (
                MovieListStatus.SUBSCRIBED
                if query_filters.subscribed
                else MovieListStatus.UNSUBSCRIBED
            )
        elif query_filters.playable is True:
            status = MovieListStatus.PLAYABLE
        if query_filters.playable is not None and type(query_filters.playable) is not bool:
            raise ValueError("playable 必须是布尔值")

        query = MovieService.movie_list_query(
            actor_id=query_filters.actor_id,
            tag_ids=list(query_filters.tag_ids) or None,
            tag_match=tag_match,
            years=[query_filters.year] if query_filters.year is not None else None,
            status=status,
            collection_type=collection_type,
            series_id=query_filters.series_id,
            director_name=query_filters.director_name,
            maker_name=query_filters.maker_name,
            number_source=number_source,
            heat_min=query_filters.heat_min,
            heat_max=query_filters.heat_max,
            blacklisted=query_filters.blacklisted,
        )
        search = (query_filters.search or "").strip()
        if search:
            keyword = f"%{search}%"
            query = query.where((Movie.movie_number ** keyword) | (Movie.title ** keyword))
        if query_filters.playable is not None and (
            query_filters.subscribed is not None or query_filters.playable is False
        ):
            playable_expression = MovieService._playable_exists_expression()
            query = query.where(
                playable_expression
                if query_filters.playable
                else ~playable_expression
            )

        # movie_list_query 默认按展示字段排序；插件查询使用 id 游标，重设为稳定的 id 顺序。
        rows = list(query.where(Movie.id > after_id).order_by(Movie.id).limit(limit + 1))
        page_rows = rows[:limit]
        return MoviePage(
            items=tuple(self._to_snapshots(page_rows)),
            next_cursor=page_rows[-1].id if len(rows) > limit else None,
        )

    def patch(
        self,
        movie_id: int,
        fields: dict[str, Any],
        expected_revision: int,
    ) -> bool:
        """写受保护字段（白名单内）并取得/续持 owner，乐观并发提交。

        不存在、revision 不匹配、字段由人工/其他插件持有，或试图屏蔽已订阅影片时，
        返回 False 且整次零修改；插件应重新读取 snapshot 后决定是否重试。
        """
        from src.service.catalog.movie_ownership_gateway import MovieOwnershipGateway

        return MovieOwnershipGateway.patch_plugin(
            movie_id,
            self._plugin_id,
            fields,
            expected_revision,
        )

    def set_cover(
        self, movie_id: int, image_path: str, expected_revision: int
    ) -> bool:
        """用插件交付的本地图片替换封面并取得 owner。

        ``image_path`` 必须位于插件自己的 ``data/`` 目录内；版本或 owner 冲突
        返回 False。替换会同步重算薄封面并清理旧图。
        """
        from src.service.catalog.movie_image_write_service import (
            MovieImageWriteService,
        )

        return MovieImageWriteService().set_cover(
            movie_id, self._plugin_id, image_path, expected_revision
        )

    def set_plot_images(
        self, movie_id: int, image_paths: list[str], expected_revision: int
    ) -> bool:
        """整组替换剧情图并取得 owner；传空列表表示清空。路径规则同 ``set_cover``。"""
        from src.service.catalog.movie_image_write_service import (
            MovieImageWriteService,
        )

        return MovieImageWriteService().set_plot_images(
            movie_id, self._plugin_id, image_paths, expected_revision
        )


class SubtitleApi:
    """``context.subtitles``：已登记影片字幕的只读访问。"""

    @staticmethod
    def list(movie_id: int) -> tuple[SubtitleAsset, ...]:
        """列出仍可访问的字幕；影片不存在时抛 SubtitleReadError。"""
        from src.service.catalog.movie_subtitle_service import MovieSubtitleService

        return MovieSubtitleService.list_subtitle_assets(movie_id)

    @staticmethod
    def read(movie_id: int, subtitle_id: int) -> SubtitleContent:
        """读取属于该影片的字幕，最多 10 MiB；失败抛 SubtitleReadError。"""
        from src.service.catalog.movie_subtitle_service import MovieSubtitleService

        return MovieSubtitleService.read_subtitle_content(movie_id, subtitle_id)


class VideoApi:
    """``context.videos``：普通视频只读快照；写入只经 ``context.collections``。"""

    @staticmethod
    def _to_snapshots(videos) -> list[PluginVideoSnapshot]:
        from peewee import fn

        from src.common.media_formats import normalize_media_resolution
        from src.model import Media, VideoCollectionItem
        from src.service.videos.video_item_service import VideoItemService

        if not videos:
            return []
        video_ids = [video.id for video in videos]
        # 一页内批量聚合媒体统计、首条有效媒体与合集归属，避免逐个视频查询。
        stats = VideoItemService._media_stats(video_ids)
        first_media_ids = (
            Media.select(fn.MIN(Media.id))
            .where((Media.video_item.in_(video_ids)) & (Media.valid == True))
            .group_by(Media.video_item)
        )
        first_medias = {
            media.video_item_id: media
            for media in Media.select().where(Media.id.in_(first_media_ids))
        }
        collection_ids: dict[int, list[int]] = {}
        for link in (
            VideoCollectionItem.select(
                VideoCollectionItem.video_item, VideoCollectionItem.collection
            )
            .where(VideoCollectionItem.video_item.in_(video_ids))
            .order_by(VideoCollectionItem.collection.asc())
        ):
            collection_ids.setdefault(link.video_item_id, []).append(link.collection_id)
        snapshots = []
        for video in videos:
            media_count, has_playable = stats.get(video.id, (0, False))
            first_media = first_medias.get(video.id)
            snapshots.append(
                PluginVideoSnapshot(
                    video_id=video.id,
                    title=video.title,
                    summary=video.summary or "",
                    release_date=video.release_date,
                    media_count=media_count,
                    has_playable=has_playable,
                    duration_seconds=first_media.duration_seconds if first_media else 0,
                    file_size_bytes=first_media.file_size_bytes if first_media else 0,
                    resolution=(
                        normalize_media_resolution(first_media.resolution)
                        if first_media else None
                    ),
                    file_name=first_media.file_name if first_media else None,
                    collection_ids=tuple(collection_ids.get(video.id, ())),
                    created_at=video.created_at,
                    updated_at=video.updated_at,
                )
            )
        return snapshots

    def get(self, video_id: int) -> PluginVideoSnapshot | None:
        """按内部 id 读取视频快照；不存在返回 None。"""
        from src.model import VideoItem

        video = VideoItem.get_or_none(VideoItem.id == video_id)
        if video is None:
            return None
        return self._to_snapshots([video])[0]

    def list_page(self, *, after_id: int = 0, limit: int = 500) -> PluginVideoPage:
        """按 VideoItem.id 游标分页遍历全部普通视频。"""
        if after_id < 0:
            raise ValueError("after_id 不能小于 0")
        if not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1 到 1000 之间")

        from src.model import VideoItem

        rows = list(
            VideoItem.select()
            .where(VideoItem.id > after_id)
            .order_by(VideoItem.id)
            .limit(limit + 1)
        )
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        return PluginVideoPage(
            items=tuple(self._to_snapshots(page_rows)),
            next_cursor=page_rows[-1].id if has_more else None,
        )


class MediaApi:
    """``context.media``：按影片读取只读媒体快照。"""

    @staticmethod
    def _validate_positive_id(value: int, field_name: str) -> None:
        if type(value) is not int or value <= 0:
            raise ValueError(f"{field_name} 必须为正整数")

    @staticmethod
    def _to_snapshot(
        media,
        *,
        movie_id: int,
        movie_number: str,
    ) -> PluginMediaSnapshot:
        raw_video_info = media.video_info
        video_info = (
            MappingProxyType(dict(raw_video_info))
            if isinstance(raw_video_info, Mapping)
            else None
        )
        return PluginMediaSnapshot(
            media_id=media.id,
            movie_id=movie_id,
            movie_number=movie_number,
            library_id=media.library_id,
            library_name=media.library.name,
            provider_key=media.library.provider_key,
            file_name=media.file_name,
            resolution=media.resolution,
            file_size_bytes=media.file_size_bytes,
            duration_seconds=media.duration_seconds,
            valid=media.valid,
            video_info=video_info,
            download_task_id=media.download_task_id,
        )

    def list_for_movie(
        self,
        movie_id: int,
        *,
        library_id: int | None = None,
    ) -> tuple[PluginMediaSnapshot, ...]:
        """读取一部影片的全部媒体，可按媒体库过滤。"""
        self._validate_positive_id(movie_id, "movie_id")
        if library_id is not None:
            self._validate_positive_id(library_id, "library_id")

        from src.model import Media, MediaLibrary, Movie

        movie = Movie.get_or_none(Movie.id == movie_id)
        if movie is None:
            return ()
        query = (
            Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.movie == movie.movie_number)
            .order_by(Media.id.asc())
        )
        if library_id is not None:
            query = query.where(Media.library == library_id)
        return tuple(
            self._to_snapshot(
                media,
                movie_id=movie.id,
                movie_number=movie.movie_number,
            )
            for media in query
        )

    def presence_for_movies(
        self,
        movie_ids: Collection[int],
        *,
        library_id: int | None = None,
    ) -> Mapping[int, PluginMediaPresence]:
        """批量读取影片媒体存在性，避免插件逐部查询造成 N+1。"""
        movie_ids = tuple(dict.fromkeys(movie_ids))
        for movie_id in movie_ids:
            self._validate_positive_id(movie_id, "movie_id")
        if library_id is not None:
            self._validate_positive_id(library_id, "library_id")
        if not movie_ids:
            return MappingProxyType({})

        from src.model import Media, MediaLibrary, Movie

        movies = list(
            Movie.select(Movie.id, Movie.movie_number)
            .where(Movie.id.in_(movie_ids))
        )
        movie_by_number = {movie.movie_number: movie for movie in movies}
        items_by_movie_id: dict[int, list[PluginMediaSnapshot]] = {
            movie.id: [] for movie in movies
        }
        if movie_by_number:
            query = (
                Media.select(Media, MediaLibrary)
                .join(MediaLibrary)
                .where(Media.movie.in_(tuple(movie_by_number)))
                .order_by(Media.id.asc())
            )
            if library_id is not None:
                query = query.where(Media.library == library_id)
            for media in query:
                movie = movie_by_number.get(media.movie_number)
                if movie is None:
                    continue
                items_by_movie_id[movie.id].append(
                    self._to_snapshot(
                        media,
                        movie_id=movie.id,
                        movie_number=movie.movie_number,
                    )
                )

        return MappingProxyType({
            movie_id: PluginMediaPresence(
                has_any=bool(items),
                has_playable=any(item.valid for item in items),
                items=tuple(items),
            )
            for movie_id, items in items_by_movie_id.items()
        })

    def tags_for_movies(
        self,
        movie_ids: Collection[int],
    ) -> Mapping[int, tuple[str, ...]]:
        """批量读影片全部媒体上的标签名；每部请求的影片都给一条（没有标签就是空元组）。"""
        from src.model import Media, MediaMediaTag, MediaTag, Movie

        tags_by_movie: dict[int, set[str]] = {movie_id: set() for movie_id in movie_ids}
        if not tags_by_movie:
            return MappingProxyType({})

        rows = (
            MediaTag.select(Movie.id, MediaTag.name)
            .join(MediaMediaTag, on=(MediaMediaTag.tag == MediaTag.id))
            .join(Media, on=(MediaMediaTag.media == Media.id))
            .join(Movie, on=(Media.movie == Movie.movie_number))
            .where(Movie.id.in_(tuple(tags_by_movie)))
            .distinct()
            .tuples()
        )
        for movie_id, tag_name in rows:
            tags_by_movie[movie_id].add(tag_name)
        return MappingProxyType(
            {movie_id: tuple(sorted(names)) for movie_id, names in tags_by_movie.items()}
        )

    def add_tag(self, media_ids: Collection[int], tag_name: str) -> int:
        """给一批媒体打上已存在的媒体标签，返回这次新增了几条。

        标签不存在就报错（不自动创建）；已经打过的媒体跳过。
        """
        from src.api.exception.errors import ApiError
        from src.model import Media, MediaMediaTag, MediaTag, get_database
        from src.service.playback.operation_locks import (
            MEDIA_LOCK,
            MediaOperationBusy,
            media_operation_lock,
        )

        if not media_ids:
            return 0
        tag = MediaTag.get_or_none(MediaTag.name == tag_name.strip())
        if tag is None:
            raise ApiError(
                422,
                "plugin_media_tag_not_found",
                "媒体标签不存在",
                {"tag_name": tag_name},
            )

        media_id_list = [
            row.id
            for row in Media.select(Media.id).where(Media.id.in_(tuple(media_ids)))
        ]
        added = 0
        for media_id in media_id_list:
            try:
                with media_operation_lock(MEDIA_LOCK, media_id), get_database().atomic():
                    _, created = MediaMediaTag.get_or_create(media=media_id, tag=tag.id)
                    if created:
                        added += 1
            except MediaOperationBusy:
                continue
        return added


class PluginDownloadService:
    """``context.downloads``：按目标下载器调用宿主搜索与提交链路。"""

    @staticmethod
    def _validate_positive_id(value: int, field_name: str) -> None:
        if type(value) is not int or value <= 0:
            raise ValueError(f"{field_name} 必须为正整数")

    @staticmethod
    def _to_target(client) -> PluginDownloadTarget:
        from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY

        return PluginDownloadTarget(
            download_client_id=client.id,
            download_client_name=client.name,
            library_id=client.library_id,
            library_name=client.library.name,
            provider_key=client.library.provider_key,
            supported_source_kinds=tuple(
                sorted(
                    MEDIA_PROVIDER_REGISTRY.supported_source_kinds(
                        client.library.provider_key
                    )
                )
            ),
        )

    @classmethod
    def _to_candidate(cls, raw_candidate, client) -> PluginDownloadCandidate:
        if raw_candidate.resolved_client_id != client.id:
            from src.api.exception.errors import ApiError

            raise ApiError(
                500,
                "plugin_download_candidate_target_mismatch",
                "宿主搜索候选的目标下载器不一致",
            )
        target = cls._to_target(client)
        return PluginDownloadCandidate(
            source_uri=raw_candidate.source_uri,
            indexer_name=raw_candidate.indexer_name,
            indexer_kind=raw_candidate.indexer_kind,
            download_client_id=target.download_client_id,
            download_client_name=target.download_client_name,
            library_id=target.library_id,
            library_name=target.library_name,
            provider_key=target.provider_key,
            movie_number=raw_candidate.movie_number,
            title=raw_candidate.title,
            size_bytes=raw_candidate.size_bytes,
            seeders=raw_candidate.seeders,
        )

    def list_targets(self) -> tuple[PluginDownloadTarget, ...]:
        """按 ID 升序列出已配置下载器及媒体库目标，不返回连接配置。"""
        from src.model import DownloadClient, MediaLibrary

        clients = (
            DownloadClient.select(DownloadClient, MediaLibrary)
            .join(MediaLibrary)
            .order_by(DownloadClient.id.asc())
        )
        return tuple(self._to_target(client) for client in clients)

    def get_target(self, download_client_id: int) -> PluginDownloadTarget:
        """读取下载器当前关联的媒体库目标。"""
        self._validate_positive_id(download_client_id, "download_client_id")
        from src.service.transfers.downloads.common import require_client

        return self._to_target(require_client(download_client_id))

    def search_candidates(
        self,
        *,
        movie_number: str,
        download_client_id: int | None = None,
        indexer_kind: str | None = None,
    ) -> tuple[PluginDownloadCandidate, ...]:
        """可限定下载器；省略时沿用宿主索引器绑定路由，固定每条候选的目标。"""
        if download_client_id is not None:
            self._validate_positive_id(download_client_id, "download_client_id")
        from src.service.transfers.downloads.common import require_client
        from src.service.transfers.downloads.search_service import DownloadSearchService

        client = require_client(download_client_id) if download_client_id is not None else None
        raw_candidates = DownloadSearchService().search_candidates(
            movie_number=movie_number,
            indexer_kind=indexer_kind,
            download_client_id=download_client_id,
        )
        clients = {client.id: client} if client is not None else {}
        candidates = []
        for candidate in raw_candidates:
            target_id = client.id if client is not None else candidate.resolved_client_id
            if target_id not in clients:
                clients[target_id] = require_client(target_id)
            candidates.append(self._to_candidate(candidate, clients[target_id]))
        return tuple(candidates)

    def submit(
        self,
        *,
        movie_number: str,
        candidate: PluginDownloadCandidate,
    ) -> PluginDownloadResult:
        """提交宿主生成的候选，并拒绝已变更的下载目标。"""
        if not isinstance(candidate, PluginDownloadCandidate):
            raise TypeError("candidate 必须是 PluginDownloadCandidate")

        from src.api.exception.errors import ApiError
        from src.service.transfers.downloads.common import (
            require_client,
            validate_non_empty,
        )

        normalized_movie_number = validate_non_empty(
            movie_number,
            "invalid_download_request_movie_number",
            "movie_number cannot be empty",
        ).upper()
        from src.common.movie_numbers import normalize_movie_number

        if normalize_movie_number(candidate.movie_number) != normalize_movie_number(movie_number):
            raise ApiError(
                422,
                "plugin_download_candidate_movie_mismatch",
                "下载候选与影片番号不匹配",
            )

        client = require_client(candidate.download_client_id)
        if (
            client.library_id != candidate.library_id
            or client.library.provider_key != candidate.provider_key
        ):
            raise ApiError(
                409,
                "plugin_download_candidate_stale",
                "下载候选的媒体库或提供方已发生变化",
            )

        from src.schema.transfers.downloads import DownloadRequestCreateRequest
        from src.service.transfers.downloads.request_service import (
            DownloadRequestService,
        )

        response = DownloadRequestService().create_request(
            DownloadRequestCreateRequest(
                client_id=client.id,
                movie_number=normalized_movie_number,
                candidate={
                    "source_uri": candidate.source_uri,
                    "indexer_name": candidate.indexer_name,
                    "title": candidate.title,
                    "size_bytes": candidate.size_bytes,
                    "seeders": candidate.seeders,
                },
            )
        )
        return PluginDownloadResult(task_id=response.task.id, created=response.created)

    def submit_torrent(
        self,
        *,
        movie_number: str,
        torrent_bytes: bytes,
        title: str,
        download_client_id: int,
    ) -> PluginDownloadResult:
        """提交完整种子字节；目标 provider 必须原生支持，禁止降级为磁力。"""
        if not isinstance(torrent_bytes, bytes):
            raise TypeError("torrent_bytes 必须是 bytes")
        self._validate_positive_id(download_client_id, "download_client_id")

        from src.api.exception.errors import ApiError
        from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
        from src.service.transfers.downloads.common import (
            require_client,
            validate_non_empty,
        )
        from src.service.transfers.downloads.request_service import (
            DownloadRequestService,
        )

        normalized_movie_number = validate_non_empty(
            movie_number,
            "invalid_download_request_movie_number",
            "movie_number cannot be empty",
        )
        normalized_title = validate_non_empty(
            title,
            "invalid_download_request_candidate",
            "candidate title cannot be empty",
        )
        client = require_client(download_client_id)
        if not MEDIA_PROVIDER_REGISTRY.supports_torrent_bytes(
            client.library.provider_key
        ):
            raise ApiError(
                422,
                "plugin_torrent_bytes_unsupported",
                "目标下载器不支持种子文件提交",
                {
                    "download_client_id": client.id,
                    "provider_key": client.library.provider_key,
                },
            )

        response = DownloadRequestService().create_manual_request(
            client_id=client.id,
            media_kind="jav",
            torrent_bytes=torrent_bytes,
            movie_number=normalized_movie_number,
            display_name=normalized_title,
        )
        return PluginDownloadResult(task_id=response.task.id, created=response.created)

    def submit_source(
        self,
        *,
        movie_number: str,
        source_uri: str,
        source_kind: str,
        download_client_id: int,
        display_name: str | None = None,
    ) -> PluginDownloadResult:
        """把插件拿到的 ed2k / 磁力外链提交成下载任务；已有活跃任务就直接返回它。"""
        from src.api.exception.errors import ApiError
        from src.service.transfers.downloads.request_service import (
            DownloadRequestService,
        )

        active_task_id = self._active_task_id(movie_number)
        if active_task_id is not None:
            return PluginDownloadResult(task_id=active_task_id, created=False)

        try:
            response = DownloadRequestService().create_manual_request(
                client_id=download_client_id,
                media_kind="jav",
                source_uri=source_uri,
                source_kind=source_kind,
                movie_number=movie_number,
                display_name=display_name,
            )
        except ApiError as error:
            if error.code == "download_task_already_imported":
                details = error.details or {}
                if details.get("task_id") is not None:
                    return PluginDownloadResult(
                        task_id=int(details["task_id"]), created=False
                    )
            raise
        return PluginDownloadResult(task_id=response.task.id, created=response.created)

    def _active_task_id(self, movie_number: str) -> int | None:
        active_ids = [
            task.task_id for task in self.list_tasks([movie_number]) if task.is_active
        ]
        return active_ids[-1] if active_ids else None

    def list_tasks(
        self,
        movie_numbers: Collection[str],
    ) -> tuple[PluginDownloadTask, ...]:
        """按番号批量读下载任务；is_active 表示在跑，或者已完成但导入还没结束。"""
        from src.common.media_import_status import UNFINISHED_IMPORT_STATUSES
        from src.common.movie_numbers import normalize_movie_number
        from src.model import DownloadTask

        numbers = {normalize_movie_number(str(value)) for value in movie_numbers}
        if not numbers:
            return ()

        tasks = []
        for task in (
            DownloadTask.select()
            .where(DownloadTask.movie.in_(tuple(numbers)))
            .order_by(DownloadTask.id)
        ):
            is_active = task.state in ("queued", "downloading") or (
                task.state == "completed"
                and task.import_status in UNFINISHED_IMPORT_STATUSES
            )
            tasks.append(
                PluginDownloadTask(
                    task_id=task.id,
                    movie_number=str(task.movie),
                    state=str(task.state),
                    is_active=is_active,
                )
            )
        return tuple(tasks)


class SubscriptionApi:
    """``context.subscriptions``：订阅意图与宿主计算出的处理状态。"""

    @staticmethod
    def _to_snapshot(item) -> PluginSubscription:
        return PluginSubscription(
            movie_id=item.movie_id,
            movie_number=item.movie_number,
            title=item.title,
            status=item.status.value if hasattr(item.status, "value") else str(item.status),
            subscribed_at=item.subscribed_at,
            is_fresh=item.is_fresh,
            attempt_count=item.attempt_count,
            attempt_limit=item.attempt_limit,
            last_searched_at=item.last_searched_at,
            last_error=item.last_error,
            import_status=item.import_status,
            dead_download_task_count=item.dead_download_task_count,
            media_count=item.media_count,
        )

    def list(
        self,
        *,
        page: int = 1,
        page_size: int = 100,
        status: str = "all",
        sort: str = "subscribed_at:desc",
        search: str | None = None,
    ) -> PluginSubscriptionPage:
        from src.schema.catalog.subscriptions import (
            MovieSubscriptionSort,
            MovieSubscriptionStatus,
        )
        from src.service.catalog.movie_subscription_service import (
            MovieSubscriptionService,
        )

        try:
            parsed_status = MovieSubscriptionStatus(status)
            parsed_sort = MovieSubscriptionSort(sort)
        except ValueError as exc:
            raise ValueError(f"订阅筛选值无效: {exc}") from exc
        page_resource = MovieSubscriptionService.list_subscriptions(
            page=page,
            page_size=page_size,
            status=parsed_status,
            sort=parsed_sort,
            search=search,
        )
        return PluginSubscriptionPage(
            items=tuple(self._to_snapshot(item) for item in page_resource.items),
            page=page_resource.page,
            page_size=page_resource.page_size,
            total=page_resource.total,
        )

    def count_by_status(self) -> PluginSubscriptionStatusCounts:
        from src.service.catalog.movie_subscription_service import (
            MovieSubscriptionService,
        )

        resource = MovieSubscriptionService.count_by_status()
        return PluginSubscriptionStatusCounts(
            counts=MappingProxyType(resource.model_dump()),
        )

    def get(self, movie_id: int) -> PluginSubscription | None:
        if type(movie_id) is not int or movie_id <= 0:
            raise ValueError("movie_id 必须为正整数")
        from src.service.catalog.movie_subscription_service import (
            MovieSubscriptionService,
        )

        resource = MovieSubscriptionService.get_subscription(movie_id)
        return self._to_snapshot(resource) if resource is not None else None

    def subscribe(self, movie_number: str) -> None:
        from src.service.catalog.movie_service import MovieService

        MovieService.set_subscription(movie_number, True)

    def unsubscribe(self, movie_number: str) -> None:
        from src.service.catalog.movie_service import MovieService

        MovieService.unsubscribe_movie(movie_number)

    def reset_search(self, movie_ids: Collection[int] | None = None) -> int:
        from src.service.catalog.movie_subscription_search_state_service import (
            MovieSubscriptionSearchStateService,
        )

        if movie_ids is None:
            return MovieSubscriptionSearchStateService.reset()
        ids = tuple(dict.fromkeys(movie_ids))
        for movie_id in ids:
            if type(movie_id) is not int or movie_id <= 0:
                raise ValueError("movie_ids 必须是正整数")
        if not ids:
            return 0
        return MovieSubscriptionSearchStateService.reset(list(ids))


class NotificationApi:
    """``context.notifications``：创建插件通知并按插件隔离幂等键。"""

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    def _dedupe_key(self, key: str | None) -> str | None:
        if key is None:
            return None
        if not isinstance(key, str):
            raise TypeError("dedupe_key 必须是字符串")
        normalized = key.strip()
        if not normalized:
            raise ValueError("dedupe_key 不能为空")
        namespaced = f"plugin:{self._plugin_id}:{normalized}"
        if len(namespaced) > 255:
            raise ValueError("dedupe_key 过长")
        return namespaced

    def _to_snapshot(self, resource) -> PluginNotification:
        dedupe_key = resource.dedupe_key
        prefix = f"plugin:{self._plugin_id}:"
        if dedupe_key is not None and dedupe_key.startswith(prefix):
            dedupe_key = dedupe_key[len(prefix) :]
        return PluginNotification(
            notification_id=resource.id,
            category=resource.category,
            title=resource.title,
            content=resource.content,
            event_type=resource.event_type,
            dedupe_key=dedupe_key,
            resource_type=resource.resource_type,
            resource_id=resource.resource_id,
            created_at=resource.created_at,
            updated_at=resource.updated_at,
        )

    def _draft(
        self,
        *,
        category: str,
        title: str,
        content: str,
        event_type: str | None = None,
        dedupe_key: str | None = None,
        resource_type: str | None = None,
        resource_id: int | None = None,
        related_task_run_id: int | None = None,
        related_resource_type: str | None = None,
        related_resource_id: int | None = None,
    ):
        from src.service.system.activity.notifications import NotificationDraft

        return NotificationDraft(
            category=category,
            title=title,
            content=content,
            event_type=event_type,
            dedupe_key=self._dedupe_key(dedupe_key),
            resource_type=resource_type,
            resource_id=resource_id,
            related_task_run_id=related_task_run_id,
            related_resource_type=related_resource_type,
            related_resource_id=related_resource_id,
        )

    def create(
        self,
        *,
        category: str,
        title: str,
        content: str,
        event_type: str | None = None,
        dedupe_key: str | None = None,
        resource_type: str | None = None,
        resource_id: int | None = None,
        related_task_run_id: int | None = None,
        related_resource_type: str | None = None,
        related_resource_id: int | None = None,
    ) -> PluginNotification:
        from src.service.system.activity.notifications import NotificationService

        resource = NotificationService.create(
            self._draft(
                category=category,
                title=title,
                content=content,
                event_type=event_type,
                dedupe_key=dedupe_key,
                resource_type=resource_type,
                resource_id=resource_id,
                related_task_run_id=related_task_run_id,
                related_resource_type=related_resource_type,
                related_resource_id=related_resource_id,
            )
        )
        return self._to_snapshot(resource)

    def create_once(
        self,
        *,
        category: str,
        title: str,
        content: str,
        dedupe_key: str,
        event_type: str | None = None,
        resource_type: str | None = None,
        resource_id: int | None = None,
        related_task_run_id: int | None = None,
        related_resource_type: str | None = None,
        related_resource_id: int | None = None,
    ) -> PluginNotification:
        from src.service.system.activity.notifications import NotificationService

        resource = NotificationService.create_once(
            self._draft(
                category=category,
                title=title,
                content=content,
                event_type=event_type,
                dedupe_key=dedupe_key,
                resource_type=resource_type,
                resource_id=resource_id,
                related_task_run_id=related_task_run_id,
                related_resource_type=related_resource_type,
                related_resource_id=related_resource_id,
            )
        )
        return self._to_snapshot(resource)

    def resolve(self, dedupe_key: str) -> int:
        from src.service.system.activity.notifications import NotificationService

        namespaced_key = self._dedupe_key(dedupe_key)
        if namespaced_key is None:
            raise ValueError("dedupe_key 不能为空")
        return NotificationService.release_notification_dedupe_key(
            namespaced_key
        )

    def list(self, *, after_id: int = 0, limit: int = 100) -> tuple[PluginNotification, ...]:
        """按通知 ID 升序增量读取宿主通知；只读，不改变已读状态。"""
        from src.service.system.activity.notifications import NotificationService

        resources = NotificationService.list_notifications_after(
            after_id=after_id, limit=limit
        )
        return tuple(self._to_snapshot(resource) for resource in resources)


class CollectionApi:
    """``context.collections``：插件按 key 管理自己创建的三类合集，并可复用任意视频合集。"""

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    @staticmethod
    def _to_collection(collection_type: str, collection) -> PluginCollection:
        from src.model import MomentCollectionItem, PlaylistMovie, VideoCollectionItem

        if collection_type == "video":
            # 视频合集没有插件归属与 key：按名称复用，key 固定为空。
            member_count = VideoCollectionItem.select().where(
                VideoCollectionItem.collection == collection.id
            ).count()
            return PluginCollection(
                collection_type="video",
                collection_id=collection.id,
                key="",
                name=collection.name,
                description=collection.description,
                member_count=member_count,
            )
        if collection_type == "playlist":
            member_count = PlaylistMovie.select().where(
                PlaylistMovie.playlist == collection.id
            ).count()
        elif collection_type == "moment":
            member_count = MomentCollectionItem.select().where(
                MomentCollectionItem.collection == collection.id
            ).count()
        else:
            from src.service.collections.clip_collection_service import (
                ClipCollectionService,
            )

            member_count = ClipCollectionService._collection_overviews([collection.id])[0].get(
                collection.id, 0
            )
        return PluginCollection(
            collection_type=collection_type,
            collection_id=collection.id,
            key=collection.plugin_key,
            name=collection.name,
            description=collection.description,
            member_count=member_count,
        )

    def ensure_playlist(
        self, key: str, name: str, description: str | None = None
    ) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "playlist",
            PluginCollectionService.ensure_playlist(
                self._plugin_id, key, name, description
            ),
        )

    def set_playlist_movies(self, key: str, movie_numbers) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "playlist",
            PluginCollectionService.set_playlist_movies(
                self._plugin_id, key, movie_numbers
            ),
        )

    def ensure_moment(
        self, key: str, name: str, description: str | None = None
    ) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "moment",
            PluginCollectionService.ensure_moment(
                self._plugin_id, key, name, description
            ),
        )

    def set_moment_points(self, key: str, point_ids) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "moment",
            PluginCollectionService.set_moment_points(
                self._plugin_id, key, point_ids
            ),
        )

    def ensure_clip(
        self, key: str, name: str, description: str | None = None
    ) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "clip",
            PluginCollectionService.ensure_clip(
                self._plugin_id, key, name, description
            ),
        )

    def set_clip_clips(self, key: str, clip_ids) -> PluginCollection:
        from src.service.collections.plugin_collection_service import (
            PluginCollectionService,
        )

        return self._to_collection(
            "clip",
            PluginCollectionService.set_clip_clips(
                self._plugin_id, key, clip_ids
            ),
        )

    def ensure_video_collection(
        self, name: str, description: str | None = None
    ) -> PluginCollection:
        """按名称获取或创建视频合集；已存在的同名合集原样复用，不覆盖其字段。"""
        from src.service.videos.video_collection_service import (
            VideoCollectionService,
        )

        return self._to_collection(
            "video",
            VideoCollectionService.get_or_create_by_name(name, description),
        )

    @staticmethod
    def _resolve_video_collection(collection: int | str):
        from src.api.exception.errors import ApiError
        from src.model import VideoCollection

        if isinstance(collection, bool) or not isinstance(collection, (int, str)):
            raise TypeError("collection 必须是合集 id 或名称")
        if isinstance(collection, int):
            found = VideoCollection.get_or_none(VideoCollection.id == collection)
        else:
            name = collection.strip()
            if not name:
                raise ValueError("collection 名称不能为空")
            found = VideoCollection.get_or_none(VideoCollection.name == name)
        if found is None:
            raise ApiError(
                404,
                "video_collection_not_found",
                "视频合集不存在",
                {"collection": collection},
            )
        return found

    @staticmethod
    def _normalize_video_ids(video_ids) -> list[int]:
        normalized = list(dict.fromkeys(video_ids))
        if not normalized:
            raise ValueError("video_ids 不能为空")
        for video_id in normalized:
            if type(video_id) is not int or video_id <= 0:
                raise ValueError("video_ids 必须只包含正整数")
        return normalized

    def add_video_items(
        self, collection: int | str, video_ids
    ) -> PluginCollection:
        """把视频幂等加入指定合集；任一视频不存在时报 404。"""
        from src.api.exception.errors import ApiError
        from src.model import VideoItem
        from src.service.videos.video_collection_service import (
            VideoCollectionService,
        )

        target = self._resolve_video_collection(collection)
        normalized = self._normalize_video_ids(video_ids)
        existing = {
            row.id
            for row in VideoItem.select(VideoItem.id).where(
                VideoItem.id.in_(normalized)
            )
        }
        missing = [video_id for video_id in normalized if video_id not in existing]
        if missing:
            raise ApiError(
                404,
                "video_item_not_found",
                "视频不存在",
                {"video_ids": missing},
            )
        for video_id in normalized:
            VideoCollectionService.add_video(target.id, video_id)
        return self._to_collection("video", target)

    def remove_video_items(
        self, collection: int | str, video_ids
    ) -> PluginCollection:
        """把视频从合集移除；不存在的视频 id 静默跳过，幂等。"""
        from src.service.videos.video_collection_service import (
            VideoCollectionService,
        )

        target = self._resolve_video_collection(collection)
        normalized = self._normalize_video_ids(video_ids)
        VideoCollectionService.remove_videos(target.id, normalized)
        return self._to_collection("video", target)


class ImportApi:
    """``context.imports``：浏览媒体库 provider 存储并按其发起导入。"""

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id

    @staticmethod
    def _library(library: int | str):
        from src.api.exception.errors import ApiError
        from src.model import MediaLibrary

        if isinstance(library, bool) or not isinstance(library, (int, str)):
            raise TypeError("library 必须是媒体库 id 或名称")
        if isinstance(library, int):
            found = MediaLibrary.get_or_none(MediaLibrary.id == library)
        else:
            name = library.strip()
            if not name:
                raise ValueError("library 名称不能为空")
            found = MediaLibrary.get_or_none(MediaLibrary.name == name)
        if found is None:
            raise ApiError(
                404,
                "media_library_not_found",
                "媒体库不存在",
                {"library": library},
            )
        return found

    def list_libraries(self) -> tuple[PluginLibrary, ...]:
        """列出全部媒体库身份；不包含 provider 配置与凭据。"""
        from src.model import MediaLibrary

        return tuple(
            PluginLibrary(
                library_id=row.id,
                name=row.name,
                provider_key=row.provider_key,
            )
            for row in MediaLibrary.select().order_by(MediaLibrary.id)
        )

    def browse(
        self,
        *,
        library: int | str,
        parent_ref: dict[str, Any] | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> PluginBrowsePage:
        """浏览目标媒体库的 provider 存储；返回的 source_ref 可直接用于 enqueue。"""
        from src.schema.transfers.media_import import ImportBrowseRequest
        from src.service.transfers.imports.provider_browse_service import (
            ProviderBrowseService,
        )

        target = self._library(library)
        response = ProviderBrowseService.browse(
            ImportBrowseRequest(
                library_id=target.id,
                parent_ref=parent_ref,
                cursor=cursor,
                limit=limit,
            )
        )
        return PluginBrowsePage(
            entries=tuple(
                PluginBrowseEntry(
                    source_ref=dict(entry.source_ref),
                    name=entry.name,
                    entry_type=entry.entry_type,
                    size_bytes=entry.size_bytes,
                    modified_at=entry.modified_at,
                    is_video=entry.is_video,
                )
                for entry in response.entries
            ),
            next_cursor=response.next_cursor,
        )

    def enqueue(
        self,
        *,
        media_kind: str,
        library: int | str,
        source_ref: Mapping[str, Any],
        collection_id: int | None = None,
        source_disposition: str = "keep",
    ) -> PluginImportBatch:
        """按 provider 引用发起媒体库导入；导入复用宿主任务队列，同媒体库任务按 FIFO 排队。"""
        from src.schema.transfers.media_import import ImportRequest
        from src.service.transfers.shared.import_task_service import ImportTaskService

        target = self._library(library)
        if not isinstance(source_ref, Mapping) or not source_ref:
            raise ValueError("source_ref 必须是非空对象，且应来自 context.imports.browse")
        request = ImportRequest(
            media_kind=media_kind,
            library_id=target.id,
            source_ref=dict(source_ref),
            source_disposition=source_disposition,
            collection_id=collection_id,
        )
        accepted = ImportTaskService.enqueue(
            request,
            trigger_type="plugin",
            plugin_id=self._plugin_id,
        )
        return PluginImportBatch(
            task_run_id=accepted.task_run_id,
            task_key=accepted.task_key,
            state=accepted.state,
        )

    def get(self, task_run_id: int) -> PluginImportStatus | None:
        """读取本插件发起的导入任务状态；不属于本插件或不存在时返回 None。"""
        from src.model import BackgroundTaskRun
        from src.service.transfers.shared.import_task_service import (
            ImportTaskService,
        )

        task_run = BackgroundTaskRun.get_or_none(
            (BackgroundTaskRun.id == task_run_id)
            & (BackgroundTaskRun.task_key == ImportTaskService.TASK_KEY)
        )
        if task_run is None:
            return None
        params = task_run.params or {}
        if params.get("plugin_id") != self._plugin_id:
            return None
        summary = task_run.result_summary or {}
        return PluginImportStatus(
            task_run_id=task_run.id,
            state=task_run.state,
            imported_count=int(summary.get("imported_count") or 0),
            skipped_count=int(summary.get("skipped_count") or 0),
            failed_count=int(summary.get("failed_count") or 0),
            created_video_ids=tuple(
                int(video_id) for video_id in summary.get("created_video_ids") or ()
            ),
            movie_ids=tuple(
                int(item["id"])
                for item in summary.get("new_playable_movies") or ()
                if isinstance(item, dict) and item.get("id") is not None
            ),
            error_message=task_run.error_message,
        )


@dataclass(frozen=True, init=False)
class PluginContext:
    """插件上下文：配置只读、数据目录归插件所有、宿主能力按方法暴露。"""

    plugin_id: str
    settings: Mapping[str, Any]
    _data_dir: Path
    _plugin_root: Path | None

    def __init__(
        self,
        plugin_id: str,
        settings: Mapping[str, Any],
        data_dir: Path,
        plugin_root: Path | None = None,
    ):
        object.__setattr__(self, "plugin_id", plugin_id)
        object.__setattr__(self, "settings", settings)
        object.__setattr__(self, "_data_dir", Path(data_dir))
        object.__setattr__(
            self,
            "_plugin_root",
            Path(plugin_root) if plugin_root is not None else None,
        )

    def ensure_data_dir(self) -> Path:
        """确保插件数据目录存在并返回（``<root>/<plugin_id>/data``）。"""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        return self._data_dir

    @property
    def data_dir(self) -> Path:
        return self.ensure_data_dir()

    @property
    def i18n(self):
        """插件运行时文本翻译器；语言跟随当前请求/任务上下文。"""
        from src.plugins.i18n import PluginI18n

        return PluginI18n(self.plugin_id, self._plugin_root)

    @property
    def actors(self) -> ActorApi:
        """演员资料读写；身份及订阅字段只读。"""
        return ActorApi(self.plugin_id)

    @property
    def movies(self) -> MovieApi:
        """影片只读快照与受保护字段写入出口（v2-lite 契约 v2）。"""
        return MovieApi(self.plugin_id)

    @property
    def media(self) -> MediaApi:
        """媒体只读快照与按媒体库的存在性查询。"""
        return MediaApi()

    @property
    def downloads(self) -> PluginDownloadService:
        """按目标下载器搜索并提交下载候选。"""
        return PluginDownloadService()

    @property
    def imports(self) -> ImportApi:
        """浏览媒体库 provider 存储、发起导入并查询自己任务的结果。"""
        return ImportApi(self.plugin_id)

    @property
    def videos(self) -> VideoApi:
        """普通视频只读快照；合集成员管理见 ``context.collections``。"""
        return VideoApi()

    @property
    def subscriptions(self) -> SubscriptionApi:
        """订阅影片的状态查询与受控状态操作。"""
        return SubscriptionApi()

    @property
    def notifications(self) -> NotificationApi:
        """创建用户可见通知；dedupe key 自动带插件命名空间。"""
        return NotificationApi(self.plugin_id)

    @property
    def collections(self) -> CollectionApi:
        """管理插件自己按 key 创建的影片、时刻和片段合集。"""
        return CollectionApi(self.plugin_id)

    @property
    def subtitles(self) -> SubtitleApi:
        """字幕元信息、原始字节和内容指纹；不提供可写句柄。"""
        return SubtitleApi()

    @staticmethod
    def build_catalog_import_service():
        """构造目录导入服务。"""
        from src.service.catalog import CatalogImportService

        return CatalogImportService()

    def import_movie_by_number(
        self,
        movie_number: str,
        *,
        force_subscribed: bool = False,
    ) -> MovieSnapshot:
        """按启用元数据插件顺序导入；本地已存在则复用。

        返回不可变 MovieSnapshot（不暴露 ORM 对象）；插件要更新既有字段，必须
        重新取得 snapshot 并单独调用 ``context.movies.patch``。
        批量任务应复用同一个 importer，避免每个番号重复初始化图片服务。
        """
        importer = self.build_catalog_import_service()
        from src.service.catalog.metadata_source_service import MetadataSourceService

        movie, _created = MetadataSourceService.import_by_number(
            movie_number,
            importer,
            force_subscribed=force_subscribed,
        )
        return MovieApi._to_snapshot(movie)

    def list_existing_movie_numbers(self) -> set[str]:
        """主库全部影片番号的大写集合，供插件做 O(1) 存在性判定。"""
        from src.model import Movie

        return {
            (row[0] or "").upper()
            for row in Movie.select(Movie.movie_number).tuples()
        }

    def import_subtitle(
        self,
        movie_number: str,
        content: bytes,
        filename: str,
        language: str | None = None,
    ):
        """给影片写入一段字幕内容；统一处理扩展名校验、去重、落盘与登记。"""
        from src.service.catalog.subtitle_asset_service import SubtitleAssetService

        return SubtitleAssetService.import_subtitle_content(
            movie_number,
            content,
            filename,
            language=language,
        )

    def sync_ranking_sources(
        self,
        progress_callback=None,
    ) -> dict[str, int]:
        """同步当前插件声明的全部排行榜来源，返回统计 dict。"""
        from src.service.discovery.ranking_service import (
            RANKING_SOURCE_OWNERS,
            RankingSyncService,
        )

        source_keys = tuple(
            source_key
            for source_key, owner in RANKING_SOURCE_OWNERS.items()
            if owner == self.plugin_id
        )
        if not source_keys:
            raise RuntimeError(f"插件 {self.plugin_id} 未注册排行榜来源")
        return RankingSyncService().sync_all_rankings(
            progress_callback=progress_callback,
            source_keys=source_keys,
        )

    def sync_ranking_board(
        self,
        source_key: str,
        board_key: str,
        period: str | None = None,
    ) -> dict[str, int | str]:
        """同步单个榜单；source_key 必须是本插件声明的来源。"""
        from src.service.discovery.ranking_service import (
            RANKING_SOURCE_OWNERS,
            RankingSyncService,
        )

        if RANKING_SOURCE_OWNERS.get(source_key) != self.plugin_id:
            raise ValueError(
                f"排行榜来源 {source_key} 不属于插件 {self.plugin_id}"
            )
        return RankingSyncService().sync_board_period(
            source_key=source_key,
            board_key=board_key,
            period=period,
        )

    @staticmethod
    def get_task_logger(name: str):
        from src.scheduler.logging import get_task_logger

        return get_task_logger(name)
