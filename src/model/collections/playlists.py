import peewee

from src.common.constants import (
    FAVORITES_PLAYLIST_DESCRIPTION,
    FAVORITES_PLAYLIST_NAME,
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_RECENTLY_PLAYED,
    PLAYLIST_KIND_SMART,
    RECENTLY_PLAYED_PLAYLIST_DESCRIPTION,
    RECENTLY_PLAYED_PLAYLIST_NAME,
    SYSTEM_PLAYLIST_KINDS,
)
from src.model.base import BaseModel, JsonTextField
from src.model.catalog.movies import Movie
from src.model.mixins import TimestampedMixin

__all__ = [
    "FAVORITES_PLAYLIST_DESCRIPTION",
    "FAVORITES_PLAYLIST_NAME",
    "PLAYLIST_KIND_CUSTOM",
    "PLAYLIST_KIND_FAVORITES",
    "PLAYLIST_KIND_RECENTLY_PLAYED",
    "PLAYLIST_KIND_SMART",
    "RECENTLY_PLAYED_PLAYLIST_DESCRIPTION",
    "RECENTLY_PLAYED_PLAYLIST_NAME",
    "SYSTEM_PLAYLIST_KINDS",
    "Playlist",
    "PlaylistMovie",
]


class Playlist(TimestampedMixin, BaseModel):
    kind = peewee.CharField(max_length=64, default=PLAYLIST_KIND_CUSTOM, index=True)
    name = peewee.CharField(max_length=255, unique=True)
    description = peewee.TextField(default="")
    # 插件列表用稳定 key 管理自己的资源；宿主/用户创建的列表保持 NULL。
    owner_plugin_id = peewee.CharField(max_length=64, null=True)
    plugin_key = peewee.CharField(max_length=128, null=True)
    # 智能列表的筛选条件快照；自定义/系统列表保持 NULL。
    filter_json = JsonTextField(null=True)

    class Meta:
        table_name = "playlist"
        indexes = (("owner_plugin_id", "plugin_key"), True),


class PlaylistMovie(TimestampedMixin, BaseModel):
    playlist = peewee.ForeignKeyField(Playlist, backref="playlist_movies", on_delete="CASCADE")
    movie = peewee.ForeignKeyField(Movie, backref="playlist_movies", on_delete="CASCADE")

    class Meta:
        table_name = "playlist_movie"
        indexes = ((("playlist", "movie"), True),)
