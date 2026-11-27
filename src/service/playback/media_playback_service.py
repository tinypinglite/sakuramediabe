"""单媒体与合并分段的播放网关、播放模式追踪与预检服务。"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from fastapi import Request

from src.api.exception.errors import ApiError
from src.common import (
    build_signed_media_url,
    build_signed_merged_media_url,
    verify_media_signature,
    verify_merged_media_signature,
)
from src.model import Media, MediaLibrary, Movie
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    PlaybackContext,
    PlaybackDelivery,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.schema.catalog.movies import (
    MovieMergedPlaybackResource,
    MovieMergePlaybackCandidateResource,
)
from src.service.playback.provider_helpers import (
    library_handle_for,
    media_handle_for,
    provider_error,
)

_PLAYBACK_MODE_RESULT_TTL_SECONDS = 120.0
_PLAYBACK_MODE_RESULT_MAX_ENTRIES = 1024
_SUPPORTED_MERGED_FORMATS = frozenset({"mp4", "hls"})


@dataclass
class _PlaybackModeResult:
    mode: Literal["direct", "proxy"]
    recorded_at: float


class PlaybackModeTracker:
    """Bounded, short-lived results for one player's actual gateway request."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = _PLAYBACK_MODE_RESULT_TTL_SECONDS,
        max_entries: int = _PLAYBACK_MODE_RESULT_MAX_ENTRIES,
    ) -> None:
        self._clock = clock
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._results: OrderedDict[str, _PlaybackModeResult] = OrderedDict()

    def record(self, *, attempt_id: str, delivery: PlaybackDelivery) -> None:
        now = self._clock()
        self._discard_expired(now)
        self._results[attempt_id] = _PlaybackModeResult(
            mode="direct" if delivery == "redirect" else "proxy",
            recorded_at=now,
        )
        self._results.move_to_end(attempt_id)
        while len(self._results) > self._max_entries:
            self._results.popitem(last=False)

    def get(self, attempt_id: str) -> Literal["direct", "proxy"] | None:
        now = self._clock()
        self._discard_expired(now)
        result = self._results.get(attempt_id)
        if result is None:
            return None
        self._results.move_to_end(attempt_id)
        return result.mode

    def _discard_expired(self, now: float) -> None:
        expired_ids = [
            attempt_id
            for attempt_id, result in self._results.items()
            if now - result.recorded_at > self._ttl_seconds
        ]
        for attempt_id in expired_ids:
            self._results.pop(attempt_id, None)


_PLAYBACK_MODE_RESULTS = PlaybackModeTracker()


class MediaPlaybackService:
    """统一承载媒体播放、合并播放预检与网关分发逻辑。"""

    @staticmethod
    def get_playback_attempt_mode(
        attempt_id: str,
    ) -> Literal["direct", "proxy"] | None:
        return _PLAYBACK_MODE_RESULTS.get(attempt_id)

    @staticmethod
    def _require_merged_provider(library: MediaLibrary):
        library_handle = library_handle_for(library)
        try:
            bundle = MEDIA_PROVIDER_REGISTRY.require(library_handle.provider_key)
            playback_format = getattr(bundle, "merged_playback_format", None)
            if playback_format not in _SUPPORTED_MERGED_FORMATS:
                raise ApiError(422, "merged_playback_unavailable", "媒体提供方不支持合并播放")
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle)
        except ProviderUnavailableError as exc:
            raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
        except ProviderOperationError as exc:
            raise provider_error(exc, include_details=False) from exc
        return playback_format, storage

    @classmethod
    def _preflight_and_build_merged_url(
        cls,
        *,
        library: MediaLibrary,
        medias: Sequence[Media],
        playback_format: str,
    ) -> MovieMergedPlaybackResource:
        _format, storage = cls._require_merged_provider(library)
        preflight_merged_playback = getattr(storage, "preflight_merged_playback", None)
        if callable(preflight_merged_playback):
            try:
                preflight_merged_playback(
                    medias=tuple(media_handle_for(media) for media in medias)
                )
            except ProviderUnavailableError as exc:
                raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
            except ProviderOperationError as exc:
                raise provider_error(exc, include_details=False) from exc
        resource_path = "stream.mp4" if playback_format == "mp4" else "index.m3u8"
        return MovieMergedPlaybackResource(
            play_url=build_signed_merged_media_url(
                (media.id for media in medias), resource_path
            ),
        )

    @staticmethod
    def merge_playback_groups(
        movie: Movie,
    ) -> list[tuple[MediaLibrary, list[Media], str]]:
        media_items = list(
            Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.movie == movie)
            .order_by(Media.id)
        )
        groups: dict[int, tuple[MediaLibrary, list[Media]]] = {}
        for media in media_items:
            library = media.library
            entry = groups.get(library.id)
            if entry is None:
                groups[library.id] = (library, [media])
            else:
                entry[1].append(media)

        playable_groups: list[tuple[MediaLibrary, list[Media], str]] = []
        for library_id in sorted(groups):
            library, medias = groups[library_id]
            # 合并播放表示同库的完整分段集合；任一段失效时不能悄悄跳过它。
            if len(medias) < 2 or any(not media.valid for media in medias):
                continue
            bundle = MEDIA_PROVIDER_REGISTRY.require(library.provider_key)
            playback_format = getattr(bundle, "merged_playback_format", None)
            if playback_format not in _SUPPORTED_MERGED_FORMATS:
                continue
            playable_groups.append((library, medias, playback_format))
        return playable_groups

    @classmethod
    def merge_playback_candidates(
        cls, movie: Movie
    ) -> list[MovieMergePlaybackCandidateResource]:
        return [
            MovieMergePlaybackCandidateResource(
                library_id=library.id,
                library_name=library.name,
                provider_key=library.provider_key,
                segment_count=len(medias),
            )
            for library, medias, _playback_format in cls.merge_playback_groups(movie)
        ]

    @classmethod
    def get_merged_playback(
        cls,
        movie: Movie,
        library_id: int,
        *,
        media_ids: list[int] | None = None,
    ) -> MovieMergedPlaybackResource:
        if media_ids is not None:
            return cls._get_selected_merged_playback(
                movie=movie,
                library_id=library_id,
                media_ids=media_ids,
            )
        for library, medias, playback_format in cls.merge_playback_groups(movie):
            if library.id == library_id:
                return cls._preflight_and_build_merged_url(
                    library=library,
                    medias=medias,
                    playback_format=playback_format,
                )
        raise ApiError(422, "merged_playback_unavailable", "该媒体库不支持合并播放")

    @classmethod
    def _get_selected_merged_playback(
        cls,
        *,
        movie: Movie,
        library_id: int,
        media_ids: list[int],
    ) -> MovieMergedPlaybackResource:
        if len(media_ids) < 2:
            raise ApiError(
                422,
                "merged_playback_need_at_least_two",
                "合并播放至少需要 2 个分段",
            )
        if len(set(media_ids)) != len(media_ids):
            raise ApiError(422, "invalid_merged_playback", "合并播放分段不可重复")

        media_by_id = {
            media.id: media
            for media in Media.select(Media, MediaLibrary)
            .join(MediaLibrary)
            .where(Media.movie == movie, Media.id.in_(media_ids))
        }
        if len(media_by_id) != len(media_ids):
            raise ApiError(404, "media_not_found", "部分媒体不存在")
        medias = [media_by_id[media_id] for media_id in media_ids]
        if any(not media.valid for media in medias):
            raise ApiError(422, "merged_playback_unavailable", "合并分段存在无效媒体")
        if any(media.library_id != library_id for media in medias):
            raise ApiError(
                422,
                "merged_playback_cross_library",
                "合并分段必须来自同一媒体库",
            )

        library = medias[0].library
        playback_format, _storage = cls._require_merged_provider(library)
        return cls._preflight_and_build_merged_url(
            library=library,
            medias=medias,
            playback_format=playback_format,
        )

    @classmethod
    async def play_media(
        cls,
        *,
        request: Request,
        media_id: int,
        resource_path: str,
        expires: int,
        signature: str,
        delivery: PlaybackDelivery | None = None,
        playback_attempt_id: str | None = None,
    ):
        normalized_path = verify_media_signature(media_id, resource_path, expires, signature)
        media = Media.get_or_none(Media.id == media_id)
        if media is None:
            raise ApiError(404, "media_not_found", "媒体不存在")
        library = media.library
        if library is None:
            raise ApiError(404, "media_library_not_found", "媒体库不存在")
        library_handle = library_handle_for(library)
        media_handle = media_handle_for(media)
        try:
            bundle = MEDIA_PROVIDER_REGISTRY.require(library_handle.provider_key)
            effective_delivery: PlaybackDelivery = delivery or bundle.playback_deliveries[0]
            if effective_delivery not in bundle.playback_deliveries:
                raise ApiError(
                    422,
                    "provider_playback_delivery_unsupported",
                    "媒体提供方不支持该播放方式",
                )
            storage = MEDIA_PROVIDER_REGISTRY.storage_for(library_handle)
        except ProviderUnavailableError as exc:
            raise ApiError(503, "provider_not_installed", "媒体提供方未安装") from exc
        except ProviderOperationError as exc:
            raise provider_error(exc, include_details=False) from exc

        context = PlaybackContext(
            request=request,
            resource_path=normalized_path,
            delivery=effective_delivery,
            url_for=lambda path: build_signed_media_url(
                media.id, path, delivery=effective_delivery
            ),
        )
        try:
            response = await storage.handle_playback(
                media=media_handle,
                context=context,
            )
        except ProviderOperationError as exc:
            raise provider_error(exc, include_details=False) from exc
        if playback_attempt_id is not None and not normalized_path:
            _PLAYBACK_MODE_RESULTS.record(
                attempt_id=playback_attempt_id,
                delivery=effective_delivery,
            )
        return response

    @classmethod
    async def play_merged_media(
        cls,
        *,
        request: Request,
        resource_path: str,
        ordered_ids: tuple[int, ...],
        expires: int,
        signature: str,
    ):
        normalized_path = verify_merged_media_signature(
            ordered_ids, resource_path, expires, signature
        )
        media_by_id = {
            media.id: media
            for media in Media.select(Media).where(Media.id.in_(ordered_ids))
        }
        if len(media_by_id) != len(ordered_ids):
            raise ApiError(404, "media_not_found", "部分媒体不存在")
        medias = tuple(media_by_id[media_id] for media_id in ordered_ids)
        if any(not media.valid for media in medias):
            raise ApiError(422, "merged_playback_unavailable", "合并分段存在无效媒体")
        movie_numbers = {media.movie_number for media in medias}
        if len(movie_numbers) != 1 or None in movie_numbers:
            raise ApiError(422, "merged_playback_cross_movie", "合并分段必须属于同一部影片")
        library_ids = {media.library_id for media in medias}
        if len(library_ids) != 1 or None in library_ids:
            raise ApiError(422, "merged_playback_cross_library", "合并分段必须来自同一媒体库")
        library = medias[0].library
        if library is None:
            raise ApiError(404, "media_library_not_found", "媒体库不存在")
        _playback_format, storage = cls._require_merged_provider(library)

        handle_merged_playback = getattr(storage, "handle_merged_playback", None)
        if not callable(handle_merged_playback):
            raise ApiError(422, "merged_playback_unavailable", "媒体提供方不支持合并播放")
        context = PlaybackContext(
            request=request,
            resource_path=normalized_path,
            delivery="proxy",
            url_for=lambda path: build_signed_merged_media_url(ordered_ids, path),
        )
        try:
            return await handle_merged_playback(
                medias=tuple(media_handle_for(media) for media in medias),
                context=context,
            )
        except ProviderOperationError as exc:
            raise provider_error(exc, include_details=False) from exc
