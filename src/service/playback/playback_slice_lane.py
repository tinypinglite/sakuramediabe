"""统一上游定长切片车道、进程内 LRU 缓存与 HTTP Range 代理响应。

把 ``local`` / ``cloud115`` / ``guangyapan`` 的代理播放收口到同一条单/有界并发车道：
- 按 ``media_id`` 隔离车道与 32 MiB 统一 LRU 切片缓存，全局最多保活 4 个活跃条目，
  空闲 300 秒自动回收；
- 支持 Progressive Tee（边收边吐 + 在飞复用）、音频切片优先插队与优雅排空保活；
- 对 ``.mp4`` / ``.mov`` / ``.m4v`` 首次代理时按 64 MiB 阈值做内存级探测，异常则无缝
  切换为虚拟重交错 MP4 布局（不改原文件、不落盘）。
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx
from loguru import logger
from starlette.responses import Response, StreamingResponse

from src.plugins.provider_protocol import (
    HttpUrlPlaybackSource,
    LocalFilePlaybackSource,
    MediaHandle,
    PlaybackContext,
    PlaybackLanePolicy,
    PlaybackResolvedUrl,
    PlaybackSource,
    ProviderOperationError,
)
from src.service.playback.virtual_mp4_interleave import (
    PlaybackSliceRole,
    VirtualMp4Layout,
    VirtualRangeSegment,
    is_mp4_interleave_candidate,
    probe_and_build_virtual_mp4,
)

ACTIVE_MEDIA_MAX_ENTRIES = 4
ACTIVE_MEDIA_IDLE_TTL_SECONDS = 300.0
DOWNSTREAM_CHUNK_BYTES = 256 * 1024
LOCAL_READ_CHUNK_BYTES = 256 * 1024

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RATE_LIMIT_BODY_SNIPPET_BYTES = 512
_RATE_LIMIT_CIRCUIT_BREAKER_MULTIPLIER = 4.0
_RANGE_HEADER_PATTERN = re.compile(r"^bytes=(\d*)-(\d*)$")
_CONTENT_RANGE_PATTERN = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$")
_NOT_SATISFIABLE_TOTAL_PATTERN = re.compile(r"^bytes\s+\*/(\d+)$")
_EXPOSE_HEADERS = (
    "content-type, accept-ranges, content-length, content-range, content-encoding"
)
_GENERIC_CONTENT_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})
_ERROR_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/problem+json",
        "text/html",
        "text/plain",
        "application/xml",
        "text/xml",
    }
)
_VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".mts": "video/mp2t",
    ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv",
    ".flv": "video/x-flv",
    ".f4v": "video/x-flv",
    ".m4v": "video/x-m4v",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}


def _normalize_content_type(value: str | None) -> str | None:
    if not value:
        return None
    main = value.split(";", 1)[0].strip().lower()
    return main or None


def _is_error_content_type(value: str | None) -> bool:
    main = _normalize_content_type(value)
    return main is not None and main in _ERROR_CONTENT_TYPES


def _usable_media_content_type(value: str | None) -> str | None:
    main = _normalize_content_type(value)
    if main is None or main in _GENERIC_CONTENT_TYPES or main in _ERROR_CONTENT_TYPES:
        return None
    return main


class RangeNotSatisfiableError(Exception):
    def __init__(self, total: int) -> None:
        super().__init__(f"range not satisfiable for total={total}")
        self.total = total


class UpstreamRateLimitedError(Exception):
    pass


class ProxyTimeoutError(Exception):
    pass


class SliceCancelledError(Exception):
    pass


class UpstreamRangeError(Exception):
    pass


@dataclass(slots=True)
class _CachedSlice:
    start: int
    data: bytes
    role: PlaybackSliceRole = ""

    @property
    def end(self) -> int:
        return self.start + len(self.data) - 1


class MediaSliceCache:
    """单 ``media_id`` 统一 LRU 切片缓存（命中移至 MRU 尾，超容淘汰 LRU 头）。"""

    def __init__(self, capacity_bytes: int) -> None:
        self.capacity_bytes = capacity_bytes
        self._entries: list[_CachedSlice] = []
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def find_covering(self, offset: int) -> _CachedSlice | None:
        best_index = -1
        best_end = -1
        for idx, entry in enumerate(self._entries):
            if entry.start <= offset <= entry.end and entry.end > best_end:
                best_end = entry.end
                best_index = idx
        if best_index < 0:
            return None
        matched = self._entries.pop(best_index)
        self._entries.append(matched)
        return matched

    def next_cached_start_after(self, offset: int) -> int | None:
        nearest: int | None = None
        for entry in self._entries:
            if entry.start > offset and (nearest is None or entry.start < nearest):
                nearest = entry.start
        return nearest

    def put(
        self, start: int, data: bytes, *, role: PlaybackSliceRole = ""
    ) -> None:
        length = len(data)
        if length <= 0 or self.capacity_bytes <= 0 or length > self.capacity_bytes:
            return
        end = start + length - 1
        kept: list[_CachedSlice] = []
        for entry in self._entries:
            if entry.start >= start and entry.end <= end:
                self._total_bytes -= len(entry.data)
            else:
                kept.append(entry)
        kept.append(_CachedSlice(start=start, data=data, role=role))
        self._entries = kept
        self._total_bytes += length
        while self._total_bytes > self.capacity_bytes and self._entries:
            evict_index = 0
            if role == "v" and len(self._entries) > 1:
                non_audio = next(
                    (
                        idx
                        for idx in range(len(self._entries) - 1)
                        if self._entries[idx].role != "a"
                    ),
                    None,
                )
                if non_audio is not None:
                    evict_index = non_audio
            removed = self._entries.pop(evict_index)
            self._total_bytes -= len(removed.data)

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0


async def _wait_future_or_cancel(
    waiter: asyncio.Future[None], cancel_event: asyncio.Event
) -> None:
    if cancel_event.is_set() or waiter.done():
        return
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        await asyncio.wait(
            {waiter, cancel_task}, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
        try:
            await cancel_task
        except asyncio.CancelledError:
            pass


class InFlightSlice:
    """在飞定长切片（Progressive Tee）：边收边唤醒并发读取者。"""

    def __init__(
        self,
        *,
        start: int,
        requested_end: int,
        role: PlaybackSliceRole,
        cacheable: bool,
    ) -> None:
        self.start = start
        self.requested_end = requested_end
        self.role = role
        self.cacheable = cacheable
        self.headers_resolved = False
        self.actual_end = -1
        self.total_length = 0
        self.content_type: str | None = None
        self.received = 0
        self.is_done = False
        self.error: BaseException | None = None
        self.active_consumers = 0
        self.on_zero_consumers: Callable[[], None] | None = None
        self.on_consumer_attached: Callable[[], None] | None = None

        self._buffer = bytearray()
        self._headers_waiter: asyncio.Future[None] | None = None
        self._progress_waiter: asyncio.Future[None] | None = None

    @property
    def effective_end(self) -> int:
        return self.actual_end if self.headers_resolved else self.requested_end

    def attach(self) -> Callable[[], None]:
        self.active_consumers += 1
        if self.on_consumer_attached is not None:
            self.on_consumer_attached()
        detached = False

        def detach() -> None:
            nonlocal detached
            if detached:
                return
            detached = True
            if self.active_consumers > 0:
                self.active_consumers -= 1
            if (
                self.active_consumers == 0
                and not self.is_done
                and self.on_zero_consumers is not None
            ):
                self.on_zero_consumers()

        return detach

    def resolve_headers(
        self,
        *,
        actual_end: int,
        total_length: int,
        content_type: str | None,
    ) -> None:
        if self.headers_resolved or self.is_done:
            return
        if actual_end < self.start:
            self.fail(SliceCancelledError())
            return
        self.actual_end = actual_end
        self.total_length = total_length
        self.content_type = content_type
        self.headers_resolved = True
        self._signal_waiter("_headers_waiter")

    def append_chunk(self, chunk: bytes) -> None:
        if self.is_done or not chunk:
            return
        expected = self.actual_end - self.start + 1
        remaining = expected - self.received
        if remaining <= 0:
            return
        take = min(remaining, len(chunk))
        self._buffer.extend(chunk[:take])
        self.received += take
        self._signal_waiter("_progress_waiter")

    def complete_body(self) -> None:
        self._finish(None)

    def fail(self, error: BaseException) -> None:
        self._finish(error)

    def _finish(self, error: BaseException | None) -> None:
        if self.is_done:
            return
        if self.error is None:
            self.error = error
        self.is_done = True
        self._signal_waiter("_headers_waiter")
        self._signal_waiter("_progress_waiter")

    def take_completed_bytes(self) -> bytes:
        if not self.is_done or self.error is not None:
            raise RuntimeError("slice is not completed")
        return bytes(self._buffer)

    def _ensure_waiter(self, attr: str) -> asyncio.Future[None]:
        waiter: asyncio.Future[None] | None = getattr(self, attr)
        if waiter is None or waiter.done():
            waiter = asyncio.get_running_loop().create_future()
            setattr(self, attr, waiter)
        return waiter

    def _signal_waiter(self, attr: str) -> None:
        waiter: asyncio.Future[None] | None = getattr(self, attr)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)
        setattr(self, attr, None)

    async def wait_for_headers(self, cancel_event: asyncio.Event) -> None:
        if cancel_event.is_set():
            raise SliceCancelledError()
        while not self.headers_resolved and not self.is_done and self.error is None:
            waiter = self._ensure_waiter("_headers_waiter")
            await _wait_future_or_cancel(waiter, cancel_event)
            if cancel_event.is_set():
                raise SliceCancelledError()
        if cancel_event.is_set():
            raise SliceCancelledError()
        if self.error is not None:
            raise self.error
        if not self.headers_resolved:
            raise SliceCancelledError()

    async def read_chunk_at(
        self,
        file_offset: int,
        *,
        max_end: int,
        cancel_event: asyncio.Event,
    ) -> bytes | None:
        if cancel_event.is_set():
            raise SliceCancelledError()
        local_start = file_offset - self.start
        local_limit = min(max_end, self.actual_end) - self.start + 1
        if local_start < 0 or local_start >= local_limit:
            return None
        while self.received <= local_start and not self.is_done:
            waiter = self._ensure_waiter("_progress_waiter")
            await _wait_future_or_cancel(waiter, cancel_event)
            if cancel_event.is_set():
                raise SliceCancelledError()
        if self.received > local_start:
            local_end = min(self.received, local_limit)
            return bytes(self._buffer[local_start:local_end])
        if self.error is not None:
            raise self.error
        return None


@dataclass(slots=True)
class _Transfer:
    slice: InFlightSlice
    slot: _LaneSlot
    aborted: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    finished: bool = False
    socket_in_flight: bool = False
    socket_broken: bool = False
    drain_handle: asyncio.TimerHandle | None = None
    abort_reason: BaseException | None = None

    def cancel_drain(self) -> None:
        if self.drain_handle is not None:
            self.drain_handle.cancel()
            self.drain_handle = None

    def finish(self) -> None:
        self.finished = True
        self.cancel_drain()

    def abort(self, reason: BaseException) -> None:
        if self.cancelled or self.finished:
            return
        self.cancelled = True
        self.abort_reason = reason
        self.cancel_drain()
        if self.socket_in_flight:
            self.socket_broken = True
        self.aborted.set()
        self.slice.fail(reason)


class _LaneSlot:
    def __init__(self, policy: PlaybackLanePolicy) -> None:
        self.policy = policy
        self.busy = False
        self.active_transfer: _Transfer | None = None
        self.task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None

    def ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = self.policy.upstream_timeout_seconds
            self._client = httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=1,
                    max_keepalive_connections=1,
                    keepalive_expiry=self.policy.idle_connection_timeout_seconds,
                ),
                timeout=httpx.Timeout(timeout),
                trust_env=False,
                follow_redirects=False,
            )
        return self._client

    def detach_client(self) -> httpx.AsyncClient | None:
        client = self._client
        self._client = None
        return client


def _parse_content_range(value: str | None) -> tuple[int, int, int | None] | None:
    if not value:
        return None
    match = _CONTENT_RANGE_PATTERN.fullmatch(value.strip())
    if match is None:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total_text = match.group(3)
    total = None if total_text == "*" else int(total_text)
    if end < start:
        return None
    return start, end, total


def _open_local_fd(path: os.PathLike[str] | str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags)


def _read_local_chunk(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


class MediaSliceLane:
    """单个 ``media_id`` 的上游定长切片调度器与共享内存缓存。"""

    def __init__(
        self,
        *,
        media_id: int,
        source: PlaybackSource,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.media_id = media_id
        self.source = source
        self.policy = source.policy
        self._clock = clock
        self.cache = MediaSliceCache(self.policy.cache_capacity_bytes)
        if isinstance(source, LocalFilePlaybackSource):
            self.total_length: int | None = max(0, source.file_size)
        else:
            self.total_length = (
                source.file_size if source.file_size and source.file_size > 0 else None
            )
        self.content_type: str | None = _usable_media_content_type(source.content_type)

        self._slots = [
            _LaneSlot(self.policy) for _ in range(max(1, self.policy.max_concurrent_requests))
        ]
        self._queue: deque[InFlightSlice] = deque()
        self._in_flight: list[InFlightSlice] = []
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._resolve_lock = asyncio.Lock()
        self._resolve_generation = 0
        self._resolved: PlaybackResolvedUrl | None = None
        self._resolved_url: str | None = None
        self._consecutive_rate_limit_hits = 0
        self._rate_limit_backoff_until: float | None = None
        self._rate_limited_until: float | None = None
        self._closed = False

    def _schedule_client_close(self, client: httpx.AsyncClient | None) -> None:
        if client is None:
            return
        task = asyncio.create_task(self._close_client_quietly(client))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    @staticmethod
    async def _close_client_quietly(client: httpx.AsyncClient) -> None:
        try:
            await client.aclose()
        except Exception:
            pass

    def _clear_rate_limit_state(self) -> None:
        self._consecutive_rate_limit_hits = 0
        self._rate_limit_backoff_until = None
        self._rate_limited_until = None

    def check_circuit_breaker(self) -> None:
        if self._rate_limited_until is None:
            return
        if self._clock() < self._rate_limited_until:
            raise UpstreamRateLimitedError("upstream circuit breaker open")
        self._rate_limited_until = None
        self._consecutive_rate_limit_hits = 0

    def _record_rate_limit_hit(self, attempt: int) -> float:
        hits = self._consecutive_rate_limit_hits + 1
        self._consecutive_rate_limit_hits = hits
        logger.warning(
            "上游播放触发限流保护 media_id={} hit={}/{}",
            self.media_id,
            hits,
            self.policy.max_attempts,
        )
        backoff_base = self.policy.rate_limit_backoff_seconds
        if hits >= self.policy.max_attempts:
            self._consecutive_rate_limit_hits = 0
            self._rate_limit_backoff_until = None
            if backoff_base > 0:
                self._rate_limited_until = (
                    self._clock() + backoff_base * _RATE_LIMIT_CIRCUIT_BREAKER_MULTIPLIER
                )
            raise UpstreamRateLimitedError("upstream rate limited")
        delay = backoff_base * hits if backoff_base > 0 else self.policy.retry_delay_seconds
        if delay > 0:
            self._rate_limit_backoff_until = self._clock() + delay
        if attempt >= self.policy.max_attempts:
            raise UpstreamRateLimitedError("upstream rate limited")
        return delay

    def acquire_slice(
        self,
        *,
        start: int,
        end: int,
        role: PlaybackSliceRole,
        cacheable: bool = True,
    ) -> tuple[InFlightSlice, Callable[[], None]]:
        if self._closed:
            raise SliceCancelledError()
        for existing in self._in_flight:
            if (
                not existing.is_done
                and existing.error is None
                and (existing.cacheable or not cacheable)
                and existing.start <= start <= existing.effective_end
            ):
                return existing, existing.attach()

        slice_obj = InFlightSlice(
            start=start,
            requested_end=end,
            role=role,
            cacheable=cacheable,
        )
        self._in_flight.append(slice_obj)
        detach = slice_obj.attach()
        if role == "a":
            # 音频切片体积小、寿命长，排队时优先于视频切片。
            self._queue.appendleft(slice_obj)
        else:
            self._queue.append(slice_obj)
        self._pump_queue()
        return slice_obj, detach

    def _prune_queue(self) -> None:
        if not self._queue:
            return
        kept: deque[InFlightSlice] = deque()
        for slice_obj in self._queue:
            if slice_obj.active_consumers == 0:
                if slice_obj in self._in_flight:
                    self._in_flight.remove(slice_obj)
                slice_obj.fail(SliceCancelledError())
            else:
                kept.append(slice_obj)
        self._queue = kept

    def _pump_queue(self) -> None:
        if self._closed:
            return
        self._prune_queue()
        for slot in self._slots:
            if not self._queue:
                break
            if slot.busy:
                continue
            slice_obj = self._queue.popleft()
            slot.busy = True
            task = asyncio.create_task(self._run_slice(slot, slice_obj))
            slot.task = task

    async def _run_slice(self, slot: _LaneSlot, slice_obj: InFlightSlice) -> None:
        if self._closed or slice_obj.active_consumers == 0:
            if slice_obj in self._in_flight:
                self._in_flight.remove(slice_obj)
            slice_obj.fail(SliceCancelledError())
            slot.busy = False
            slot.task = None
            self._pump_queue()
            return

        transfer = _Transfer(slice=slice_obj, slot=slot)
        slot.active_transfer = transfer
        loop = asyncio.get_running_loop()

        def schedule_graceful_drain() -> None:
            if transfer.cancelled or transfer.finished or slice_obj.is_done:
                return
            drain_seconds = self.policy.graceful_drain_seconds
            if not slice_obj.headers_resolved or drain_seconds <= 0:
                transfer.abort(SliceCancelledError())
                return
            if transfer.drain_handle is None:
                def on_drain_timeout() -> None:
                    transfer.drain_handle = None
                    if slice_obj.active_consumers == 0 and not slice_obj.is_done:
                        transfer.abort(SliceCancelledError())

                transfer.drain_handle = loop.call_later(drain_seconds, on_drain_timeout)

        slice_obj.on_consumer_attached = transfer.cancel_drain
        slice_obj.on_zero_consumers = schedule_graceful_drain
        if slice_obj.active_consumers == 0:
            schedule_graceful_drain()

        try:
            if isinstance(self.source, LocalFilePlaybackSource):
                await self._run_local_transfer(transfer, self.source)
            else:
                await self._run_http_transfer(transfer, self.source)

            if (
                slice_obj.cacheable
                and not transfer.cancelled
                and slice_obj.error is None
                and not self._closed
            ):
                self.cache.put(
                    slice_obj.start,
                    slice_obj.take_completed_bytes(),
                    role=slice_obj.role,
                )
        except BaseException as exc:
            if not isinstance(exc, Exception):
                slice_obj.fail(SliceCancelledError())
                raise
            slice_obj.fail(exc)
        finally:
            slice_obj.on_zero_consumers = None
            slice_obj.on_consumer_attached = None
            transfer.finish()
            if slice_obj in self._in_flight:
                self._in_flight.remove(slice_obj)
            slot.active_transfer = None
            slot.task = None
            if transfer.socket_broken:
                self._schedule_client_close(slot.detach_client())
            slot.busy = False
            self._pump_queue()

    async def _run_local_transfer(
        self, transfer: _Transfer, source: LocalFilePlaybackSource
    ) -> None:
        slice_obj = transfer.slice
        total = source.file_size
        if slice_obj.start >= total:
            raise RangeNotSatisfiableError(total)
        actual_end = min(slice_obj.requested_end, total - 1)
        self.total_length = total
        usable_ct = _usable_media_content_type(source.content_type)
        if usable_ct is not None:
            self.content_type = usable_ct
        slice_obj.resolve_headers(
            actual_end=actual_end,
            total_length=total,
            content_type=self.content_type,
        )
        expected = actual_end - slice_obj.start + 1
        try:
            fd = await asyncio.to_thread(_open_local_fd, source.file_path)
            try:
                offset = slice_obj.start
                remaining = expected
                while remaining > 0 and not transfer.cancelled and not slice_obj.is_done:
                    if transfer.aborted.is_set():
                        break
                    chunk = await asyncio.to_thread(
                        _read_local_chunk,
                        fd,
                        offset,
                        min(LOCAL_READ_CHUNK_BYTES, remaining),
                    )
                    if not chunk:
                        break
                    slice_obj.append_chunk(chunk)
                    offset += len(chunk)
                    remaining -= len(chunk)
                if not transfer.cancelled and slice_obj.error is None:
                    if slice_obj.received < expected:
                        slice_obj.fail(UpstreamRangeError("local file ended early"))
                    else:
                        slice_obj.complete_body()
            finally:
                await asyncio.to_thread(os.close, fd)
        except OSError as exc:
            raise UpstreamRangeError(f"local file read error: {type(exc).__name__}") from exc

    async def _sleep_or_abort(self, transfer: _Transfer, delay: float) -> None:
        if delay <= 0 or transfer.cancelled or self._closed:
            return
        try:
            await asyncio.wait_for(transfer.aborted.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def _resolve_http_url(
        self,
        source: HttpUrlPlaybackSource,
        *,
        force_refresh: bool,
        stale_generation: int | None = None,
    ) -> tuple[PlaybackResolvedUrl, str, int]:
        async with self._resolve_lock:
            now = time.time()
            expired = (
                self._resolved is not None
                and self._resolved.expires_at is not None
                and self._resolved.expires_at > 0
                and self._resolved.expires_at - 30.0 <= now
            )
            can_reuse_refreshed = (
                force_refresh
                and stale_generation is not None
                and stale_generation != self._resolve_generation
                and self._resolved is not None
                and not expired
            )
            should_refresh = (
                self._resolved is None
                or expired
                or (force_refresh and not can_reuse_refreshed)
            )
            if should_refresh:
                resolved = await source.resolve_url(force_refresh or expired)
                self._resolved = resolved
                self._resolved_url = resolved.url
                self._resolve_generation += 1
                if (
                    self.total_length is None
                    and resolved.total_size is not None
                    and resolved.total_size > 0
                ):
                    self.total_length = resolved.total_size
                resolved_ct = _usable_media_content_type(resolved.content_type)
                if resolved_ct and self.content_type is None:
                    self.content_type = resolved_ct
            assert self._resolved is not None
            return (
                self._resolved,
                self._resolved_url or self._resolved.url,
                self._resolve_generation,
            )

    async def _open_with_redirects(
        self,
        transfer: _Transfer,
        source: HttpUrlPlaybackSource,
        *,
        force_refresh: bool,
        stale_generation: int | None = None,
    ) -> tuple[httpx.Response, int]:
        resolved, url, generation = await self._resolve_http_url(
            source,
            force_refresh=force_refresh,
            stale_generation=stale_generation,
        )
        client = transfer.slot.ensure_client()
        for _ in range(_MAX_REDIRECTS + 1):
            if transfer.cancelled or self._closed:
                raise SliceCancelledError()
            headers = {
                **resolved.headers,
                "Accept-Encoding": "identity",
                "Range": f"bytes={transfer.slice.start}-{transfer.slice.requested_end}",
            }
            req = client.build_request("GET", url, headers=headers)
            transfer.socket_in_flight = True
            send_task = asyncio.create_task(client.send(req, stream=True))
            abort_task = asyncio.create_task(transfer.aborted.wait())
            try:
                await asyncio.wait(
                    {send_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if not send_task.done():
                    send_task.cancel()
                    try:
                        await send_task
                    except (asyncio.CancelledError, httpx.HTTPError):
                        pass
                    transfer.socket_broken = True
                    transfer.socket_in_flight = False
                    raise SliceCancelledError()
                response = await send_task
            finally:
                if not abort_task.done():
                    abort_task.cancel()
                try:
                    await abort_task
                except asyncio.CancelledError:
                    pass
            if transfer.cancelled or self._closed:
                transfer.socket_broken = True
                await response.aclose()
                raise SliceCancelledError()
            if response.status_code not in _REDIRECT_STATUSES:
                if generation == self._resolve_generation and (
                    response.status_code == 206
                    or (
                        response.status_code == 200
                        and not _is_error_content_type(
                            response.headers.get("content-type")
                        )
                    )
                ):
                    self._resolved_url = str(response.url)
                return response, generation
            location = response.headers.get("location")
            try:
                async for _chunk in response.aiter_bytes():
                    pass
            finally:
                await response.aclose()
                transfer.socket_in_flight = False
            if transfer.cancelled or self._closed:
                raise SliceCancelledError()
            if not location:
                raise UpstreamRangeError("redirect without Location")
            url = str(response.url.join(location))
        raise UpstreamRangeError("too many redirects")

    async def _run_http_transfer(
        self, transfer: _Transfer, source: HttpUrlPlaybackSource
    ) -> None:
        slice_obj = transfer.slice
        slot = transfer.slot
        self.check_circuit_breaker()
        force_refresh = False
        stale_generation: int | None = None
        max_attempts = max(1, self.policy.max_attempts)

        for attempt in range(1, max_attempts + 1):
            if transfer.cancelled:
                raise SliceCancelledError()
            if self._rate_limit_backoff_until is not None:
                wait_s = self._rate_limit_backoff_until - self._clock()
                if wait_s > 0:
                    await self._sleep_or_abort(transfer, wait_s)
                    if transfer.cancelled:
                        raise SliceCancelledError()
            self.check_circuit_breaker()

            response: httpx.Response | None = None
            try:
                response, generation = await self._open_with_redirects(
                    transfer,
                    source,
                    force_refresh=force_refresh,
                    stale_generation=stale_generation,
                )
                force_refresh = False
                stale_generation = None
                status_code = response.status_code

                if status_code == 403:
                    snippet = await self._read_snippet(response)
                    transfer.socket_in_flight = False
                    if transfer.cancelled:
                        raise SliceCancelledError()
                    marker = self.policy.rate_limit_body_marker
                    if marker and marker.lower() in snippet.lower():
                        delay = self._record_rate_limit_hit(attempt)
                        await self._sleep_or_abort(transfer, delay)
                        continue
                    if 403 not in self.policy.refresh_on_statuses:
                        raise UpstreamRangeError("upstream returned 403")
                    if self._resolve_generation == generation:
                        self._resolved_url = None
                    stale_generation = generation
                    force_refresh = True
                    self._schedule_client_close(slot.detach_client())
                    if attempt >= max_attempts:
                        raise UpstreamRangeError("upstream returned 403")
                    await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)
                    continue

                if status_code in self.policy.refresh_on_statuses:
                    await response.aclose()
                    transfer.socket_in_flight = False
                    if self._resolve_generation == generation:
                        self._resolved_url = None
                    stale_generation = generation
                    force_refresh = True
                    self._schedule_client_close(slot.detach_client())
                    if attempt >= max_attempts:
                        raise UpstreamRangeError(f"upstream returned {status_code}")
                    await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)
                    continue

                if status_code == 429:
                    await response.aclose()
                    transfer.socket_in_flight = False
                    delay = self._record_rate_limit_hit(attempt)
                    await self._sleep_or_abort(transfer, delay)
                    continue

                if status_code >= 500:
                    await response.aclose()
                    transfer.socket_in_flight = False
                    if self._resolve_generation == generation:
                        self._resolved_url = None
                    stale_generation = generation
                    force_refresh = True
                    self._schedule_client_close(slot.detach_client())
                    if attempt >= max_attempts:
                        raise UpstreamRangeError(f"upstream returned {status_code}")
                    await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)
                    continue

                if status_code == 416:
                    content_range = response.headers.get("content-range", "")
                    match = _NOT_SATISFIABLE_TOTAL_PATTERN.fullmatch(content_range.strip())
                    await response.aclose()
                    transfer.socket_in_flight = False
                    if match is not None:
                        total = int(match.group(1))
                        if total > 0:
                            self.total_length = total
                            raise RangeNotSatisfiableError(total)
                    self._schedule_client_close(slot.detach_client())
                    raise UpstreamRangeError("upstream returned 416")

                if status_code == 200:
                    resp_ct = response.headers.get("content-type")
                    if _is_error_content_type(resp_ct):
                        await response.aclose()
                        transfer.socket_in_flight = False
                        if self._resolve_generation == generation:
                            self._resolved_url = None
                        stale_generation = generation
                        force_refresh = True
                        self._schedule_client_close(slot.detach_client())
                        if attempt >= max_attempts:
                            raise UpstreamRangeError("upstream returned error payload")
                        await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)
                        continue
                    raw_len = response.headers.get("content-length")
                    whole_len = int(raw_len) if raw_len and raw_len.isdigit() else None
                    max_accept = slice_obj.requested_end - slice_obj.start + 1
                    if (
                        slice_obj.start == 0
                        and whole_len is not None
                        and 0 < whole_len <= max_accept
                        and (self.total_length is None or self.total_length == whole_len)
                    ):
                        actual_end = whole_len - 1
                        total = whole_len
                    else:
                        transfer.socket_broken = True
                        await response.aclose()
                        transfer.socket_in_flight = False
                        raise UpstreamRangeError("upstream ignored Range header")
                elif status_code == 206:
                    parsed = _parse_content_range(response.headers.get("content-range"))
                    if (
                        parsed is None
                        or parsed[0] != slice_obj.start
                        or parsed[2] is None
                        or parsed[2] <= 0
                        or (self.total_length is not None and self.total_length != parsed[2])
                        or min(parsed[1], slice_obj.requested_end) < slice_obj.start
                    ):
                        transfer.socket_broken = True
                        await response.aclose()
                        transfer.socket_in_flight = False
                        raise UpstreamRangeError("invalid upstream Content-Range")
                    actual_end = min(parsed[1], slice_obj.requested_end)
                    total = parsed[2]
                else:
                    transfer.socket_broken = True
                    await response.aclose()
                    transfer.socket_in_flight = False
                    raise UpstreamRangeError(f"unexpected upstream status {status_code}")

                self.total_length = total
                self._clear_rate_limit_state()
                resp_ct = _usable_media_content_type(response.headers.get("content-type"))
                if resp_ct and self.content_type is None:
                    self.content_type = resp_ct
                slice_obj.resolve_headers(
                    actual_end=actual_end,
                    total_length=total,
                    content_type=self.content_type,
                )
                if slice_obj.active_consumers == 0 and slice_obj.on_zero_consumers is not None:
                    slice_obj.on_zero_consumers()

                await self._pump_http_body(
                    transfer, response, expected=actual_end - slice_obj.start + 1
                )
                return
            except (
                SliceCancelledError,
                RangeNotSatisfiableError,
                UpstreamRateLimitedError,
            ):
                if response is not None and not response.is_closed:
                    await response.aclose()
                raise
            except (httpx.TimeoutException, ProxyTimeoutError) as exc:
                if response is not None and not response.is_closed:
                    await response.aclose()
                transfer.socket_in_flight = False
                self._schedule_client_close(slot.detach_client())
                if transfer.cancelled:
                    raise SliceCancelledError() from exc
                if attempt >= max_attempts:
                    raise ProxyTimeoutError("upstream timeout") from exc
                await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)
            except httpx.HTTPError as exc:
                if response is not None and not response.is_closed:
                    await response.aclose()
                transfer.socket_in_flight = False
                self._schedule_client_close(slot.detach_client())
                if transfer.cancelled:
                    raise SliceCancelledError() from exc
                if attempt >= max_attempts:
                    raise UpstreamRangeError(f"upstream http error: {type(exc).__name__}") from exc
                await self._sleep_or_abort(transfer, self.policy.retry_delay_seconds)

    async def _read_snippet(self, response: httpx.Response) -> str:
        collected = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                if len(collected) < _RATE_LIMIT_BODY_SNIPPET_BYTES:
                    remaining = _RATE_LIMIT_BODY_SNIPPET_BYTES - len(collected)
                    collected.extend(chunk[:remaining])
        except httpx.HTTPError:
            pass
        finally:
            await response.aclose()
        return collected.decode("utf-8", errors="replace")

    async def _pump_http_body(
        self, transfer: _Transfer, response: httpx.Response, *, expected: int
    ) -> None:
        slice_obj = transfer.slice

        async def read_loop() -> None:
            try:
                async for chunk in response.aiter_bytes():
                    if transfer.cancelled or slice_obj.is_done:
                        break
                    remaining = expected - slice_obj.received
                    if remaining <= 0:
                        # 吞掉尾部多余字节让 Keep-Alive 响应正常结束。
                        continue
                    slice_obj.append_chunk(chunk[:remaining])
                transfer.socket_in_flight = False
                if not transfer.cancelled and slice_obj.error is None:
                    if slice_obj.received < expected:
                        transfer.socket_broken = True
                        slice_obj.fail(UpstreamRangeError("upstream range ended early"))
                    else:
                        slice_obj.complete_body()
            except httpx.TimeoutException as exc:
                transfer.socket_in_flight = False
                transfer.socket_broken = True
                if not transfer.cancelled:
                    slice_obj.fail(ProxyTimeoutError(str(exc)))
            except httpx.HTTPError as exc:
                transfer.socket_in_flight = False
                transfer.socket_broken = True
                if not transfer.cancelled:
                    slice_obj.fail(UpstreamRangeError(str(exc)))

        read_task = asyncio.create_task(read_loop())
        abort_task = asyncio.create_task(transfer.aborted.wait())
        try:
            await asyncio.wait(
                {read_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if not read_task.done():
                read_task.cancel()
                try:
                    await read_task
                except asyncio.CancelledError:
                    pass
                transfer.socket_broken = True
            else:
                await read_task
        finally:
            if not abort_task.done():
                abort_task.cancel()
            try:
                await abort_task
            except asyncio.CancelledError:
                pass
            await response.aclose()

    async def ensure_total_size(self) -> int:
        if self.total_length is not None and (
            isinstance(self.source, LocalFilePlaybackSource) or self.total_length > 0
        ):
            return self.total_length
        # 光鸭 CDN 对 bytes=0-0 返回 200 Content-Length: 1（无 Content-Range），改用 0-1 获取真实总长。
        slice_obj, detach = self.acquire_slice(start=0, end=1, role="", cacheable=False)
        cancel_event = asyncio.Event()
        try:
            await slice_obj.wait_for_headers(cancel_event)
            if slice_obj.total_length <= 0:
                raise UpstreamRangeError("unable to determine media size")
            return slice_obj.total_length
        finally:
            detach()

    async def read_exact(
        self, offset: int, length: int, *, cacheable: bool = True
    ) -> bytes:
        """精确读取 ``[offset, offset + length)``，供 MP4 头部与 ``moov`` 探测共用。"""
        if length <= 0:
            return b""
        output = bytearray()
        cursor = offset
        end = offset + length - 1
        cancel_event = asyncio.Event()
        while cursor <= end:
            cached = self.cache.find_covering(cursor)
            if cached is not None:
                take_end = min(cached.end, end)
                start_idx = cursor - cached.start
                output.extend(cached.data[start_idx : take_end - cached.start + 1])
                cursor = take_end + 1
                continue

            desired_end = end
            next_cached = self.cache.next_cached_start_after(cursor)
            if next_cached is not None:
                desired_end = min(desired_end, next_cached - 1)
            slice_obj, detach = self.acquire_slice(
                start=cursor,
                end=desired_end,
                role="",
                cacheable=cacheable,
            )
            try:
                await slice_obj.wait_for_headers(cancel_event)
                read_limit = min(slice_obj.actual_end, end)
                while cursor <= read_limit:
                    chunk = await slice_obj.read_chunk_at(
                        cursor, max_end=read_limit, cancel_event=cancel_event
                    )
                    if chunk is None:
                        break
                    output.extend(chunk)
                    cursor += len(chunk)
                if cursor <= read_limit:
                    raise UpstreamRangeError("exact read ended early")
            finally:
                detach()
        return bytes(output)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        while self._queue:
            queued = self._queue.popleft()
            queued.fail(SliceCancelledError())
        for slice_obj in list(self._in_flight):
            slice_obj.fail(SliceCancelledError())
        self._in_flight.clear()

        slot_tasks: list[asyncio.Task[None]] = []
        for slot in self._slots:
            if slot.active_transfer is not None:
                slot.active_transfer.abort(SliceCancelledError())
            if slot.task is not None and not slot.task.done():
                slot.task.cancel()
                slot_tasks.append(slot.task)
        if slot_tasks:
            await asyncio.gather(*slot_tasks, return_exceptions=True)

        client_closes: list[asyncio.Task[None]] = []
        for slot in self._slots:
            client = slot.detach_client()
            if client is not None:
                client_closes.append(asyncio.create_task(self._close_client_quietly(client)))
        if client_closes:
            await asyncio.gather(*client_closes, return_exceptions=True)

        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self.cache.clear()


class _SliceStreamSession:
    """保持本响应派生的在飞 cacheable 切片引用，防止虚拟 V/A 交替提前触发排空强断。"""

    def __init__(self) -> None:
        self._entries: dict[int, tuple[InFlightSlice, Callable[[], None]]] = {}

    def track(self, slice_obj: InFlightSlice, detach: Callable[[], None]) -> None:
        self.prune_done()
        if slice_obj.is_done or not slice_obj.cacheable:
            detach()
            return
        key = id(slice_obj)
        if key in self._entries:
            detach()
            return
        self._entries[key] = (slice_obj, detach)

    def prune_done(self) -> None:
        done_keys = [key for key, (slice_obj, _d) in self._entries.items() if slice_obj.is_done]
        for key in done_keys:
            _slice_obj, detach = self._entries.pop(key)
            detach()

    def release_all(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        for _slice_obj, detach in entries:
            detach()


class _MediaPlaybackSlot:
    def __init__(
        self,
        *,
        media_id: int,
        identity: tuple[object, ...],
        lane: MediaSliceLane,
        loop: asyncio.AbstractEventLoop,
        now: float,
    ) -> None:
        self.media_id = media_id
        self.identity = identity
        self.lane = lane
        self.loop = loop
        self.last_access_at = now
        self.active_readers = 0
        self.probe_state: Literal["unknown", "normal", "virtual"] = "unknown"
        self.virtual_layout: VirtualMp4Layout | None = None
        self.probe_lock = asyncio.Lock()


def _parse_range_header(raw: str) -> tuple[int | None, int | None, int | None] | None:
    match = _RANGE_HEADER_PATTERN.fullmatch(raw.strip())
    if match is None:
        return None
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return None
    if not start_text:
        suffix = int(end_text)
        return (None, None, suffix) if suffix > 0 else None
    start = int(start_text)
    end = int(end_text) if end_text else None
    if end is not None and end < start:
        return None
    return start, end, None


def _resolve_bounds(
    total: int,
    *,
    start: int | None,
    end: int | None,
    suffix_length: int | None,
) -> tuple[int, int]:
    if total <= 0:
        raise RangeNotSatisfiableError(0)
    if start is None:
        assert suffix_length is not None
        resolved_start = max(0, total - suffix_length)
        resolved_end = total - 1
    else:
        resolved_start = start
        resolved_end = total - 1 if end is None else min(end, total - 1)
    if resolved_start >= total or resolved_start > resolved_end:
        raise RangeNotSatisfiableError(total)
    return resolved_start, resolved_end


def _fallback_content_type(file_name: str, source_content_type: str | None) -> str:
    usable = _usable_media_content_type(source_content_type)
    if usable is not None:
        return usable
    suffix = Path(file_name or "").suffix.lower()
    return (
        _VIDEO_MIME_TYPES.get(suffix)
        or mimetypes.guess_type(file_name)[0]
        or "application/octet-stream"
    )


def _range_headers(
    *,
    start: int,
    end: int,
    total: int,
    partial: bool,
    content_type: str,
) -> dict[str, str]:
    headers = {
        "content-type": content_type,
        "accept-ranges": "bytes",
        "content-encoding": "identity",
        "content-length": str(end - start + 1),
        "access-control-expose-headers": _EXPOSE_HEADERS,
    }
    if partial:
        headers["content-range"] = f"bytes {start}-{end}/{total}"
    return headers


class PlaybackMediaRegistry:
    """进程内活跃播放槽位注册表（上限 4 个 ``media_id``、空闲 300 秒回收）。"""

    def __init__(
        self,
        *,
        max_entries: int = ACTIVE_MEDIA_MAX_ENTRIES,
        idle_ttl_seconds: float = ACTIVE_MEDIA_IDLE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max_entries
        self._idle_ttl_seconds = idle_ttl_seconds
        self._clock = clock
        self._slots: OrderedDict[int, _MediaPlaybackSlot] = OrderedDict()
        self._retired: list[_MediaPlaybackSlot] = []

    def _collect_evictable_locked(
        self, now: float, current_loop: asyncio.AbstractEventLoop
    ) -> list[_MediaPlaybackSlot]:
        to_close: list[_MediaPlaybackSlot] = []
        for media_id in list(self._slots):
            slot = self._slots[media_id]
            if slot.loop is not current_loop or slot.loop.is_closed():
                self._slots.pop(media_id)
                continue
            if slot.active_readers == 0 and now - slot.last_access_at > self._idle_ttl_seconds:
                self._slots.pop(media_id)
                to_close.append(slot)
        return to_close

    async def _drain_retired(self) -> None:
        if not self._retired:
            return
        current_loop = asyncio.get_running_loop()
        remaining: list[_MediaPlaybackSlot] = []
        to_close: list[_MediaPlaybackSlot] = []
        for slot in self._retired:
            if slot.loop is not current_loop or slot.loop.is_closed():
                continue
            if slot.active_readers == 0:
                to_close.append(slot)
            else:
                remaining.append(slot)
        self._retired = remaining
        for idx, slot in enumerate(to_close):
            try:
                await slot.lane.close()
            except BaseException:
                self._retired.extend(to_close[idx:])
                raise

    async def _acquire_slot(
        self,
        media_id: int,
        source: PlaybackSource,
        *,
        reserve_reader: bool = False,
    ) -> _MediaPlaybackSlot:
        now = self._clock()
        current_loop = asyncio.get_running_loop()
        to_close = self._collect_evictable_locked(now, current_loop)

        existing = self._slots.get(media_id)
        if existing is not None and existing.identity == source.identity:
            existing.last_access_at = now
            self._slots.move_to_end(media_id)
            if reserve_reader:
                existing.active_readers += 1
            try:
                for slot in to_close:
                    await slot.lane.close()
                await self._drain_retired()
            except BaseException:
                if reserve_reader:
                    existing.active_readers = max(0, existing.active_readers - 1)
                raise
            return existing

        if existing is not None:
            self._slots.pop(media_id)
            if existing.active_readers == 0:
                to_close.append(existing)
            else:
                self._retired.append(existing)

        while len(self._slots) >= self._max_entries:
            evict_id = next(
                (mid for mid, candidate in self._slots.items() if candidate.active_readers == 0),
                None,
            )
            if evict_id is None:
                break
            to_close.append(self._slots.pop(evict_id))

        lane = MediaSliceLane(media_id=media_id, source=source, clock=self._clock)
        slot = _MediaPlaybackSlot(
            media_id=media_id,
            identity=source.identity,
            lane=lane,
            loop=current_loop,
            now=now,
        )
        if reserve_reader:
            slot.active_readers += 1
        self._slots[media_id] = slot
        self._slots.move_to_end(media_id)

        try:
            for old_slot in to_close:
                await old_slot.lane.close()
            await self._drain_retired()
        except BaseException:
            if reserve_reader:
                slot.active_readers = max(0, slot.active_readers - 1)
            raise
        return slot

    async def _ensure_probed(
        self, slot: _MediaPlaybackSlot, media: MediaHandle
    ) -> int:
        raw_total = await slot.lane.ensure_total_size()
        if not is_mp4_interleave_candidate(media.file_name):
            return raw_total
        if slot.probe_state != "unknown":
            return raw_total
        async with slot.probe_lock:
            if slot.probe_state != "unknown":
                return raw_total
            result = await probe_and_build_virtual_mp4(
                slot.lane, raw_total, media_id=media.media_id
            )
            slot.virtual_layout = result.layout
            slot.probe_state = result.status
        return raw_total

    async def _stream_source_extent(
        self,
        *,
        slot: _MediaPlaybackSlot,
        session: _SliceStreamSession,
        src_offset: int,
        length: int,
        role: PlaybackSliceRole,
        raw_total: int,
        cancel_event: asyncio.Event,
    ) -> AsyncIterator[bytes]:
        lane = slot.lane
        policy = lane.policy
        cursor = src_offset
        seg_end = src_offset + length - 1
        while cursor <= seg_end:
            cached = lane.cache.find_covering(cursor)
            if cached is not None:
                take_end = min(cached.end, seg_end)
                offset = cursor - cached.start
                limit = take_end - cached.start + 1
                while offset < limit:
                    chunk_end = min(offset + DOWNSTREAM_CHUNK_BYTES, limit)
                    yield cached.data[offset:chunk_end]
                    offset = chunk_end
                cursor = take_end + 1
                continue

            slice_size = (
                policy.audio_slice_bytes if role == "a" else policy.video_slice_bytes
            )
            # 向上游拉取不按虚拟小段长度截断，让虚拟 MP4 交替读 V/A 时复用整块顺序预读。
            desired_end = min(cursor + slice_size - 1, raw_total - 1)
            next_cached = lane.cache.next_cached_start_after(cursor)
            if next_cached is not None:
                desired_end = min(desired_end, next_cached - 1)
            desired_end = max(desired_end, cursor)

            slice_obj, detach = lane.acquire_slice(
                start=cursor,
                end=desired_end,
                role=role,
                cacheable=True,
            )
            session.track(slice_obj, detach)
            await slice_obj.wait_for_headers(cancel_event)
            read_limit = min(slice_obj.actual_end, seg_end)
            while cursor <= read_limit:
                chunk = await slice_obj.read_chunk_at(
                    cursor, max_end=read_limit, cancel_event=cancel_event
                )
                if chunk is None:
                    break
                pos = 0
                while pos < len(chunk):
                    next_pos = min(pos + DOWNSTREAM_CHUNK_BYTES, len(chunk))
                    yield chunk[pos:next_pos]
                    pos = next_pos
                cursor += len(chunk)
            session.prune_done()
            if cursor <= read_limit:
                raise UpstreamRangeError("upstream slice ended before expected offset")

    async def serve(
        self,
        *,
        media: MediaHandle,
        source: PlaybackSource,
        context: PlaybackContext,
    ) -> Response:
        raw_range = context.request.headers.get("range")
        parsed_range: tuple[int | None, int | None, int | None] | None = None
        if raw_range is not None:
            parsed_range = _parse_range_header(raw_range)
            if parsed_range is None:
                return Response(
                    status_code=416,
                    headers={"accept-ranges": "bytes"},
                )

        is_head = context.request.method.upper() == "HEAD"
        slot = await self._acquire_slot(media.media_id, source, reserve_reader=True)
        segments: list[VirtualRangeSegment] = []
        try:
            slot.lane.check_circuit_breaker()
            raw_total = await self._ensure_probed(slot, media)
            virtual_layout = slot.virtual_layout
            effective_total = (
                virtual_layout.total_size if virtual_layout is not None else raw_total
            )
            if parsed_range is not None:
                start, end = _resolve_bounds(
                    effective_total,
                    start=parsed_range[0],
                    end=parsed_range[1],
                    suffix_length=parsed_range[2],
                )
                partial = True
            elif effective_total == 0:
                start, end, partial = 0, -1, False
            else:
                start, end, partial = 0, effective_total - 1, False

            if is_head:
                if isinstance(source, HttpUrlPlaybackSource) and slot.lane._resolved is None:
                    await slot.lane._resolve_http_url(source, force_refresh=False)
            elif effective_total > 0:
                if virtual_layout is not None:
                    segments = virtual_layout.resolve_range(start, end + 1)
                else:
                    segments = [
                        VirtualRangeSegment(
                            kind="source",
                            src_offset=start,
                            length=end - start + 1,
                            role="v",
                        )
                    ]
                # 发响应头前预热首段切片，确保鉴权/404/限流等上游错误返回正确 HTTP 状态码。
                if (
                    segments
                    and segments[0].kind == "source"
                    and slot.lane.cache.find_covering(segments[0].src_offset) is None
                ):
                    seg0 = segments[0]
                    slice_size = (
                        slot.lane.policy.audio_slice_bytes
                        if seg0.role == "a"
                        else slot.lane.policy.video_slice_bytes
                    )
                    desired_end = min(seg0.src_offset + slice_size - 1, raw_total - 1)
                    next_cached = slot.lane.cache.next_cached_start_after(seg0.src_offset)
                    if next_cached is not None:
                        desired_end = min(desired_end, next_cached - 1)
                    desired_end = max(desired_end, seg0.src_offset)
                    prime_slice, prime_detach = slot.lane.acquire_slice(
                        start=seg0.src_offset,
                        end=desired_end,
                        role=seg0.role,
                        cacheable=True,
                    )
                    try:
                        await prime_slice.wait_for_headers(asyncio.Event())
                    finally:
                        prime_detach()

            content_type = (
                "video/mp4"
                if virtual_layout is not None
                else _fallback_content_type(media.file_name, slot.lane.content_type)
            )
        except RangeNotSatisfiableError as exc:
            return Response(
                status_code=416,
                headers={
                    "accept-ranges": "bytes",
                    "content-range": f"bytes */{exc.total}",
                },
            )
        except UpstreamRateLimitedError:
            return Response(status_code=503, headers={"content-length": "0"})
        except ProxyTimeoutError:
            return Response(status_code=504, headers={"content-length": "0"})
        except UpstreamRangeError as exc:
            logger.warning(
                "统一播放源读取失败 media_id={} detail={}", media.media_id, exc
            )
            return Response(status_code=502, headers={"content-length": "0"})
        finally:
            slot.active_readers = max(0, slot.active_readers - 1)
            slot.last_access_at = self._clock()

        headers = _range_headers(
            start=start,
            end=end,
            total=effective_total,
            partial=partial,
            content_type=content_type,
        )
        status_code = 206 if partial else 200
        if is_head or effective_total == 0:
            await self._drain_retired()
            return Response(
                status_code=status_code,
                media_type=content_type,
                headers=headers,
            )

        async def body_stream() -> AsyncIterator[bytes]:
            # active_readers 必须在生成器内部递增/递减，避免 Starlette 提前中止迭代时泄漏计数。
            active_slot = slot
            if active_slot.lane._closed:
                active_slot = await self._acquire_slot(
                    media.media_id, source, reserve_reader=True
                )
            else:
                active_slot.active_readers += 1
            active_slot.last_access_at = self._clock()
            session = _SliceStreamSession()
            cancel_event = asyncio.Event()
            try:
                for segment in segments:
                    if segment.kind == "mem":
                        pos = 0
                        data = segment.data
                        while pos < len(data):
                            next_pos = min(pos + DOWNSTREAM_CHUNK_BYTES, len(data))
                            yield data[pos:next_pos]
                            pos = next_pos
                        continue
                    async for chunk in self._stream_source_extent(
                        slot=active_slot,
                        session=session,
                        src_offset=segment.src_offset,
                        length=segment.length,
                        role=segment.role,
                        raw_total=raw_total,
                        cancel_event=cancel_event,
                    ):
                        yield chunk
            except (SliceCancelledError, GeneratorExit):
                return
            except (
                UpstreamRangeError,
                UpstreamRateLimitedError,
                ProxyTimeoutError,
                ProviderOperationError,
                OSError,
            ) as exc:
                logger.warning(
                    "统一播放流传输中断 media_id={} error_type={} detail={}",
                    media.media_id,
                    type(exc).__name__,
                    exc,
                )
                return
            finally:
                cancel_event.set()
                session.release_all()
                active_slot.active_readers = max(0, active_slot.active_readers - 1)
                active_slot.last_access_at = self._clock()
                await self._drain_retired()

        return StreamingResponse(
            body_stream(),
            status_code=status_code,
            media_type=content_type,
            headers=headers,
        )

    async def close_all(self) -> None:
        current_loop = asyncio.get_running_loop()
        slots = list(self._slots.values()) + list(self._retired)
        self._slots.clear()
        self._retired.clear()
        for slot in slots:
            if slot.loop is current_loop and not slot.loop.is_closed():
                await slot.lane.close()

    def reset(self) -> None:
        self._slots.clear()
        self._retired.clear()


_PLAYBACK_REGISTRY = PlaybackMediaRegistry()


async def serve_playback_source(
    *,
    media: MediaHandle,
    source: PlaybackSource,
    context: PlaybackContext,
) -> Response:
    return await _PLAYBACK_REGISTRY.serve(media=media, source=source, context=context)


async def close_all_playback_slots() -> None:
    await _PLAYBACK_REGISTRY.close_all()


def reset_playback_registry() -> None:
    _PLAYBACK_REGISTRY.reset()


__all__ = [
    "ACTIVE_MEDIA_IDLE_TTL_SECONDS",
    "ACTIVE_MEDIA_MAX_ENTRIES",
    "DOWNSTREAM_CHUNK_BYTES",
    "LOCAL_READ_CHUNK_BYTES",
    "InFlightSlice",
    "MediaSliceCache",
    "MediaSliceLane",
    "PlaybackMediaRegistry",
    "ProxyTimeoutError",
    "RangeNotSatisfiableError",
    "SliceCancelledError",
    "UpstreamRangeError",
    "UpstreamRateLimitedError",
    "close_all_playback_slots",
    "reset_playback_registry",
    "serve_playback_source",
]
