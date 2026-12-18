from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request

from src.plugins.provider_protocol import (
    HttpUrlPlaybackSource,
    LibraryHandle,
    LocalFilePlaybackSource,
    MediaHandle,
    PlaybackContext,
    PlaybackLanePolicy,
    PlaybackResolvedUrl,
)
from src.service.playback import playback_slice_lane as lane_mod
from src.service.playback.virtual_mp4_interleave import VirtualMp4Layout


def _media(media_id: int = 1, file_name: str = "video.mkv", size: int = 0) -> MediaHandle:
    library = LibraryHandle(1, "cloud115", {}, "acc")
    return MediaHandle(
        media_id=media_id,
        library=library,
        storage_ref={},
        file_name=file_name,
        file_size_bytes=size,
        duration_seconds=0,
    )


def _context(*, method: str = "GET", range_header: str | None = None) -> PlaybackContext:
    headers = []
    if range_header is not None:
        headers.append((b"range", range_header.encode()))
    req = Request({"type": "http", "method": method, "path": "/", "headers": headers})
    return PlaybackContext(
        request=req,
        resource_path="",
        delivery="proxy",
        url_for=lambda path: f"/media/1/play/{path}?delivery=proxy",
    )


def _parse_range(raw: str, total: int) -> tuple[int, int]:
    start_s, end_s = raw.removeprefix("bytes=").split("-", 1)
    start = int(start_s)
    end = min(int(end_s), total - 1) if end_s else total - 1
    return start, end


@pytest.fixture(autouse=True)
def clean_registry():
    lane_mod.reset_playback_registry()
    yield
    lane_mod.reset_playback_registry()


def test_cloud115_lane_serializes_concurrent_requests_and_bounds_ranges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = bytes(i % 256 for i in range(64 * 1024))
    in_flight = 0
    max_in_flight = 0
    seen_ranges: list[tuple[int, int]] = []
    seen_referers: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            raw_range = request.headers["range"]
            assert "-" in raw_range and not raw_range.endswith("-")
            start, end = _parse_range(raw_range, len(payload))
            seen_ranges.append((start, end))
            seen_referers.append(request.headers.get("referer", ""))
            await asyncio.sleep(0.02)
            return httpx.Response(
                206,
                content=payload[start : end + 1],
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                    "Content-Type": "video/x-matroska",
                },
                request=request,
            )
        finally:
            in_flight -= 1

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    policy = PlaybackLanePolicy(
        max_concurrent_requests=1,
        video_slice_bytes=16 * 1024,
        audio_slice_bytes=4 * 1024,
        cache_capacity_bytes=32 * 1024,
        graceful_drain_seconds=0.2,
    )

    async def resolve_url(_force: bool) -> PlaybackResolvedUrl:
        return PlaybackResolvedUrl(
            url="https://cdn.example/video.mkv",
            headers={"User-Agent": "ua", "Referer": "https://115.com/"},
            total_size=len(payload),
        )

    source = HttpUrlPlaybackSource(
        identity=("test", 1),
        file_size=len(payload),
        content_type="video/x-matroska",
        policy=policy,
        resolve_url=resolve_url,
    )

    async def run() -> tuple[bytes, bytes]:
        lane = lane_mod.MediaSliceLane(media_id=1, source=source)
        try:
            return await asyncio.gather(
                lane.read_exact(0, 20 * 1024, cacheable=True),
                lane.read_exact(32 * 1024, 12 * 1024, cacheable=True),
            )
        finally:
            await lane.close()

    part_a, part_b = asyncio.run(run())
    assert part_a == payload[: 20 * 1024]
    assert part_b == payload[32 * 1024 : 44 * 1024]
    assert max_in_flight == 1
    assert all(r == "https://115.com/" for r in seen_referers)
    assert all((end - start + 1) <= 20 * 1024 for start, end in seen_ranges)


def test_progressive_tee_shares_single_upstream_request_and_streams_incrementally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    first_chunk_seen = asyncio.Event()
    requests_count = 0

    class GatedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"AAAA"
            await gate.wait()
            yield b"BBBB"

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_count
        requests_count += 1
        return httpx.Response(
            206,
            headers={"Content-Range": "bytes 0-7/8"},
            stream=GatedStream(),
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    source = HttpUrlPlaybackSource(
        identity=("tee", 1),
        file_size=8,
        content_type="application/octet-stream",
        policy=PlaybackLanePolicy(max_concurrent_requests=1, video_slice_bytes=8),
        resolve_url=lambda _f: asyncio.sleep(
            0,
            result=PlaybackResolvedUrl(
                url="https://cdn.example/tee", headers={}, total_size=8
            ),
        ),
    )

    async def run() -> tuple[bytes, bytes]:
        lane = lane_mod.MediaSliceLane(media_id=10, source=source)
        try:
            s1, d1 = lane.acquire_slice(start=0, end=7, role="v", cacheable=True)
            s2, d2 = lane.acquire_slice(start=0, end=7, role="v", cacheable=True)
            assert s1 is s2
            cancel = asyncio.Event()
            await s1.wait_for_headers(cancel)
            chunk1 = await s1.read_chunk_at(0, max_end=7, cancel_event=cancel)
            assert chunk1 == b"AAAA"
            first_chunk_seen.set()
            gate.set()
            rest1 = await s1.read_chunk_at(4, max_end=7, cancel_event=cancel)
            full2 = b""
            offset = 0
            while offset <= 7:
                c = await s2.read_chunk_at(offset, max_end=7, cancel_event=cancel)
                assert c is not None
                full2 += c
                offset += len(c)
            d1()
            d2()
            return (chunk1 or b"") + (rest1 or b""), full2
        finally:
            await lane.close()

    r1, r2 = asyncio.run(run())
    assert first_chunk_seen.is_set()
    assert r1 == b"AAAABBBB"
    assert r2 == b"AAAABBBB"
    assert requests_count == 1


def test_virtual_mp4_alternating_segments_keep_in_flight_prefetch_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from array import array

    raw = bytearray(128)
    for i in range(64):
        raw[i] = ord("V")
    for i in range(64, 128):
        raw[i] = ord("A")
    seen_ranges: list[tuple[int, int]] = []

    class SlowVideoStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self):
            mid = len(self._data) // 2
            yield self._data[:mid]
            await asyncio.sleep(0.05)
            yield self._data[mid:]

    async def handler(request: httpx.Request) -> httpx.Response:
        start, end = _parse_range(request.headers["range"], len(raw))
        seen_ranges.append((start, end))
        chunk = bytes(raw[start : end + 1])
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(raw)}",
                "Content-Type": "video/mp4",
            },
            stream=SlowVideoStream(chunk),
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    policy = PlaybackLanePolicy(
        max_concurrent_requests=1,
        video_slice_bytes=64,
        audio_slice_bytes=64,
        cache_capacity_bytes=256,
        graceful_drain_seconds=0.01,
    )
    source = HttpUrlPlaybackSource(
        identity=("virt-prefetch", 1),
        file_size=len(raw),
        content_type="video/mp4",
        policy=policy,
        resolve_url=lambda _f: asyncio.sleep(
            0,
            result=PlaybackResolvedUrl(
                url="https://cdn.example/v.mp4", headers={}, total_size=len(raw)
            ),
        ),
    )
    layout = VirtualMp4Layout(
        header=b"HDR!",
        virt_starts=array("Q", [4, 20, 36]),
        src_starts=array("Q", [0, 64, 16]),
        lengths=array("Q", [16, 16, 16]),
        roles=bytearray([0, 1, 0]),
        total_mdat_payload=48,
    )

    registry = lane_mod.PlaybackMediaRegistry()

    async def run() -> bytes:
        slot = await registry._acquire_slot(99, source)
        slot.probe_state = "virtual"
        slot.virtual_layout = layout
        response = await registry.serve(
            media=_media(99, "movie.mp4", len(raw)),
            source=source,
            context=_context(method="GET", range_header="bytes=0-51"),
        )
        body = b"".join([chunk async for chunk in response.body_iterator])
        await registry.close_all()
        return body

    body = asyncio.run(run())
    assert body == b"HDR!" + b"V" * 16 + b"A" * 16 + b"V" * 16
    # 视频切片未按 16B 小段截断，且切换到音频段时未被 10ms 排空强断，只拉了 1 次视频 + 1 次音频。
    assert seen_ranges == [(0, 63), (64, 127)]


def test_rate_limit_pmt_403_backs_off_and_opens_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    refresh_calls: list[bool] = []
    clock = [0.0]

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if "pmt" in str(request.url):
            return httpx.Response(403, text="115 pmt limit reached", request=request)
        if attempts == 1:
            return httpx.Response(403, text="expired", request=request)
        return httpx.Response(
            206,
            content=b"ok",
            headers={"Content-Range": "bytes 0-1/2"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    policy = PlaybackLanePolicy(
        max_concurrent_requests=1,
        rate_limit_backoff_seconds=0.01,
        retry_delay_seconds=0.01,
        max_attempts=3,
        rate_limit_body_marker="115 pmt",
    )

    async def resolve_pmt(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        return PlaybackResolvedUrl(url="https://cdn.example/pmt", headers={}, total_size=2)

    pmt_registry = lane_mod.PlaybackMediaRegistry(clock=lambda: clock[0])
    # file_size=None 触发起播探测，首包即感知限流熔断并返回 503。
    pmt_source = HttpUrlPlaybackSource(
        identity=("pmt", 1),
        file_size=None,
        content_type="video/x-matroska",
        policy=policy,
        resolve_url=resolve_pmt,
    )

    async def run_pmt() -> tuple[int, int, int]:
        first = await pmt_registry.serve(
            media=_media(20, "a.mkv", 0),
            source=pmt_source,
            context=_context(range_header="bytes=0-1"),
        )
        # 熔断器窗口内第二次请求直接返回 503 且不再打上游。
        second = await pmt_registry.serve(
            media=_media(20, "a.mkv", 0),
            source=pmt_source,
            context=_context(range_header="bytes=0-1"),
        )
        # 已知 file_size 的文件在熔断器窗口内同样直接返回 503。
        known_size_source = HttpUrlPlaybackSource(
            identity=("pmt", 1),
            file_size=2,
            content_type="video/x-matroska",
            policy=policy,
            resolve_url=resolve_pmt,
        )
        third = await pmt_registry.serve(
            media=_media(20, "a.mkv", 2),
            source=known_size_source,
            context=_context(range_header="bytes=0-1"),
        )
        await pmt_registry.close_all()
        return first.status_code, second.status_code, third.status_code

    first_code, second_code, third_code = asyncio.run(run_pmt())
    assert (first_code, second_code, third_code) == (503, 503, 503)
    assert attempts == 3
    assert refresh_calls == [False]

    # 非 pmt 的普通 403 必须触发 force_refresh=True 并恢复成功。
    attempts = 0
    refresh_calls.clear()

    async def resolve_normal(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        return PlaybackResolvedUrl(url="https://cdn.example/normal", headers={}, total_size=2)

    normal_source = HttpUrlPlaybackSource(
        identity=("normal-403", 1),
        file_size=2,
        content_type="video/x-matroska",
        policy=policy,
        resolve_url=resolve_normal,
    )

    async def run_normal() -> tuple[int, bytes]:
        reg = lane_mod.PlaybackMediaRegistry()
        resp = await reg.serve(
            media=_media(21, "b.mkv", 2),
            source=normal_source,
            context=_context(range_header="bytes=0-1"),
        )
        body = b"".join([c async for c in resp.body_iterator])
        await reg.close_all()
        return resp.status_code, body

    status_code, body = asyncio.run(run_normal())
    assert status_code == 206
    assert body == b"ok"
    assert refresh_calls == [False, True]


def test_registry_evicts_lru_over_max_entries_and_idle_ttl(tmp_path: Path) -> None:
    now = [0.0]
    registry = lane_mod.PlaybackMediaRegistry(
        max_entries=4,
        idle_ttl_seconds=300.0,
        clock=lambda: now[0],
    )

    def local_source(idx: int) -> LocalFilePlaybackSource:
        path = tmp_path / f"f{idx}.mkv"
        path.write_bytes(f"data-{idx}".encode())
        return LocalFilePlaybackSource(
            identity=("local", idx),
            file_path=path,
            file_size=len(f"data-{idx}"),
            content_type="video/x-matroska",
            policy=PlaybackLanePolicy(),
        )

    async def run() -> None:
        for idx in range(1, 6):
            now[0] = float(idx)
            await registry.serve(
                media=_media(idx, f"f{idx}.mkv", 6),
                source=local_source(idx),
                context=_context(method="HEAD"),
            )
        assert list(registry._slots.keys()) == [2, 3, 4, 5]

        # 空闲超过 300 秒后，下次访问自动回收过期槽位。
        now[0] = 350.0
        await registry.serve(
            media=_media(9, "f9.mkv", 6),
            source=local_source(9),
            context=_context(method="HEAD"),
        )
        assert list(registry._slots.keys()) == [9]
        await registry.close_all()

    asyncio.run(run())


def test_mkv_skips_mp4_probe_and_local_source_streams_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mkv_path = tmp_path / "sample.mkv"
    mkv_path.write_bytes(b"0123456789abcdef")

    def boom(*_args, **_kwargs):
        raise AssertionError("MKV must not run MP4 probe")

    monkeypatch.setattr(lane_mod, "probe_and_build_virtual_mp4", boom)

    source = LocalFilePlaybackSource(
        identity=("local", 1),
        file_path=mkv_path,
        file_size=16,
        content_type="video/x-matroska",
        policy=PlaybackLanePolicy(),
    )

    async def run() -> None:
        reg = lane_mod.PlaybackMediaRegistry()
        media = _media(1, "sample.mkv", 16)
        head_resp = await reg.serve(
            media=media, source=source, context=_context(method="HEAD")
        )
        assert head_resp.status_code == 200
        assert head_resp.headers["content-length"] == "16"

        get_resp = await reg.serve(
            media=media,
            source=source,
            context=_context(range_header="bytes=4-9"),
        )
        assert get_resp.status_code == 206
        assert get_resp.headers["content-range"] == "bytes 4-9/16"
        assert b"".join([c async for c in get_resp.body_iterator]) == b"456789"

        bad_resp = await reg.serve(
            media=media,
            source=source,
            context=_context(range_header="bytes=99-100"),
        )
        assert bad_resp.status_code == 416
        assert bad_resp.headers["content-range"] == "bytes */16"
        await reg.close_all()

    asyncio.run(run())


def test_ensure_total_size_uses_bytes_0_1_for_guangyapan_0_0_quirk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_ranges: list[str] = []
    real_total = 3599087743

    async def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers["range"]
        seen_ranges.append(rng)
        if rng == "bytes=0-0":
            return httpx.Response(
                200,
                content=b"X",
                headers={"Content-Type": "video/mp4", "Content-Length": "1"},
                request=request,
            )
        return httpx.Response(
            206,
            content=b"XY",
            headers={
                "Content-Type": "video/mp4",
                "Content-Range": f"bytes 0-1/{real_total}",
            },
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    source = HttpUrlPlaybackSource(
        identity=("gy-quirk", 1),
        file_size=None,
        content_type=None,
        policy=PlaybackLanePolicy(max_concurrent_requests=1),
        resolve_url=lambda _f: asyncio.sleep(
            0,
            result=PlaybackResolvedUrl(url="https://cdn.example/gy.mp4", headers={}),
        ),
    )

    async def run() -> int:
        lane = lane_mod.MediaSliceLane(media_id=30, source=source)
        try:
            return await lane.ensure_total_size()
        finally:
            await lane.close()

    assert asyncio.run(run()) == real_total
    assert seen_ranges == ["bytes=0-1"]


@pytest.mark.parametrize(
    ("file_size", "range_header", "expected_body"),
    (
        (None, "bytes=0-9", b"0123456789"),
        (10, "bytes=0-9", b"0123456789"),
        (10, "bytes=4-9", b"456789"),
    ),
)
def test_guangyapan_200_json_refreshes_url_without_corrupting_total_or_cache(
    monkeypatch: pytest.MonkeyPatch,
    file_size: int | None,
    range_header: str,
    expected_body: bytes,
) -> None:
    payload = b"0123456789"
    refresh_calls: list[bool] = []
    error_body = '{"code":0,"msg":"光鸭云盘为您服务"}'.encode()

    async def handler(request: httpx.Request) -> httpx.Response:
        if "/stale" in str(request.url):
            return httpx.Response(
                200,
                content=error_body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                request=request,
            )
        start, end = _parse_range(request.headers["range"], len(payload))
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={
                "Content-Range": f"bytes {start}-{end}/{len(payload)}",
                "Content-Type": "video/mp4",
            },
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    async def resolve_url(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        suffix = "fresh" if force else "stale"
        return PlaybackResolvedUrl(url=f"https://cdn.example/{suffix}", headers={})

    source = HttpUrlPlaybackSource(
        identity=("gy-json", file_size, range_header),
        file_size=file_size,
        content_type=None,
        policy=PlaybackLanePolicy(max_concurrent_requests=1, retry_delay_seconds=0.0),
        resolve_url=resolve_url,
    )

    async def run() -> tuple[int, bytes, int | None]:
        reg = lane_mod.PlaybackMediaRegistry()
        resp = await reg.serve(
            media=_media(31, "gy.mp4", file_size or 0),
            source=source,
            context=_context(range_header=range_header),
        )
        body = b"".join([chunk async for chunk in resp.body_iterator])
        total = reg._slots[31].lane.total_length
        await reg.close_all()
        return resp.status_code, body, total

    status_code, body, total = asyncio.run(run())
    assert status_code == 206
    assert body == expected_body
    assert total == 10
    assert refresh_calls == [False, True]


def test_known_size_mkv_returns_503_and_mp4_probe_error_keeps_unknown_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if "pmt" in str(request.url):
            return httpx.Response(403, text="115 pmt limit reached", request=request)
        if attempts <= 3:
            return httpx.Response(503, request=request)
        return httpx.Response(
            206,
            content=b"\x00\x00\x00\x10ftypisom\x00\x00\x02\x00"[:16],
            headers={"Content-Range": "bytes 0-15/16", "Content-Type": "video/mp4"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    mkv_policy = PlaybackLanePolicy(
        max_concurrent_requests=1,
        rate_limit_backoff_seconds=0.01,
        retry_delay_seconds=0.0,
        max_attempts=3,
        rate_limit_body_marker="115 pmt",
    )
    mkv_source = HttpUrlPlaybackSource(
        identity=("mkv-pmt", 1),
        file_size=1024,
        content_type=None,
        policy=mkv_policy,
        resolve_url=lambda _f: asyncio.sleep(
            0,
            result=PlaybackResolvedUrl(url="https://cdn.example/pmt.mkv", headers={}),
        ),
    )
    mp4_source = HttpUrlPlaybackSource(
        identity=("mp4-err", 1),
        file_size=16,
        content_type=None,
        policy=PlaybackLanePolicy(max_concurrent_requests=1, retry_delay_seconds=0.0, max_attempts=3),
        resolve_url=lambda _f: asyncio.sleep(
            0,
            result=PlaybackResolvedUrl(url="https://cdn.example/movie.mp4", headers={}),
        ),
    )

    async def run() -> tuple[int, int, str, int, str]:
        reg = lane_mod.PlaybackMediaRegistry()
        mkv_resp = await reg.serve(
            media=_media(40, "movie.mkv", 1024),
            source=mkv_source,
            context=_context(range_header="bytes=0-15"),
        )
        nonlocal attempts
        attempts = 0
        first_mp4 = await reg.serve(
            media=_media(41, "movie.mp4", 16),
            source=mp4_source,
            context=_context(range_header="bytes=0-15"),
        )
        state_after_err = reg._slots[41].probe_state
        second_mp4 = await reg.serve(
            media=_media(41, "movie.mp4", 16),
            source=mp4_source,
            context=_context(range_header="bytes=0-15"),
        )
        _ = b"".join([c async for c in second_mp4.body_iterator])
        state_after_ok = reg._slots[41].probe_state
        await reg.close_all()
        return (
            mkv_resp.status_code,
            first_mp4.status_code,
            state_after_err,
            second_mp4.status_code,
            state_after_ok,
        )

    assert asyncio.run(run()) == (503, 502, "unknown", 206, "normal")


def test_octet_stream_upstream_falls_back_to_video_mime_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from array import array

    async def handler(request: httpx.Request) -> httpx.Response:
        start, end = _parse_range(request.headers["range"], 16)
        return httpx.Response(
            206,
            content=b"0" * (end - start + 1),
            headers={
                "Content-Range": f"bytes {start}-{end}/16",
                "Content-Type": "application/octet-stream",
            },
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    def make_source(key: str) -> HttpUrlPlaybackSource:
        return HttpUrlPlaybackSource(
            identity=(key,),
            file_size=16,
            content_type="application/octet-stream",
            policy=PlaybackLanePolicy(max_concurrent_requests=1),
            resolve_url=lambda _f: asyncio.sleep(
                0,
                result=PlaybackResolvedUrl(url=f"https://cdn.example/{key}", headers={}),
            ),
        )

    async def run() -> tuple[str, str, str]:
        reg = lane_mod.PlaybackMediaRegistry()
        mp4_resp = await reg.serve(
            media=_media(50, "a.mp4", 16),
            source=make_source("a.mp4"),
            context=_context(range_header="bytes=0-3"),
        )
        _ = b"".join([c async for c in mp4_resp.body_iterator])

        mkv_resp = await reg.serve(
            media=_media(51, "b.mkv", 16),
            source=make_source("b.mkv"),
            context=_context(range_header="bytes=0-3"),
        )
        _ = b"".join([c async for c in mkv_resp.body_iterator])

        virt_src = make_source("virt.mp4")
        slot = await reg._acquire_slot(52, virt_src)
        slot.probe_state = "virtual"
        slot.virtual_layout = VirtualMp4Layout(
            header=b"HDR!",
            virt_starts=array("Q", [4]),
            src_starts=array("Q", [0]),
            lengths=array("Q", [4]),
            roles=bytearray([0]),
            total_mdat_payload=4,
        )
        virt_resp = await reg.serve(
            media=_media(52, "virt.mp4", 16),
            source=virt_src,
            context=_context(range_header="bytes=0-3"),
        )
        _ = b"".join([c async for c in virt_resp.body_iterator])
        await reg.close_all()
        return (
            mp4_resp.headers["content-type"],
            mkv_resp.headers["content-type"],
            virt_resp.headers["content-type"],
        )

    assert asyncio.run(run()) == ("video/mp4", "video/x-matroska", "video/mp4")


def test_cache_prefers_evicting_old_video_slice_over_audio_slice() -> None:
    cache = lane_mod.MediaSliceCache(capacity_bytes=32)
    cache.put(100, b"A" * 2, role="a")
    cache.put(0, b"V" * 16, role="v")
    # 模拟跨越 V1 尾端读取后 [A1, V1] 的 LRU 顺序。
    assert cache.find_covering(100) is not None
    assert cache.find_covering(0) is not None

    cache.put(16, b"W" * 16, role="v")
    assert cache.find_covering(100) is not None
    assert cache.find_covering(16) is not None
    assert cache.find_covering(0) is None


def test_expiring_url_forces_refresh_and_concurrent_403_refreshes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    refresh_calls: list[bool] = []
    generation = [0]

    async def handler(request: httpx.Request) -> httpx.Response:
        if "/gen1" in str(request.url):
            await asyncio.sleep(0.02)
            return httpx.Response(403, text="expired", request=request)
        return httpx.Response(
            206,
            content=b"0123",
            headers={"Content-Range": "bytes 0-3/4"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    async def resolve_expiring(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        generation[0] += 1
        return PlaybackResolvedUrl(
            url=f"https://cdn.example/gen{generation[0]}",
            headers={},
            expires_at=time.time() + (5.0 if generation[0] == 1 else 600.0),
        )

    source = HttpUrlPlaybackSource(
        identity=("exp-singleflight", 1),
        file_size=4,
        content_type="video/mp4",
        policy=PlaybackLanePolicy(max_concurrent_requests=2, retry_delay_seconds=0.0),
        resolve_url=resolve_expiring,
    )

    async def run_expiry() -> list[bool]:
        lane = lane_mod.MediaSliceLane(media_id=60, source=source)
        try:
            await lane._resolve_http_url(source, force_refresh=False)
            await lane._resolve_http_url(source, force_refresh=False)
            return list(refresh_calls)
        finally:
            await lane.close()

    assert asyncio.run(run_expiry()) == [False, True]

    refresh_calls.clear()
    generation[0] = 0

    async def resolve_403(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        if force:
            await asyncio.sleep(0.02)
            generation[0] = 2
        elif generation[0] == 0:
            generation[0] = 1
        return PlaybackResolvedUrl(
            url=f"https://cdn.example/gen{generation[0]}",
            headers={},
            expires_at=time.time() + 600.0,
        )

    concurrent_source = HttpUrlPlaybackSource(
        identity=("403-singleflight", 1),
        file_size=4,
        content_type="video/mp4",
        policy=PlaybackLanePolicy(max_concurrent_requests=2, retry_delay_seconds=0.0),
        resolve_url=resolve_403,
    )

    async def run_concurrent() -> tuple[bytes, bytes]:
        lane = lane_mod.MediaSliceLane(media_id=61, source=concurrent_source)
        try:
            await lane._resolve_http_url(concurrent_source, force_refresh=False)
            return await asyncio.gather(
                lane.read_exact(0, 4, cacheable=False),
                lane.read_exact(0, 4, cacheable=False),
            )
        finally:
            await lane.close()

    r1, r2 = asyncio.run(run_concurrent())
    assert (r1, r2) == (b"0123", b"0123")
    assert refresh_calls == [False, True]


def test_acquire_slice_on_closed_lane_and_429_and_empty_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    local_source = LocalFilePlaybackSource(
        identity=("local-empty", 1),
        file_path=empty,
        file_size=0,
        content_type="video/mp4",
        policy=PlaybackLanePolicy(),
    )

    async def run_local_and_closed() -> tuple[int, str, int, str]:
        reg = lane_mod.PlaybackMediaRegistry()
        ok_resp = await reg.serve(
            media=_media(70, "empty.mp4", 0),
            source=local_source,
            context=_context(method="GET"),
        )
        oob_resp = await reg.serve(
            media=_media(70, "empty.mp4", 0),
            source=local_source,
            context=_context(method="GET", range_header="bytes=0-0"),
        )
        lane = reg._slots[70].lane
        await reg.close_all()
        with pytest.raises(lane_mod.SliceCancelledError):
            lane.acquire_slice(start=0, end=1, role="v")
        return (
            ok_resp.status_code,
            ok_resp.headers["content-length"],
            oob_resp.status_code,
            oob_resp.headers["content-range"],
        )

    assert asyncio.run(run_local_and_closed()) == (200, "0", 416, "bytes */0")

    hits = 0
    refresh_calls: list[bool] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        if hits == 1:
            return httpx.Response(429, request=request)
        return httpx.Response(
            206,
            content=b"ok",
            headers={"Content-Range": "bytes 0-1/2"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        lane_mod.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    async def resolve_429(force: bool) -> PlaybackResolvedUrl:
        refresh_calls.append(force)
        return PlaybackResolvedUrl(url="https://cdn.example/429", headers={})

    src_429 = HttpUrlPlaybackSource(
        identity=("429", 1),
        file_size=2,
        content_type="video/mp4",
        policy=PlaybackLanePolicy(
            max_concurrent_requests=1,
            rate_limit_backoff_seconds=0.01,
            retry_delay_seconds=0.0,
        ),
        resolve_url=resolve_429,
    )

    async def run_429() -> bytes:
        lane = lane_mod.MediaSliceLane(media_id=71, source=src_429)
        try:
            return await lane.read_exact(0, 2, cacheable=False)
        finally:
            await lane.close()

    assert asyncio.run(run_429()) == b"ok"
    assert refresh_calls == [False]
