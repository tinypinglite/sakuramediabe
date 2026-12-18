from __future__ import annotations

import asyncio
import io
import math
import struct
from pathlib import Path

import av
import pytest

from src.service.playback import virtual_mp4_interleave as vmp4

_GAP_70_MIB = 70 * 1024 * 1024
_GAP_32_MIB = 32 * 1024 * 1024
_SPHERICAL_V1_UUID = bytes.fromhex("ffcc8263f8554a938814587a02521fdd")


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _parse_children(raw: bytes, start: int = 0, end: int | None = None) -> list[tuple[bytes, int, int, int]]:
    limit = len(raw) if end is None else end
    out: list[tuple[bytes, int, int, int]] = []
    pos = start
    while pos < limit:
        size, btype = struct.unpack_from(">I4s", raw, pos)
        header_len = 8
        if size == 1:
            (size,) = struct.unpack_from(">Q", raw, pos + 8)
            header_len = 16
        elif size == 0:
            size = limit - pos
        out.append((btype, pos, pos + header_len, pos + size))
        pos += size
    return out


def _generate_pyav_mp4(tmp_path: Path, codec_name: str) -> Path:
    path = tmp_path / f"sample_{codec_name}.mp4"
    with av.open(str(path), mode="w") as out:
        vstream = out.add_stream(codec_name, rate=10)
        vstream.width = 64
        vstream.height = 64
        vstream.pix_fmt = "yuv420p"
        vstream.options = {"g": "10", "bf": "2"} if codec_name == "libx264" else {"x265-params": "log-level=error:keyint=10:bframes=2"}
        astream = out.add_stream("aac", rate=44100)
        astream.layout = "stereo"

        for idx in range(25):
            frame = av.VideoFrame(64, 64, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([(idx * 9) % 256]) * plane.buffer_size)
            for pkt in vstream.encode(frame):
                out.mux(pkt)
        for pkt in vstream.encode():
            out.mux(pkt)

        # 生成约 2.5 秒静音 PCM 音频帧。
        samples_per_frame = 1024
        total_audio_frames = math.ceil(2.5 * 44100 / samples_per_frame)
        for idx in range(total_audio_frames):
            aframe = av.AudioFrame(format="fltp", layout="stereo", samples=samples_per_frame)
            aframe.sample_rate = 44100
            aframe.pts = idx * samples_per_frame
            for plane in aframe.planes:
                plane.update(bytes(plane.buffer_size))
            for pkt in astream.encode(aframe):
                out.mux(pkt)
        for pkt in astream.encode():
            out.mux(pkt)
    return path


class SparseMp4Reader:
    """用区间映射模拟超大间距 MP4，无需真的分配 70 MiB 空白磁盘文件。"""

    def __init__(self, extents: list[tuple[int, bytes]], total_size: int) -> None:
        self.extents = sorted(extents, key=lambda item: item[0])
        self.total_size = total_size
        self.reads: list[tuple[int, int, bool]] = []

    def read_bytes(self, offset: int, length: int) -> bytes:
        out = bytearray(length)
        end = offset + length
        for ext_start, ext_data in self.extents:
            ext_end = ext_start + len(ext_data)
            if ext_end <= offset:
                continue
            if ext_start >= end:
                break
            ov_start = max(offset, ext_start)
            ov_end = min(end, ext_end)
            out[ov_start - offset : ov_end - offset] = ext_data[
                ov_start - ext_start : ov_end - ext_start
            ]
        return bytes(out)

    async def read_exact(
        self, offset: int, length: int, *, cacheable: bool = True
    ) -> bytes:
        self.reads.append((offset, length, cacheable))
        return self.read_bytes(offset, length)


def _rewrite_stsd_with_vr_boxes(stsd_raw: bytes) -> bytes:
    header_len = 8
    version_flags_count = stsd_raw[header_len : header_len + 8]
    entries = _parse_children(stsd_raw, header_len + 8, len(stsd_raw))
    new_entries: list[bytes] = []
    for btype, start, payload_start, end in entries:
        svhd = _box(b"svhd", struct.pack(">I", 0) + b"sakura\x00")
        prhd = _box(b"prhd", struct.pack(">Iiii", 0, 0, 0, 0))
        equi = _box(b"equi", struct.pack(">IIIII", 0, 0, 0, 0, 0))
        proj = _box(b"proj", prhd + equi)
        sv3d = _box(b"sv3d", svhd + proj)
        st3d = _box(b"st3d", struct.pack(">IB", 0, 2))
        entry_payload = stsd_raw[payload_start:end] + sv3d + st3d
        new_entries.append(_box(btype, entry_payload))
    return _box(b"stsd", version_flags_count + b"".join(new_entries))


def _build_sparse_mp4_from_pyav(
    mp4_path: Path,
    *,
    gap_bytes: int,
    tail_moov: bool = False,
    inject_vr_boxes: bool = False,
) -> tuple[SparseMp4Reader, bytes, int]:
    raw = mp4_path.read_bytes()
    top = _parse_children(raw)
    ftyp_raw = next(raw[s:e] for t, s, _p, e in top if t == b"ftyp")
    moov_raw = next(raw[s:e] for t, s, _p, e in top if t == b"moov")

    moov_children = _parse_children(moov_raw, 8)
    video_data = bytearray()
    audio_data = bytearray()

    def build_moov(video_base: int, audio_base: int) -> bytes:
        new_moov_children: list[bytes] = []
        v_cursor = 0
        a_cursor = 0
        for btype, s, p, e in moov_children:
            if btype != b"trak":
                new_moov_children.append(moov_raw[s:e])
                continue
            trak_raw = moov_raw[s:e]
            trak_children = _parse_children(trak_raw, 8)
            mdia = next(item for item in trak_children if item[0] == b"mdia")
            mdia_raw = trak_raw[mdia[1] : mdia[3]]
            mdia_children = _parse_children(mdia_raw, 8)
            hdlr = next(item for item in mdia_children if item[0] == b"hdlr")
            handler = mdia_raw[hdlr[2] + 8 : hdlr[2] + 12]
            is_video = handler == b"vide"

            minf = next(item for item in mdia_children if item[0] == b"minf")
            minf_raw = mdia_raw[minf[1] : minf[3]]
            minf_children = _parse_children(minf_raw, 8)
            stbl = next(item for item in minf_children if item[0] == b"stbl")
            stbl_raw = minf_raw[stbl[1] : stbl[3]]
            stbl_children = _parse_children(stbl_raw, 8)

            stsz = next(item for item in stbl_children if item[0] == b"stsz")
            fixed = struct.unpack_from(">I", stbl_raw, stsz[2] + 4)[0]
            count = struct.unpack_from(">I", stbl_raw, stsz[2] + 8)[0]
            sizes = (
                [fixed] * count
                if fixed
                else [
                    val
                    for (val,) in struct.iter_unpack(
                        ">I", stbl_raw[stsz[2] + 12 : stsz[2] + 12 + count * 4]
                    )
                ]
            )
            stsc = next(item for item in stbl_children if item[0] == b"stsc")
            stsc_count = struct.unpack_from(">I", stbl_raw, stsc[2] + 4)[0]
            stsc_entries = list(
                struct.iter_unpack(
                    ">III", stbl_raw[stsc[2] + 8 : stsc[2] + 8 + stsc_count * 12]
                )
            )
            chunk_box = next(item for item in stbl_children if item[0] in (b"stco", b"co64"))
            c_count = struct.unpack_from(">I", stbl_raw, chunk_box[2] + 4)[0]
            fmt = ">Q" if chunk_box[0] == b"co64" else ">I"
            step = 8 if chunk_box[0] == b"co64" else 4
            old_chunk_offsets = [
                val
                for (val,) in struct.iter_unpack(
                    fmt, stbl_raw[chunk_box[2] + 8 : chunk_box[2] + 8 + c_count * step]
                )
            ]

            sample_offsets: list[int] = []
            si = 0
            ei = 0
            spc = stsc_entries[0][1]
            for ci, off in enumerate(old_chunk_offsets):
                while ei < len(stsc_entries) and stsc_entries[ei][0] <= ci + 1:
                    spc = stsc_entries[ei][1]
                    ei += 1
                cur = off
                for _ in range(spc):
                    if si >= count:
                        break
                    sample_offsets.append(cur)
                    cur += sizes[si]
                    si += 1

            # 首次调用时把各轨 sample 字节连续塞进各自大块。
            if video_base == 0 and audio_base == 0:
                target = video_data if is_video else audio_data
                for off, sz in zip(sample_offsets, sizes, strict=True):
                    target.extend(raw[off : off + sz])

            new_offset = video_base if is_video else audio_base
            if is_video:
                v_cursor += sum(sizes)
            else:
                a_cursor += sum(sizes)

            new_stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, count, 1))
            new_co64 = _box(b"co64", struct.pack(">IIQ", 0, 1, new_offset))

            new_stbl_children: list[bytes] = []
            for st_t, st_s, _st_p, st_e in stbl_children:
                if st_t == b"stsc":
                    new_stbl_children.append(new_stsc)
                elif st_t in (b"stco", b"co64"):
                    new_stbl_children.append(new_co64)
                elif st_t == b"stsd" and is_video and inject_vr_boxes:
                    new_stbl_children.append(
                        _rewrite_stsd_with_vr_boxes(stbl_raw[st_s:st_e])
                    )
                else:
                    new_stbl_children.append(stbl_raw[st_s:st_e])

            new_minf_children = [
                _box(b"stbl", b"".join(new_stbl_children)) if nt == b"stbl" else minf_raw[ns:ne]
                for nt, ns, _np, ne in minf_children
            ]
            new_mdia_children = [
                _box(b"minf", b"".join(new_minf_children)) if mt == b"minf" else mdia_raw[ms:me]
                for mt, ms, _mp, me in mdia_children
            ]
            new_trak_children = [
                _box(b"mdia", b"".join(new_mdia_children)) if tt == b"mdia" else trak_raw[ts:te]
                for tt, ts, _tp, te in trak_children
            ]
            if inject_vr_boxes and is_video:
                new_trak_children.append(
                    _box(b"uuid", _SPHERICAL_V1_UUID + b"<rdf:SphericalVideo/>")
                )
            new_moov_children.append(_box(b"trak", b"".join(new_trak_children)))
        return _box(b"moov", b"".join(new_moov_children))

    dummy_moov = build_moov(0, 0)
    mdat_payload_len = len(video_data) + gap_bytes + len(audio_data)
    mdat_header = struct.pack(">I4s", 8 + mdat_payload_len, b"mdat")

    if tail_moov:
        v_base = len(ftyp_raw) + len(mdat_header)
        a_base = v_base + len(video_data) + gap_bytes
        final_moov = build_moov(v_base, a_base)
        moov_offset = v_base + mdat_payload_len
        extents = [
            (0, ftyp_raw + mdat_header + bytes(video_data)),
            (a_base, bytes(audio_data) + final_moov),
        ]
        total_size = moov_offset + len(final_moov)
    else:
        v_base = len(ftyp_raw) + len(dummy_moov) + len(mdat_header)
        a_base = v_base + len(video_data) + gap_bytes
        final_moov = build_moov(v_base, a_base)
        assert len(final_moov) == len(dummy_moov)
        extents = [
            (0, ftyp_raw + final_moov + mdat_header + bytes(video_data)),
            (a_base, bytes(audio_data)),
        ]
        total_size = v_base + mdat_payload_len

    return SparseMp4Reader(extents, total_size), final_moov, total_size


def _materialize_virtual(layout: vmp4.VirtualMp4Layout, reader: SparseMp4Reader) -> bytes:
    parts: list[bytes] = []
    for seg in layout.resolve_range(0, layout.total_size):
        if seg.kind == "mem":
            parts.append(seg.data)
        else:
            parts.append(reader.read_bytes(seg.src_offset, seg.length))
    return b"".join(parts)


@pytest.mark.parametrize("codec_name", ("libx264", "libx265"))
def test_virtual_mp4_h264_and_hevc_decode_with_pyav_and_preserve_vr_boxes(
    tmp_path: Path, codec_name: str
) -> None:
    mp4_path = _generate_pyav_mp4(tmp_path, codec_name)
    reader, _moov, total_size = _build_sparse_mp4_from_pyav(
        mp4_path, gap_bytes=_GAP_70_MIB, tail_moov=True, inject_vr_boxes=True
    )

    result = asyncio.run(
        vmp4.probe_and_build_virtual_mp4(reader, total_size, media_id=42)
    )
    assert result.status == "virtual"
    assert result.layout is not None
    assert result.metrics is not None
    assert result.metrics.max_distance_bytes > vmp4.ABNORMAL_INTERLEAVE_THRESHOLD_BYTES

    # 尾置 moov 必须一跳定位，且标记为不可缓存，不污染播放切片缓存。
    assert any(not cacheable and length > 16 for _off, length, cacheable in reader.reads)

    virtual_bytes = _materialize_virtual(result.layout, reader)
    assert len(virtual_bytes) == result.layout.total_size
    assert virtual_bytes[4:8] == b"ftyp"
    top_boxes = [btype for btype, _s, _p, _e in _parse_children(virtual_bytes)]
    assert top_boxes[:2] == [b"ftyp", b"moov"]

    # VR V1 uuid 与 V2 sv3d/st3d、ctts、edts/elst 均必须原样保留。
    assert _SPHERICAL_V1_UUID in virtual_bytes
    assert b"sv3d" in virtual_bytes
    assert b"st3d" in virtual_bytes
    assert b"ctts" in virtual_bytes
    assert b"elst" in virtual_bytes

    # 虚拟重交错后的 MP4 再次分析应回归正常交错。
    re_reader = SparseMp4Reader([(0, virtual_bytes)], len(virtual_bytes))
    re_result = asyncio.run(
        vmp4.probe_and_build_virtual_mp4(re_reader, len(virtual_bytes), media_id=42)
    )
    assert re_result.status == "normal"
    assert re_result.metrics is not None
    assert re_result.metrics.max_distance_bytes <= 8 * 1024 * 1024

    # 任意 Range 切片应与完整虚拟文件字节严格一致。
    for start, end in (
        (0, 128),
        (len(result.layout.header) - 16, len(result.layout.header) + 64),
        (len(virtual_bytes) - 256, len(virtual_bytes)),
    ):
        segs = result.layout.resolve_range(start, end)
        sliced = b"".join(
            seg.data if seg.kind == "mem" else reader.read_bytes(seg.src_offset, seg.length)
            for seg in segs
        )
        assert sliced == virtual_bytes[start:end]

    # 用真实 PyAV 打开并完整解码虚拟 MP4，确认帧数与音频均可正常解出。
    with av.open(str(mp4_path)) as orig:
        orig_v_count = sum(1 for _ in orig.decode(video=0))
    with av.open(str(mp4_path)) as orig:
        orig_a_count = sum(1 for _ in orig.decode(audio=0))

    with av.open(io.BytesIO(virtual_bytes), format="mp4") as virt:
        virt_v_count = sum(1 for _ in virt.decode(video=0))
    with av.open(io.BytesIO(virtual_bytes), format="mp4") as virt:
        virt_a_count = sum(1 for _ in virt.decode(audio=0))

    assert virt_v_count == orig_v_count == 25
    assert virt_a_count == orig_a_count > 0


def test_normal_mp4_and_tail_moov_within_threshold_passthrough(tmp_path: Path) -> None:
    mp4_path = _generate_pyav_mp4(tmp_path, "libx264")
    normal_raw = mp4_path.read_bytes()
    normal_reader = SparseMp4Reader([(0, normal_raw)], len(normal_raw))
    normal_result = asyncio.run(
        vmp4.probe_and_build_virtual_mp4(normal_reader, len(normal_raw), media_id=1)
    )
    assert normal_result.status == "normal"
    assert normal_result.layout is None

    reader_32m, _moov, total_32m = _build_sparse_mp4_from_pyav(
        mp4_path, gap_bytes=_GAP_32_MIB, tail_moov=True
    )
    result_32m = asyncio.run(
        vmp4.probe_and_build_virtual_mp4(reader_32m, total_32m, media_id=2)
    )
    assert result_32m.status == "normal"
    assert result_32m.layout is None
    assert result_32m.metrics is not None
    assert result_32m.metrics.max_distance_bytes <= vmp4.ABNORMAL_INTERLEAVE_THRESHOLD_BYTES


def test_virtual_mp4_upgrades_stco_to_co64_when_total_exceeds_uint32() -> None:
    huge_size = 0xFFFF_FFFF + 1024
    ftyp_raw = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")

    def make_track(handler: bytes, sample_size: int, sample_offset: int) -> bytes:
        tkhd = _box(b"tkhd", struct.pack(">I", 0) + bytes(80))
        mdhd = _box(b"mdhd", struct.pack(">IIII", 0, 0, 0, 1000) + bytes(8))
        hdlr = _box(b"hdlr", struct.pack(">II4s", 0, 0, handler) + bytes(12))
        entry = (
            _box(b"avc1", bytes(78)) if handler == b"vide" else _box(b"mp4a", bytes(28))
        )
        stsd = _box(b"stsd", struct.pack(">II", 0, 1) + entry)
        stts = _box(b"stts", struct.pack(">IIII", 0, 1, 1, 1000))
        stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
        stsz = _box(b"stsz", struct.pack(">III", 0, sample_size, 1))
        stco = _box(b"stco", struct.pack(">III", 0, 1, sample_offset))
        stbl = _box(b"stbl", stsd + stts + stsc + stsz + stco)
        minf = _box(b"minf", stbl)
        mdia = _box(b"mdia", mdhd + hdlr + minf)
        return _box(b"trak", tkhd + mdia)

    mvhd = _box(b"mvhd", struct.pack(">IIII", 0, 0, 0, 1000) + bytes(84))
    # 源 stco 均为合法 uint32，但总 payload > 4 GiB，必须升级为 co64 与 16 字节 mdat 头。
    v_trak = make_track(b"vide", 0xF000_0000, 1024)
    a_trak = make_track(b"soun", 0x2000_0000, 0xF000_0400 + 80 * 1024 * 1024)
    moov_raw = _box(b"moov", mvhd + v_trak + a_trak)

    result = vmp4.analyze_and_build_virtual_mp4_from_boxes(
        ftyp_raw, moov_raw, huge_size * 2
    )
    assert result.status == "virtual"
    assert result.layout is not None
    assert b"co64" in result.layout.header
    assert b"stco" not in result.layout.header
    mdat_size_field, mdat_type = struct.unpack_from(
        ">I4s", result.layout.header, len(result.layout.header) - 16
    )
    assert mdat_size_field == 1
    assert mdat_type == b"mdat"


def test_unsupported_mp4_structures_fall_back_to_normal(tmp_path: Path) -> None:
    mp4_path = _generate_pyav_mp4(tmp_path, "libx264")
    raw = mp4_path.read_bytes()
    top = _parse_children(raw)
    ftyp_raw = next(raw[s:e] for t, s, _p, e in top if t == b"ftyp")
    moov_raw = next(raw[s:e] for t, s, _p, e in top if t == b"moov")

    # 1. 含 moof 分片盒
    frag_bytes = ftyp_raw + moov_raw + _box(b"moof", bytes(16))
    frag_res = asyncio.run(
        vmp4.probe_and_build_virtual_mp4(
            SparseMp4Reader([(0, frag_bytes)], len(frag_bytes)), len(frag_bytes)
        )
    )
    assert frag_res.status == "normal"

    # 2. 含 mvex 盒
    mvex_moov = _box(b"moov", moov_raw[8:] + _box(b"mvex", bytes(16)))
    assert vmp4.analyze_and_build_virtual_mp4_from_boxes(ftyp_raw, mvex_moov, len(raw)).status == "normal"

    # 3. 加密轨 encv
    enc_moov = moov_raw.replace(b"avc1", b"encv", 1)
    assert vmp4.analyze_and_build_virtual_mp4_from_boxes(ftyp_raw, enc_moov, len(raw)).status == "normal"

    # 4. 超大 moov (> 64 MiB)
    huge_moov_header = struct.pack(">I4s", vmp4.MAX_MOOV_BYTES + 16, b"moov")
    huge_total = len(ftyp_raw) + vmp4.MAX_MOOV_BYTES + 16
    assert (
        asyncio.run(
            vmp4.probe_and_build_virtual_mp4(
                SparseMp4Reader([(0, ftyp_raw + huge_moov_header)], huge_total), huge_total
            )
        ).status
        == "normal"
    )

    # 5. 样本偏移越界
    assert vmp4.analyze_and_build_virtual_mp4_from_boxes(ftyp_raw, moov_raw, 100).status == "normal"


def test_head_moov_stops_scanning_without_extra_moof_probe() -> None:
    ftyp_raw = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    moov_payload = bytes(100 * 1024)
    moov_raw = _box(b"moov", moov_payload)
    mdat_raw = _box(b"mdat", bytes(1024))
    data = ftyp_raw + moov_raw + mdat_raw
    reader = SparseMp4Reader([(0, data)], len(data))

    boxes = asyncio.run(vmp4.discover_mp4_boxes(reader, len(data)))
    assert boxes == (ftyp_raw, moov_raw)
    moov_end = len(ftyp_raw) + len(moov_raw)
    assert all(offset < moov_end for offset, _length, _cacheable in reader.reads)


def test_probe_propagates_reader_errors_instead_of_swallowing() -> None:
    class FailingReader:
        async def read_exact(
            self, _offset: int, _length: int, *, cacheable: bool = True
        ) -> bytes:
            raise RuntimeError("upstream boom")

    with pytest.raises(RuntimeError, match="upstream boom"):
        asyncio.run(vmp4.probe_and_build_virtual_mp4(FailingReader(), 1024, media_id=7))


def test_saio_box_falls_back_to_normal(tmp_path: Path) -> None:
    mp4_path = _generate_pyav_mp4(tmp_path, "libx264")
    _reader, moov_raw, total_size = _build_sparse_mp4_from_pyav(
        mp4_path, gap_bytes=_GAP_70_MIB, tail_moov=False
    )
    ftyp_raw = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    moov_children = _parse_children(moov_raw, 8)
    new_moov_children: list[bytes] = []
    injected = False
    for btype, s, _p, e in moov_children:
        if btype == b"trak" and not injected:
            trak_raw = moov_raw[s:e]
            trak_children = _parse_children(trak_raw, 8)
            new_trak: list[bytes] = []
            for tt, ts, _tp, te in trak_children:
                if tt != b"mdia":
                    new_trak.append(trak_raw[ts:te])
                    continue
                mdia_raw = trak_raw[ts:te]
                new_mdia: list[bytes] = []
                for mt, ms, _mp, me in _parse_children(mdia_raw, 8):
                    if mt != b"minf":
                        new_mdia.append(mdia_raw[ms:me])
                        continue
                    minf_raw = mdia_raw[ms:me]
                    new_minf: list[bytes] = []
                    for nt, ns, _np, ne in _parse_children(minf_raw, 8):
                        if nt != b"stbl":
                            new_minf.append(minf_raw[ns:ne])
                            continue
                        stbl_raw = minf_raw[ns:ne]
                        saio = _box(b"saio", struct.pack(">III", 0, 1, 0))
                        new_minf.append(_box(b"stbl", stbl_raw[8:] + saio))
                        injected = True
                    new_mdia.append(_box(b"minf", b"".join(new_minf)))
                new_trak.append(_box(b"mdia", b"".join(new_mdia)))
            new_moov_children.append(_box(b"trak", b"".join(new_trak)))
        else:
            new_moov_children.append(moov_raw[s:e])
    assert injected
    saio_moov = _box(b"moov", b"".join(new_moov_children))
    assert (
        vmp4.analyze_and_build_virtual_mp4_from_boxes(ftyp_raw, saio_moov, total_size).status
        == "normal"
    )


def test_selects_largest_video_track_instead_of_cover_track(tmp_path: Path) -> None:
    mp4_path = _generate_pyav_mp4(tmp_path, "libx264")
    _reader, moov_raw, total_size = _build_sparse_mp4_from_pyav(
        mp4_path, gap_bytes=_GAP_70_MIB, tail_moov=False
    )
    ftyp_raw = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    tkhd = _box(b"tkhd", struct.pack(">I", 0) + bytes(80))
    mdhd = _box(b"mdhd", struct.pack(">IIII", 0, 0, 0, 1000) + bytes(8))
    hdlr = _box(b"hdlr", struct.pack(">II4s", 0, 0, b"vide") + bytes(12))
    stsd = _box(b"stsd", struct.pack(">II", 0, 1) + _box(b"jpeg", bytes(78)))
    stts = _box(b"stts", struct.pack(">IIII", 0, 1, 1, 1000))
    stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
    stsz = _box(b"stsz", struct.pack(">III", 0, 16, 1))
    stco = _box(b"stco", struct.pack(">III", 0, 1, 0))
    cover_trak = _box(
        b"trak",
        tkhd + _box(b"mdia", mdhd + hdlr + _box(b"minf", _box(b"stbl", stsd + stts + stsc + stsz + stco))),
    )
    # 把 1 帧封面轨插在主视频轨之前。
    moov_children = _parse_children(moov_raw, 8)
    mvhd_raw = moov_raw[moov_children[0][1] : moov_children[0][3]]
    rest = b"".join(moov_raw[s:e] for _t, s, _p, e in moov_children[1:])
    with_cover_moov = _box(b"moov", mvhd_raw + cover_trak + rest)

    result = vmp4.analyze_and_build_virtual_mp4_from_boxes(
        ftyp_raw, with_cover_moov, total_size
    )
    assert result.status == "virtual"
    assert result.metrics is not None
    assert result.metrics.video_samples == 25
