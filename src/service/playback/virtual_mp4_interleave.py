"""MP4/MOV 交错异常探测与零落盘虚拟重交错布局构建。

仅修改容器索引（``stsc`` 与 ``stco``/``co64``）并将 ``ftyp + moov`` 前置，
其余 box（含 ``trak.uuid``、``edts/elst``、``stsd`` 内的 ``avcC``/``hvcC``/
``sv3d``/``st3d``、``ctts`` 等）原样字节透传，不改动任何音视频码流数据。
"""

from __future__ import annotations

import asyncio
import bisect
import struct
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, TypeAlias

from loguru import logger

PlaybackSliceRole: TypeAlias = Literal["v", "a", ""]

SUPPORTED_MP4_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v"})
ABNORMAL_INTERLEAVE_THRESHOLD_BYTES = 64 * 1024 * 1024
VIRTUAL_CHUNK_MAX_DURATION_US = 1_000_000
VIRTUAL_CHUNK_MAX_BYTES = 4 * 1024 * 1024
MAX_MOOV_BYTES = 64 * 1024 * 1024
MAX_FTYP_BYTES = 1 * 1024 * 1024
MAX_SAMPLES_PER_TRACK = 1_000_000
MAX_STSC_ENTRIES = 1_000_000
MAX_TOP_LEVEL_BOXES = 128
HEAD_PROBE_BYTES = 64 * 1024

_MOOV_CACHEABLE_END_LIMIT = 16 * 1024 * 1024
_MAX_METRIC_STEPS = 200_000
_METRIC_STEP_US = 1_000_000
_METRIC_WINDOW_US = 10_000_000
_METRIC_NEAREST_GAP_LIMIT_US = 5_000_000
_UINT32_MAX = 0xFFFF_FFFF

_ROLE_VIDEO = 0
_ROLE_AUDIO = 1

_MP4_TOP_LEVEL_TYPES = frozenset(
    {
        b"ftyp",
        b"moov",
        b"mdat",
        b"free",
        b"skip",
        b"wide",
        b"pnot",
        b"uuid",
        b"meta",
        b"udta",
        b"moof",
        b"mfra",
        b"sidx",
        b"styp",
        b"emsg",
        b"mvex",
    }
)
_ENCRYPTED_SAMPLE_ENTRIES = frozenset({b"encv", b"enca", b"enct"})
_VISUAL_SAMPLE_ENTRY_HEADER_BYTES = 78

_BOX_HEADER = struct.Struct(">I4s")
_UINT32 = struct.Struct(">I")
_INT32 = struct.Struct(">i")
_UINT64 = struct.Struct(">Q")
_INT64 = struct.Struct(">q")
_TWO_UINT32 = struct.Struct(">II")
_THREE_UINT32 = struct.Struct(">III")


class AsyncRandomAccessReader(Protocol):
    async def read_exact(
        self, offset: int, length: int, *, cacheable: bool = True
    ) -> bytes: ...


@dataclass(frozen=True, slots=True)
class Mp4InterleaveMetrics:
    max_distance_bytes: int
    span_p90_bytes: int
    video_samples: int
    audio_samples: int

    @property
    def is_abnormal(self) -> bool:
        return (
            self.max_distance_bytes > ABNORMAL_INTERLEAVE_THRESHOLD_BYTES
            or self.span_p90_bytes > ABNORMAL_INTERLEAVE_THRESHOLD_BYTES
        )


@dataclass(frozen=True, slots=True)
class VirtualRangeSegment:
    kind: Literal["mem", "source"]
    data: bytes = b""
    src_offset: int = 0
    length: int = 0
    role: PlaybackSliceRole = ""


class VirtualMp4Layout:
    """紧凑存储虚拟 MP4 字节映射：前段为 ``ftyp + moov + mdat_header``，后段按块映射回源偏移。"""

    def __init__(
        self,
        *,
        header: bytes,
        virt_starts: array,
        src_starts: array,
        lengths: array,
        roles: bytearray,
        total_mdat_payload: int,
    ) -> None:
        self.header = header
        self._virt_starts = virt_starts
        self._src_starts = src_starts
        self._lengths = lengths
        self._roles = roles
        self.total_size = len(header) + total_mdat_payload

    @property
    def segment_count(self) -> int:
        return len(self._virt_starts)

    def resolve_range(self, start: int, end: int) -> list[VirtualRangeSegment]:
        """解析半开区间 ``[start, end)`` 为内存头段或源文件区间段。"""
        if start >= end:
            return []
        segments: list[VirtualRangeSegment] = []
        pos = start
        header_len = len(self.header)
        if pos < header_len:
            seg_end = min(end, header_len)
            data = self.header[pos:seg_end]
            segments.append(VirtualRangeSegment(kind="mem", data=data, length=len(data)))
            pos = seg_end
        if pos >= end or not self._virt_starts:
            return segments

        idx = bisect.bisect_right(self._virt_starts, pos) - 1
        idx = max(idx, 0)
        count = len(self._virt_starts)
        while idx < count and pos < end:
            seg_virt_start = self._virt_starts[idx]
            seg_len = self._lengths[idx]
            seg_virt_end = seg_virt_start + seg_len
            if seg_virt_end <= pos:
                idx += 1
                continue
            if seg_virt_start >= end:
                break
            slice_start = max(pos, seg_virt_start)
            slice_end = min(end, seg_virt_end)
            src_offset = self._src_starts[idx] + (slice_start - seg_virt_start)
            role: PlaybackSliceRole = "v" if self._roles[idx] == _ROLE_VIDEO else "a"
            segments.append(
                VirtualRangeSegment(
                    kind="source",
                    src_offset=src_offset,
                    length=slice_end - slice_start,
                    role=role,
                )
            )
            pos = slice_end
            idx += 1
        return segments


@dataclass(frozen=True, slots=True)
class Mp4InterleaveProbeResult:
    status: Literal["normal", "virtual"]
    layout: VirtualMp4Layout | None = None
    metrics: Mp4InterleaveMetrics | None = None


@dataclass(frozen=True, slots=True)
class _Box:
    btype: bytes
    start: int
    header_len: int
    payload_start: int
    end: int


@dataclass(frozen=True, slots=True)
class _LogicalChunk:
    track_idx: int
    chunk_idx: int
    role_code: int
    start_dts_us: int
    src_offset: int
    byte_len: int
    sample_count: int
    sample_desc_idx: int


@dataclass(slots=True)
class _ParsedTrack:
    trak_child_idx: int
    handler: bytes
    role_code: int
    source_co64: bool
    offsets: list[int]
    sizes: list[int]
    dts_us: list[int]
    pts_us: list[int]
    desc_idxs: list[int]

    @property
    def sample_count(self) -> int:
        return len(self.sizes)


def is_mp4_interleave_candidate(file_name: str) -> bool:
    return Path(file_name or "").suffix.lower() in SUPPORTED_MP4_EXTENSIONS


def _pack_box(btype: bytes, payload: bytes) -> bytes:
    total = 8 + len(payload)
    if total > _UINT32_MAX:
        return struct.pack(">I4sQ", 1, btype, 16 + len(payload)) + payload
    return _BOX_HEADER.pack(total, btype) + payload


def _parse_box_header(buf: bytes | memoryview, pos: int, limit: int) -> _Box | None:
    if pos + 8 > len(buf):
        return None
    size, btype = _BOX_HEADER.unpack_from(buf, pos)
    header_len = 8
    if size == 1:
        if pos + 16 > len(buf):
            return None
        (size,) = _UINT64.unpack_from(buf, pos + 8)
        header_len = 16
    elif size == 0:
        size = limit - pos
    box_end = pos + size
    if size < header_len or box_end > limit:
        return None
    return _Box(
        btype=btype,
        start=pos,
        header_len=header_len,
        payload_start=pos + header_len,
        end=box_end,
    )


def _iter_child_boxes(
    buf: bytes | memoryview, start: int, end: int
) -> list[_Box] | None:
    boxes: list[_Box] = []
    pos = start
    while pos < end:
        if pos + 8 > end:
            return None
        size, btype = _BOX_HEADER.unpack_from(buf, pos)
        header_len = 8
        if size == 1:
            if pos + 16 > end:
                return None
            (size,) = _UINT64.unpack_from(buf, pos + 8)
            header_len = 16
        elif size == 0:
            size = end - pos
        box_end = pos + size
        if size < header_len or box_end > end:
            return None
        boxes.append(
            _Box(
                btype=btype,
                start=pos,
                header_len=header_len,
                payload_start=pos + header_len,
                end=box_end,
            )
        )
        pos = box_end
    return boxes


def _find_child(
    buf: bytes | memoryview, parent: _Box, btype: bytes
) -> _Box | None:
    children = _iter_child_boxes(buf, parent.payload_start, parent.end)
    if children is None:
        return None
    for child in children:
        if child.btype == btype:
            return child
    return None


async def discover_mp4_boxes(
    reader: AsyncRandomAccessReader, file_size: int
) -> tuple[bytes, bytes] | None:
    """定位并返回顶层 ``ftyp`` 与 ``moov`` 原始字节；尾置 ``moov`` 可按 ``mdat`` 大小一跳直达。"""
    if file_size < 16:
        return None
    head_len = min(HEAD_PROBE_BYTES, file_size)
    head = await reader.read_exact(0, head_len, cacheable=True)
    if len(head) < 8:
        return None

    ftyp_box: _Box | None = None
    moov_box: _Box | None = None
    pos = 0
    for _ in range(MAX_TOP_LEVEL_BOXES):
        if pos >= file_size:
            break
        if ftyp_box is not None and moov_box is not None and pos >= len(head):
            break
        box: _Box | None
        if pos < len(head):
            box = _parse_box_header(head, pos, file_size)
            if box is None:
                raw_header = await reader.read_exact(
                    pos, min(16, file_size - pos), cacheable=False
                )
                header_box = _parse_box_header(raw_header, 0, file_size - pos)
                if header_box is None:
                    return None
                box = _Box(
                    btype=header_box.btype,
                    start=pos,
                    header_len=header_box.header_len,
                    payload_start=pos + header_box.header_len,
                    end=pos + header_box.end,
                )
        else:
            raw_header = await reader.read_exact(
                pos, min(16, file_size - pos), cacheable=False
            )
            header_box = _parse_box_header(raw_header, 0, file_size - pos)
            if header_box is None:
                return None
            box = _Box(
                btype=header_box.btype,
                start=pos,
                header_len=header_box.header_len,
                payload_start=pos + header_box.header_len,
                end=pos + header_box.end,
            )

        if pos == 0 and box.btype not in _MP4_TOP_LEVEL_TYPES:
            return None
        if box.btype == b"moof":
            return None
        if box.btype == b"ftyp" and ftyp_box is None:
            ftyp_box = box
        elif box.btype == b"moov" and moov_box is None:
            moov_box = box
        if box.end <= pos:
            return None
        pos = box.end
    else:
        return None

    if ftyp_box is None or moov_box is None:
        return None
    ftyp_len = ftyp_box.end - ftyp_box.start
    moov_len = moov_box.end - moov_box.start
    if ftyp_len > MAX_FTYP_BYTES or moov_len > MAX_MOOV_BYTES:
        return None

    if ftyp_box.end <= len(head):
        ftyp_raw = head[ftyp_box.start : ftyp_box.end]
    else:
        ftyp_raw = await reader.read_exact(ftyp_box.start, ftyp_len, cacheable=True)
    if len(ftyp_raw) != ftyp_len:
        return None
    if _UINT32.unpack_from(ftyp_raw, 0)[0] == 0:
        ftyp_raw = _pack_box(b"ftyp", ftyp_raw[ftyp_box.header_len :])

    if moov_box.end <= len(head):
        moov_raw = head[moov_box.start : moov_box.end]
    else:
        # 尾置 moov 不进入播放切片缓存，避免挤占 32 MiB 视频/音频窗口。
        moov_raw = await reader.read_exact(
            moov_box.start,
            moov_len,
            cacheable=moov_box.end <= _MOOV_CACHEABLE_END_LIMIT,
        )
    if len(moov_raw) != moov_len:
        return None
    if _UINT32.unpack_from(moov_raw, 0)[0] == 0:
        moov_raw = _pack_box(b"moov", moov_raw[moov_box.header_len :])
    return ftyp_raw, moov_raw


def _parse_timescale(data: memoryview, box: _Box) -> int | None:
    if box.payload_start + 4 > box.end:
        return None
    version = data[box.payload_start]
    offset = box.payload_start + 4 + (16 if version == 1 else 8)
    if offset + 4 > box.end:
        return None
    timescale = _UINT32.unpack_from(data, offset)[0]
    return timescale if timescale > 0 else None


def _has_external_dref(data: memoryview, minf: _Box) -> bool:
    dinf = _find_child(data, minf, b"dinf")
    if dinf is None:
        return False
    dref = _find_child(data, dinf, b"dref")
    if dref is None or dref.payload_start + 8 > dref.end:
        return False
    entry_count = _UINT32.unpack_from(data, dref.payload_start + 4)[0]
    entries = _iter_child_boxes(data, dref.payload_start + 8, dref.end)
    if entries is None or len(entries) < entry_count:
        return True
    for entry in entries[:entry_count]:
        if entry.payload_start + 4 > entry.end:
            return True
        flags = int.from_bytes(
            data[entry.payload_start + 1 : entry.payload_start + 4], "big"
        )
        if flags & 0x01 == 0:
            return True
    return False


def _is_encrypted_stsd(data: memoryview, stsd: _Box, handler: bytes) -> bool:
    if stsd.payload_start + 8 > stsd.end:
        return True
    entry_count = _UINT32.unpack_from(data, stsd.payload_start + 4)[0]
    entries = _iter_child_boxes(data, stsd.payload_start + 8, stsd.end)
    if entries is None or len(entries) < entry_count:
        return True
    for entry in entries[:entry_count]:
        if entry.btype in _ENCRYPTED_SAMPLE_ENTRIES:
            return True
        child_offset: int | None = None
        if handler == b"vide":
            child_offset = entry.payload_start + _VISUAL_SAMPLE_ENTRY_HEADER_BYTES
        elif handler == b"soun" and entry.payload_start + 10 <= entry.end:
            sound_version = struct.unpack_from(">H", data, entry.payload_start + 8)[0]
            header_len = {0: 28, 1: 44, 2: 64}.get(sound_version)
            if header_len is not None:
                child_offset = entry.payload_start + header_len
        if child_offset is not None and child_offset < entry.end:
            subboxes = _iter_child_boxes(data, child_offset, entry.end)
            if subboxes is not None and any(sub.btype == b"sinf" for sub in subboxes):
                return True
    return False


def _parse_elst_shift_us(
    data: memoryview, trak: _Box, movie_timescale: int, track_timescale: int
) -> int:
    edts = _find_child(data, trak, b"edts")
    if edts is None:
        return 0
    elst = _find_child(data, edts, b"elst")
    if elst is None or elst.payload_start + 8 > elst.end:
        return 0
    version = data[elst.payload_start]
    entry_size = 20 if version == 1 else 12
    entry_count = _UINT32.unpack_from(data, elst.payload_start + 4)[0]
    offset = elst.payload_start + 8
    delay_ticks = 0
    media_start = 0
    found_real = False
    for _ in range(entry_count):
        if offset + entry_size > elst.end:
            break
        if version == 1:
            segment_duration = _UINT64.unpack_from(data, offset)[0]
            media_time = _INT64.unpack_from(data, offset + 8)[0]
        else:
            segment_duration = _UINT32.unpack_from(data, offset)[0]
            media_time = _INT32.unpack_from(data, offset + 4)[0]
        offset += entry_size
        if media_time < 0:
            if not found_real:
                delay_ticks += segment_duration
            continue
        if not found_real:
            media_start = media_time
            found_real = True
    return (delay_ticks * 1_000_000) // movie_timescale - (
        media_start * 1_000_000
    ) // track_timescale


def _parse_stsz(data: memoryview, stsz: _Box | None) -> list[int] | None:
    if stsz is None or stsz.payload_start + 12 > stsz.end:
        return None
    sample_size = _UINT32.unpack_from(data, stsz.payload_start + 4)[0]
    count = _UINT32.unpack_from(data, stsz.payload_start + 8)[0]
    if count > MAX_SAMPLES_PER_TRACK:
        return None
    if count == 0:
        return []
    if sample_size != 0:
        return [sample_size] * count
    table_start = stsz.payload_start + 12
    if table_start + count * 4 > stsz.end:
        return None
    return [val for (val,) in _UINT32.iter_unpack(data[table_start : table_start + count * 4])]


def _parse_stts(
    data: memoryview, stts: _Box | None, sample_count: int
) -> list[int] | None:
    if sample_count == 0:
        return []
    if stts is None or stts.payload_start + 8 > stts.end:
        return None
    entry_count = _UINT32.unpack_from(data, stts.payload_start + 4)[0]
    offset = stts.payload_start + 8
    result: list[int] = []
    for _ in range(entry_count):
        if offset + 8 > stts.end:
            return None
        count, delta = _TWO_UINT32.unpack_from(data, offset)
        offset += 8
        remaining = sample_count - len(result)
        if remaining <= 0:
            break
        take = min(count, remaining)
        result.extend([delta] * take)
    if len(result) != sample_count:
        return None
    return result


def _parse_ctts(data: memoryview, ctts: _Box | None, sample_count: int) -> list[int]:
    if sample_count == 0 or ctts is None or ctts.payload_start + 8 > ctts.end:
        return [0] * sample_count
    version = data[ctts.payload_start]
    entry_count = _UINT32.unpack_from(data, ctts.payload_start + 4)[0]
    offset = ctts.payload_start + 8
    result: list[int] = []
    for _ in range(entry_count):
        if offset + 8 > ctts.end:
            break
        count = _UINT32.unpack_from(data, offset)[0]
        value = (
            _INT32.unpack_from(data, offset + 4)[0]
            if version == 1
            else _UINT32.unpack_from(data, offset + 4)[0]
        )
        offset += 8
        remaining = sample_count - len(result)
        if remaining <= 0:
            break
        result.extend([value] * min(count, remaining))
    if len(result) < sample_count:
        result.extend([0] * (sample_count - len(result)))
    return result


def _parse_chunk_offsets(
    data: memoryview, stbl: _Box
) -> tuple[list[int], bool] | None:
    stco = _find_child(data, stbl, b"stco")
    if stco is not None:
        if stco.payload_start + 8 > stco.end:
            return None
        count = _UINT32.unpack_from(data, stco.payload_start + 4)[0]
        if count > MAX_SAMPLES_PER_TRACK:
            return None
        table_start = stco.payload_start + 8
        if table_start + count * 4 > stco.end:
            return None
        offsets = [
            val
            for (val,) in _UINT32.iter_unpack(
                data[table_start : table_start + count * 4]
            )
        ]
        return offsets, False

    co64 = _find_child(data, stbl, b"co64")
    if co64 is not None:
        if co64.payload_start + 8 > co64.end:
            return None
        count = _UINT32.unpack_from(data, co64.payload_start + 4)[0]
        if count > MAX_SAMPLES_PER_TRACK:
            return None
        table_start = co64.payload_start + 8
        if table_start + count * 8 > co64.end:
            return None
        offsets = [
            val
            for (val,) in _UINT64.iter_unpack(
                data[table_start : table_start + count * 8]
            )
        ]
        return offsets, True
    return None


def _expand_stsc_offsets(
    data: memoryview,
    stsc: _Box | None,
    chunk_offsets: list[int],
    sizes: list[int],
    file_size: int,
) -> tuple[list[int], list[int]] | None:
    sample_count = len(sizes)
    if sample_count == 0:
        return [], []
    if stsc is None or stsc.payload_start + 8 > stsc.end or not chunk_offsets:
        return None
    entry_count = _UINT32.unpack_from(data, stsc.payload_start + 4)[0]
    if entry_count == 0 or entry_count > MAX_STSC_ENTRIES:
        return None
    table_start = stsc.payload_start + 8
    if table_start + entry_count * 12 > stsc.end:
        return None
    entries = list(
        _THREE_UINT32.iter_unpack(data[table_start : table_start + entry_count * 12])
    )
    last_first_chunk = 0
    for first_chunk, samples_per_chunk, sample_desc_idx in entries:
        if (
            first_chunk <= last_first_chunk
            or samples_per_chunk == 0
            or sample_desc_idx == 0
        ):
            return None
        last_first_chunk = first_chunk

    offsets: list[int] = [0] * sample_count
    desc_idxs: list[int] = [1] * sample_count
    sample_idx = 0
    entry_idx = 0
    per_chunk = entries[0][1]
    desc_idx = entries[0][2]
    for chunk_idx, chunk_offset in enumerate(chunk_offsets):
        if sample_idx >= sample_count:
            break
        while entry_idx < len(entries) and entries[entry_idx][0] <= chunk_idx + 1:
            per_chunk = entries[entry_idx][1]
            desc_idx = entries[entry_idx][2]
            entry_idx += 1
        cur_offset = chunk_offset
        for _ in range(per_chunk):
            if sample_idx >= sample_count:
                break
            sample_size = sizes[sample_idx]
            if sample_size > 0 and (cur_offset < 0 or cur_offset + sample_size > file_size):
                return None
            offsets[sample_idx] = cur_offset
            desc_idxs[sample_idx] = desc_idx
            cur_offset += sample_size
            sample_idx += 1
    if sample_idx != sample_count:
        return None
    return offsets, desc_idxs


def _parse_tracks(
    moov_raw: bytes, file_size: int
) -> tuple[list[_ParsedTrack], list[_Box]] | None:
    data = memoryview(moov_raw)
    moov_box = _parse_box_header(data, 0, len(moov_raw))
    if moov_box is None or moov_box.btype != b"moov":
        return None
    moov_children = _iter_child_boxes(data, moov_box.payload_start, moov_box.end)
    if moov_children is None:
        return None
    if any(child.btype == b"mvex" for child in moov_children):
        return None
    mvhd = next((child for child in moov_children if child.btype == b"mvhd"), None)
    if mvhd is None:
        return None
    movie_timescale = _parse_timescale(data, mvhd)
    if movie_timescale is None:
        return None

    tracks: list[_ParsedTrack] = []
    for child_idx, child in enumerate(moov_children):
        if child.btype != b"trak":
            continue
        mdia = _find_child(data, child, b"mdia")
        if mdia is None:
            continue
        minf = _find_child(data, mdia, b"minf")
        if minf is None:
            continue
        stbl = _find_child(data, minf, b"stbl")
        if stbl is None:
            continue
        if _find_child(data, stbl, b"saio") is not None:
            return None
        hdlr = _find_child(data, mdia, b"hdlr")
        mdhd = _find_child(data, mdia, b"mdhd")
        stsd = _find_child(data, stbl, b"stsd")
        if (
            hdlr is None
            or hdlr.payload_start + 12 > hdlr.end
            or mdhd is None
            or stsd is None
        ):
            return None
        handler = bytes(data[hdlr.payload_start + 8 : hdlr.payload_start + 12])
        if _has_external_dref(data, minf) or _is_encrypted_stsd(data, stsd, handler):
            return None
        track_timescale = _parse_timescale(data, mdhd)
        if track_timescale is None:
            return None
        sizes = _parse_stsz(data, _find_child(data, stbl, b"stsz"))
        if sizes is None:
            return None
        durations = _parse_stts(data, _find_child(data, stbl, b"stts"), len(sizes))
        if durations is None:
            return None
        ctts = _parse_ctts(data, _find_child(data, stbl, b"ctts"), len(sizes))
        chunk_info = _parse_chunk_offsets(data, stbl)
        if chunk_info is None:
            return None
        chunk_offsets, source_co64 = chunk_info
        expanded = _expand_stsc_offsets(
            data, _find_child(data, stbl, b"stsc"), chunk_offsets, sizes, file_size
        )
        if expanded is None:
            return None
        offsets, desc_idxs = expanded
        shift_us = _parse_elst_shift_us(data, child, movie_timescale, track_timescale)

        dts_us: list[int] = [0] * len(sizes)
        pts_us: list[int] = [0] * len(sizes)
        dts_ticks = 0
        for idx, delta in enumerate(durations):
            dts_us[idx] = shift_us + (dts_ticks * 1_000_000) // track_timescale
            pts_us[idx] = (
                shift_us + ((dts_ticks + ctts[idx]) * 1_000_000) // track_timescale
            )
            dts_ticks += delta

        role_code = _ROLE_VIDEO if handler == b"vide" else _ROLE_AUDIO
        tracks.append(
            _ParsedTrack(
                trak_child_idx=child_idx,
                handler=handler,
                role_code=role_code,
                source_co64=source_co64,
                offsets=offsets,
                sizes=sizes,
                dts_us=dts_us,
                pts_us=pts_us,
                desc_idxs=desc_idxs,
            )
        )
    return tracks, moov_children


def _nearest_offset_at(
    pts_sorted: list[int], offsets_sorted: list[int], time_us: int
) -> tuple[int, int] | None:
    idx = bisect.bisect_left(pts_sorted, time_us)
    best_pts = 0
    best_offset = 0
    best_dist: int | None = None
    for candidate in (idx - 1, idx):
        if 0 <= candidate < len(pts_sorted):
            dist = abs(pts_sorted[candidate] - time_us)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_pts = pts_sorted[candidate]
                best_offset = offsets_sorted[candidate]
    if best_dist is None:
        return None
    return best_pts, best_offset


def _window_span_bounds(
    pts_sorted: list[int],
    offsets_sorted: list[int],
    sizes_sorted: list[int],
    start_us: int,
    end_us: int,
) -> tuple[int, int] | None:
    left = bisect.bisect_left(pts_sorted, start_us)
    right = bisect.bisect_left(pts_sorted, end_us)
    if right <= left:
        return None
    min_off = offsets_sorted[left]
    max_off = offsets_sorted[left] + sizes_sorted[left]
    for idx in range(left + 1, right):
        off = offsets_sorted[idx]
        min_off = min(min_off, off)
        end_off = off + sizes_sorted[idx]
        max_off = max(max_off, end_off)
    return min_off, max_off


def _compute_metrics(
    video: _ParsedTrack, audio: _ParsedTrack
) -> Mp4InterleaveMetrics | None:
    v_order = sorted(range(video.sample_count), key=lambda i: video.pts_us[i])
    a_order = sorted(range(audio.sample_count), key=lambda i: audio.pts_us[i])
    v_pts = [video.pts_us[i] for i in v_order]
    v_off = [video.offsets[i] for i in v_order]
    v_sz = [video.sizes[i] for i in v_order]
    a_pts = [audio.pts_us[i] for i in a_order]
    a_off = [audio.offsets[i] for i in a_order]
    a_sz = [audio.sizes[i] for i in a_order]

    start_us = min(v_pts[0], a_pts[0])
    end_us = max(v_pts[-1], a_pts[-1])
    if (end_us - start_us) // _METRIC_STEP_US > _MAX_METRIC_STEPS:
        return None

    max_distance = 0
    for time_us in range(start_us, end_us + 1, _METRIC_STEP_US):
        v_near = _nearest_offset_at(v_pts, v_off, time_us)
        a_near = _nearest_offset_at(a_pts, a_off, time_us)
        if v_near is None or a_near is None:
            continue
        if (
            abs(v_near[0] - time_us) > _METRIC_NEAREST_GAP_LIMIT_US
            or abs(a_near[0] - time_us) > _METRIC_NEAREST_GAP_LIMIT_US
        ):
            continue
        distance = abs(v_near[1] - a_near[1])
        max_distance = max(max_distance, distance)

    spans: list[int] = []
    for time_us in range(start_us, end_us + 1, _METRIC_WINDOW_US):
        v_bounds = _window_span_bounds(
            v_pts, v_off, v_sz, time_us, time_us + _METRIC_WINDOW_US
        )
        a_bounds = _window_span_bounds(
            a_pts, a_off, a_sz, time_us, time_us + _METRIC_WINDOW_US
        )
        if v_bounds is None or a_bounds is None:
            continue
        spans.append(max(v_bounds[1], a_bounds[1]) - min(v_bounds[0], a_bounds[0]))

    span_p90 = 0
    if spans:
        spans.sort()
        span_p90 = spans[min(len(spans) - 1, int(len(spans) * 0.9))]
    return Mp4InterleaveMetrics(
        max_distance_bytes=max_distance,
        span_p90_bytes=span_p90,
        video_samples=video.sample_count,
        audio_samples=audio.sample_count,
    )


def _split_track_chunks(track_idx: int, track: _ParsedTrack) -> list[_LogicalChunk]:
    if track.sample_count == 0:
        return []
    chunks: list[_LogicalChunk] = []
    cur_start_dts = track.dts_us[0]
    cur_src_offset = track.offsets[0]
    cur_byte_len = track.sizes[0]
    cur_sample_count = 1
    cur_desc_idx = track.desc_idxs[0]

    for idx in range(1, track.sample_count):
        offset = track.offsets[idx]
        size = track.sizes[idx]
        dts_us = track.dts_us[idx]
        desc_idx = track.desc_idxs[idx]

        should_cut = (
            desc_idx != cur_desc_idx
            or (
                size > 0
                and cur_byte_len > 0
                and offset != cur_src_offset + cur_byte_len
            )
            or (dts_us - cur_start_dts) >= VIRTUAL_CHUNK_MAX_DURATION_US
            or (cur_byte_len + size) > VIRTUAL_CHUNK_MAX_BYTES
        )
        if should_cut:
            chunks.append(
                _LogicalChunk(
                    track_idx=track_idx,
                    chunk_idx=len(chunks),
                    role_code=track.role_code,
                    start_dts_us=cur_start_dts,
                    src_offset=cur_src_offset,
                    byte_len=cur_byte_len,
                    sample_count=cur_sample_count,
                    sample_desc_idx=cur_desc_idx,
                )
            )
            cur_start_dts = dts_us
            cur_src_offset = offset
            cur_byte_len = size
            cur_sample_count = 1
            cur_desc_idx = desc_idx
        else:
            if cur_byte_len == 0 and size > 0:
                cur_src_offset = offset
            cur_byte_len += size
            cur_sample_count += 1

    chunks.append(
        _LogicalChunk(
            track_idx=track_idx,
            chunk_idx=len(chunks),
            role_code=track.role_code,
            start_dts_us=cur_start_dts,
            src_offset=cur_src_offset,
            byte_len=cur_byte_len,
            sample_count=cur_sample_count,
            sample_desc_idx=cur_desc_idx,
        )
    )
    return chunks


def _build_stsc_box(track_chunks: list[_LogicalChunk]) -> bytes:
    entries: list[tuple[int, int, int]] = []
    prev_pair: tuple[int, int] | None = None
    for idx, chunk in enumerate(track_chunks):
        pair = (chunk.sample_count, chunk.sample_desc_idx)
        if pair != prev_pair:
            entries.append((idx + 1, chunk.sample_count, chunk.sample_desc_idx))
            prev_pair = pair
    buf = bytearray(8 + len(entries) * 12)
    _TWO_UINT32.pack_into(buf, 0, 0, len(entries))
    offset = 8
    for first_chunk, samples_per_chunk, sample_desc_idx in entries:
        _THREE_UINT32.pack_into(
            buf, offset, first_chunk, samples_per_chunk, sample_desc_idx
        )
        offset += 12
    return _pack_box(b"stsc", bytes(buf))


def _build_chunk_offset_box(offsets: list[int], *, use_co64: bool) -> bytes:
    if use_co64:
        buf = bytearray(8 + len(offsets) * 8)
        _TWO_UINT32.pack_into(buf, 0, 0, len(offsets))
        pos = 8
        for value in offsets:
            _UINT64.pack_into(buf, pos, value)
            pos += 8
        return _pack_box(b"co64", bytes(buf))
    buf = bytearray(8 + len(offsets) * 4)
    _TWO_UINT32.pack_into(buf, 0, 0, len(offsets))
    pos = 8
    for value in offsets:
        _UINT32.pack_into(buf, pos, value)
        pos += 4
    return _pack_box(b"stco", bytes(buf))


def _rewrite_trak_box(
    data: memoryview,
    trak: _Box,
    stsc_box: bytes,
    offsets_box: bytes,
) -> bytes:
    trak_children = _iter_child_boxes(data, trak.payload_start, trak.end)
    assert trak_children is not None
    parts: list[bytes] = []
    for t_child in trak_children:
        if t_child.btype != b"mdia":
            parts.append(bytes(data[t_child.start : t_child.end]))
            continue
        mdia_children = _iter_child_boxes(data, t_child.payload_start, t_child.end)
        assert mdia_children is not None
        mdia_parts: list[bytes] = []
        for m_child in mdia_children:
            if m_child.btype != b"minf":
                mdia_parts.append(bytes(data[m_child.start : m_child.end]))
                continue
            minf_children = _iter_child_boxes(data, m_child.payload_start, m_child.end)
            assert minf_children is not None
            minf_parts: list[bytes] = []
            for n_child in minf_children:
                if n_child.btype != b"stbl":
                    minf_parts.append(bytes(data[n_child.start : n_child.end]))
                    continue
                stbl_children = _iter_child_boxes(
                    data, n_child.payload_start, n_child.end
                )
                assert stbl_children is not None
                stbl_parts: list[bytes] = []
                offsets_emitted = False
                for s_child in stbl_children:
                    if s_child.btype == b"stsc":
                        stbl_parts.append(stsc_box)
                    elif s_child.btype in (b"stco", b"co64"):
                        if not offsets_emitted:
                            stbl_parts.append(offsets_box)
                            offsets_emitted = True
                    else:
                        stbl_parts.append(bytes(data[s_child.start : s_child.end]))
                minf_parts.append(_pack_box(b"stbl", b"".join(stbl_parts)))
            mdia_parts.append(_pack_box(b"minf", b"".join(minf_parts)))
        parts.append(_pack_box(b"mdia", b"".join(mdia_parts)))
    return _pack_box(b"trak", b"".join(parts))


def _rewrite_moov(
    moov_raw: bytes,
    moov_children: list[_Box],
    stsc_by_trak_child_idx: dict[int, bytes],
    offsets_by_trak_child_idx: dict[int, list[int]],
    *,
    use_co64: bool,
) -> bytes:
    data = memoryview(moov_raw)
    parts: list[bytes] = []
    for child_idx, child in enumerate(moov_children):
        if child_idx in stsc_by_trak_child_idx:
            offsets_box = _build_chunk_offset_box(
                offsets_by_trak_child_idx[child_idx], use_co64=use_co64
            )
            parts.append(
                _rewrite_trak_box(
                    data, child, stsc_by_trak_child_idx[child_idx], offsets_box
                )
            )
        else:
            parts.append(bytes(data[child.start : child.end]))
    return _pack_box(b"moov", b"".join(parts))


def _build_virtual_layout(
    ftyp_raw: bytes,
    moov_raw: bytes,
    moov_children: list[_Box],
    tracks: list[_ParsedTrack],
) -> VirtualMp4Layout:
    per_track_chunks: list[list[_LogicalChunk]] = []
    all_chunks: list[_LogicalChunk] = []
    stsc_by_trak_child_idx: dict[int, bytes] = {}
    for track_idx, track in enumerate(tracks):
        chunks = _split_track_chunks(track_idx, track)
        per_track_chunks.append(chunks)
        if track.sample_count > 0:
            stsc_by_trak_child_idx[track.trak_child_idx] = _build_stsc_box(chunks)
            all_chunks.extend(chunks)

    all_chunks.sort(key=lambda c: (c.start_dts_us, c.track_idx, c.chunk_idx))
    total_mdat_payload = sum(chunk.byte_len for chunk in all_chunks)
    if 8 + total_mdat_payload > _UINT32_MAX:
        mdat_header = struct.pack(">I4sQ", 1, b"mdat", 16 + total_mdat_payload)
    else:
        mdat_header = _BOX_HEADER.pack(8 + total_mdat_payload, b"mdat")

    zero_offsets: dict[int, list[int]] = {
        tracks[track_idx].trak_child_idx: [0] * len(chunks)
        for track_idx, chunks in enumerate(per_track_chunks)
        if tracks[track_idx].sample_count > 0
    }
    source_co64 = any(track.source_co64 for track in tracks)
    sized_moov = _rewrite_moov(
        moov_raw,
        moov_children,
        stsc_by_trak_child_idx,
        zero_offsets,
        use_co64=source_co64,
    )
    est_total = len(ftyp_raw) + len(sized_moov) + len(mdat_header) + total_mdat_payload
    use_co64 = source_co64 or est_total > _UINT32_MAX
    if use_co64 != source_co64:
        sized_moov = _rewrite_moov(
            moov_raw,
            moov_children,
            stsc_by_trak_child_idx,
            zero_offsets,
            use_co64=True,
        )

    real_offsets: dict[int, list[int]] = {
        tracks[track_idx].trak_child_idx: [0] * len(chunks)
        for track_idx, chunks in enumerate(per_track_chunks)
        if tracks[track_idx].sample_count > 0
    }
    virt_starts = array("Q")
    src_starts = array("Q")
    lengths = array("Q")
    roles = bytearray()

    cursor = len(ftyp_raw) + len(sized_moov) + len(mdat_header)
    for chunk in all_chunks:
        trak_child_idx = tracks[chunk.track_idx].trak_child_idx
        real_offsets[trak_child_idx][chunk.chunk_idx] = cursor
        if chunk.byte_len <= 0:
            continue
        if (
            virt_starts
            and roles[-1] == chunk.role_code
            and src_starts[-1] + lengths[-1] == chunk.src_offset
            and virt_starts[-1] + lengths[-1] == cursor
        ):
            lengths[-1] += chunk.byte_len
        else:
            virt_starts.append(cursor)
            src_starts.append(chunk.src_offset)
            lengths.append(chunk.byte_len)
            roles.append(chunk.role_code)
        cursor += chunk.byte_len

    final_moov = _rewrite_moov(
        moov_raw,
        moov_children,
        stsc_by_trak_child_idx,
        real_offsets,
        use_co64=use_co64,
    )
    if len(final_moov) != len(sized_moov):
        raise ValueError("moov size changed between sizing and offset passes")

    return VirtualMp4Layout(
        header=ftyp_raw + final_moov + mdat_header,
        virt_starts=virt_starts,
        src_starts=src_starts,
        lengths=lengths,
        roles=roles,
        total_mdat_payload=total_mdat_payload,
    )


def analyze_and_build_virtual_mp4_from_boxes(
    ftyp_raw: bytes,
    moov_raw: bytes,
    file_size: int,
) -> Mp4InterleaveProbeResult:
    """基于已提取的 ``ftyp`` / ``moov`` 字节执行交错检测与按需虚拟重交错构建。"""
    parsed = _parse_tracks(moov_raw, file_size)
    if parsed is None:
        return Mp4InterleaveProbeResult(status="normal")
    tracks, moov_children = parsed
    video_tracks = [t for t in tracks if t.handler == b"vide" and t.sample_count > 0]
    audio_tracks = [t for t in tracks if t.handler == b"soun" and t.sample_count > 0]
    if not video_tracks or not audio_tracks:
        return Mp4InterleaveProbeResult(status="normal")
    video = max(video_tracks, key=lambda t: sum(t.sizes))
    audio = max(audio_tracks, key=lambda t: sum(t.sizes))
    metrics = _compute_metrics(video, audio)
    if metrics is None:
        return Mp4InterleaveProbeResult(status="normal")
    if not metrics.is_abnormal:
        return Mp4InterleaveProbeResult(status="normal", metrics=metrics)
    layout = _build_virtual_layout(ftyp_raw, moov_raw, moov_children, tracks)
    return Mp4InterleaveProbeResult(status="virtual", layout=layout, metrics=metrics)


async def probe_and_build_virtual_mp4(
    reader: AsyncRandomAccessReader,
    file_size: int,
    *,
    media_id: int | None = None,
) -> Mp4InterleaveProbeResult:
    """探测 MP4 交错状况；超过阈值时构建虚拟重交错布局，其余情况安全回退原文件直通。"""
    boxes = await discover_mp4_boxes(reader, file_size)
    if boxes is None:
        return Mp4InterleaveProbeResult(status="normal")
    ftyp_raw, moov_raw = boxes
    try:
        result = await asyncio.to_thread(
            analyze_and_build_virtual_mp4_from_boxes,
            ftyp_raw,
            moov_raw,
            file_size,
        )
        if result.status == "virtual" and result.metrics is not None and result.layout is not None:
            logger.info(
                "启用虚拟 MP4 重交错 media_id={} max_distance_bytes={} span_p90_bytes={} "
                "virtual_segments={} virtual_size={} source_size={}",
                media_id,
                result.metrics.max_distance_bytes,
                result.metrics.span_p90_bytes,
                result.layout.segment_count,
                result.layout.total_size,
                file_size,
            )
        return result
    except Exception as exc:
        logger.warning(
            "MP4 交错探测失败，回退原文件直通 media_id={} error_type={} detail={}",
            media_id,
            type(exc).__name__,
            exc,
        )
        return Mp4InterleaveProbeResult(status="normal")


__all__ = [
    "ABNORMAL_INTERLEAVE_THRESHOLD_BYTES",
    "HEAD_PROBE_BYTES",
    "MAX_FTYP_BYTES",
    "MAX_MOOV_BYTES",
    "MAX_SAMPLES_PER_TRACK",
    "MAX_STSC_ENTRIES",
    "MAX_TOP_LEVEL_BOXES",
    "SUPPORTED_MP4_EXTENSIONS",
    "VIRTUAL_CHUNK_MAX_BYTES",
    "VIRTUAL_CHUNK_MAX_DURATION_US",
    "AsyncRandomAccessReader",
    "Mp4InterleaveMetrics",
    "Mp4InterleaveProbeResult",
    "PlaybackSliceRole",
    "VirtualMp4Layout",
    "VirtualRangeSegment",
    "analyze_and_build_virtual_mp4_from_boxes",
    "discover_mp4_boxes",
    "is_mp4_interleave_candidate",
    "probe_and_build_virtual_mp4",
]
