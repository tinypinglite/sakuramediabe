"""NFO 解析器与外部侧车元数据入库单测。"""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image as PillowImage

from src.model import Actor, Movie, MovieActor, MovieTag, Tag
from src.plugins.provider_protocol import ExternalScanEntry
from src.service.catalog.actor_resolution_service import ActorLookupIndex
from src.service.catalog.nfo_import_service import (
    DirSidecarIndex,
    import_movie_from_nfo,
    is_dedicated_movie_directory,
    match_sidecar_images,
    match_sidecar_nfo,
)
from src.service.catalog.nfo_parser import parse_movie_nfo
from src.service.catalog.ownership_gateway import (
    MANUAL_MOVIE_FIELD_OWNER,
    NFO_FIELD_OWNER,
    update_movie_host_manual,
    update_movie_host_unowned,
)
from src.service.playback.strm_export_nfo import NfoActorInput, render_movie_nfo


def _jpeg_bytes(size: tuple[int, int] = (400, 260)) -> bytes:
    buf = BytesIO()
    PillowImage.new("RGB", size, color=(120, 40, 80)).save(buf, format="JPEG")
    return buf.getvalue()


def _entry(rel: str, kind: str = "video") -> ExternalScanEntry:
    name = rel.rsplit("/", 1)[-1]
    return ExternalScanEntry(
        source_ref={"rel": rel},
        relative_path=rel,
        name=name,
        kind=kind,  # type: ignore[arg-type]
        size_bytes=1024,
        modified_at=datetime(2026, 1, 1),
    )


def test_parse_nfo_round_trip_with_strm_export_strips_duplicate_number_prefix():
    raw = render_movie_nfo(
        movie_number="SSIS-001",
        title="测试影片标题",
        summary="完整剧情简介",
        release_date=datetime(2025, 6, 15),
        runtime_minutes=125,
        maker_name="S1 NO.1 STYLE",
        director_name="测试导演",
        series_name="经典系列",
        genres=("单体作品", "4K"),
        tags=("高画质",),
        actors=(NfoActorInput(actor_id=1, display_name="三上悠亚"),),
    )
    parsed = parse_movie_nfo(raw)
    assert parsed is not None
    assert parsed.movie_number == "SSIS-001"
    # render_movie_nfo 会拼 "SSIS-001 测试影片标题"，回读必须自动剥离重复前缀。
    assert parsed.title == "测试影片标题"
    assert parsed.summary == "完整剧情简介"
    assert parsed.release_date == datetime(2025, 6, 15)
    assert parsed.duration_minutes == 125
    assert parsed.maker_name == "S1 NO.1 STYLE"
    assert parsed.director_name == "测试导演"
    assert parsed.series_name == "经典系列"
    assert parsed.actors == ("三上悠亚",)
    assert set(parsed.tags) == {"单体作品", "4K", "高画质"}


def test_parse_nfo_rejects_doctype_xxe_and_handles_mdcx_tags():
    xxe = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><movie><num>ABP-100</num></movie>'
    assert parse_movie_nfo(xxe) is None

    mdcx = """<?xml version="1.0" encoding="utf-8"?>
    <movie>
      <num>ABP-123</num>
      <id>999999</id>
      <title>MDCX 标题</title>
      <outline>简短介绍</outline>
      <releasedate>2024/03/08</releasedate>
      <runtime>110 min</runtime>
      <studio>Prestige</studio>
      <set>系列A</set>
      <actor><name>凉森玲梦</name><type>Actor</type></actor>
      <actor><name>某导演</name><type>Director</type></actor>
      <tag>无</tag>
      <tag>ABP-123</tag>
      <genre>制服</genre>
    </movie>""".encode("utf-8")
    parsed = parse_movie_nfo(mdcx)
    assert parsed is not None
    assert parsed.movie_number == "ABP-123"
    assert parsed.title == "MDCX 标题"
    assert parsed.summary == "简短介绍"
    assert parsed.release_date == datetime(2024, 3, 8)
    assert parsed.duration_minutes == 110
    assert parsed.maker_name == "Prestige"
    assert parsed.series_name == "系列A"
    assert parsed.actors == ("凉森玲梦",)
    assert parsed.tags == ("制服",)


def test_match_sidecar_nfo_prevents_generic_movie_nfo_leak_in_multi_movie_dir():
    v1 = _entry("root/SSIS-001.mp4")
    v2 = _entry("root/SSIS-002.mp4")
    generic_nfo = _entry("root/movie.nfo", kind="nfo")
    exact_nfo = _entry("root/SSIS-001.nfo", kind="nfo")

    assert is_dedicated_movie_directory([v1, v2]) is False
    sidecars = DirSidecarIndex(
        nfos=(generic_nfo, exact_nfo), is_dedicated_single_movie_dir=False
    )
    assert match_sidecar_nfo(v1, sidecars) == exact_nfo
    assert match_sidecar_nfo(v2, sidecars) is None

    # 同番号分片 cd1/cd2 属于专属目录，可共享 movie.nfo。
    cd1 = _entry("SSIS-001/SSIS-001-cd1.mp4")
    cd2 = _entry("SSIS-001/SSIS-001-cd2.mp4")
    assert is_dedicated_movie_directory([cd1, cd2]) is True
    dedicated = DirSidecarIndex(nfos=(generic_nfo,), is_dedicated_single_movie_dir=True)
    assert match_sidecar_nfo(cd1, dedicated) == generic_nfo
    assert match_sidecar_nfo(cd2, dedicated) == generic_nfo


def test_import_movie_from_nfo_respects_field_ownership_and_reuses_actors(
    test_db, tmp_path, monkeypatch
):
    from src.config.config import settings

    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))

    existing_actor = Actor.create(name="三上悠亞", alias_name="三上悠亚")
    lookup = ActorLookupIndex()

    nfo_bytes = render_movie_nfo(
        movie_number="SSIS-009",
        title="NFO 原始标题",
        summary="NFO 原始简介",
        maker_name="S1",
        actors=(NfoActorInput(actor_id=1, display_name="三上悠亚"),),
        tags=("单体",),
    )
    parsed = parse_movie_nfo(nfo_bytes)
    assert parsed is not None

    cover_e = _entry("SSIS-009/fanart.jpg", kind="image")
    poster_e = _entry("SSIS-009/poster.jpg", kind="image")
    sidecars = DirSidecarIndex(
        images=(cover_e, poster_e), is_dedicated_single_movie_dir=True
    )
    matched_cover, matched_poster, _ = match_sidecar_images(
        _entry("SSIS-009/SSIS-009.mp4"), sidecars
    )
    assert matched_cover == cover_e
    assert matched_poster == poster_e

    img_bytes = _jpeg_bytes()
    movie, created = import_movie_from_nfo(
        parsed=parsed,
        library_id=1,
        lock_nfo_metadata=True,
        read_bytes=lambda _e, _limit: img_bytes,
        cover_entry=matched_cover,
        poster_entry=matched_poster,
        plot_entries=(),
        actor_lookup=lookup,
    )
    assert created is True
    assert movie.title == "NFO 原始标题"
    assert movie.field_owners["title"] == NFO_FIELD_OWNER
    assert movie.cover_image_id is not None
    assert movie.thin_cover_image_id is not None
    assert Actor.select().count() == 1
    assert MovieActor.select().where(MovieActor.movie == movie, MovieActor.actor == existing_actor).exists()
    assert MovieTag.select().where(MovieTag.movie == movie).count() == 1

    # 自动宿主刷新不覆盖 host:nfo 字段。
    update_movie_host_unowned(movie.id, {"title": "在线刷新标题"})
    refreshed = Movie.get_by_id(movie.id)
    assert refreshed.title == "NFO 原始标题"

    # 人工编辑覆盖 host:nfo 并转为 host:manual。
    update_movie_host_manual([movie.id], {"title": "人工修改标题"})
    manual = Movie.get_by_id(movie.id)
    assert manual.title == "人工修改标题"
    assert manual.field_owners["title"] == MANUAL_MOVIE_FIELD_OWNER

    # 再次对已有番号调用 import_movie_from_nfo 绝不覆盖已有数据。
    movie2, created2 = import_movie_from_nfo(
        parsed=parsed,
        library_id=1,
        lock_nfo_metadata=True,
        read_bytes=lambda _e, _limit: img_bytes,
        cover_entry=None,
        poster_entry=None,
        plot_entries=(),
        actor_lookup=lookup,
    )
    assert created2 is False
    assert movie2.id == movie.id
    assert Movie.get_by_id(movie.id).title == "人工修改标题"


def test_nfo_mixed_dir_and_release_date_regression():
    mixed_entries = [
        ExternalScanEntry(
            source_ref={"rel": "SSIS-001.mp4"},
            relative_path="SSIS-001.mp4",
            name="SSIS-001.mp4",
            kind="video",
            size_bytes=1024,
            modified_at=None,
        ),
        ExternalScanEntry(
            source_ref={"rel": "random_clip.mp4"},
            relative_path="random_clip.mp4",
            name="random_clip.mp4",
            kind="video",
            size_bytes=2048,
            modified_at=None,
        ),
    ]
    assert is_dedicated_movie_directory(mixed_entries) is False

    xml = b"""<movie>
    <num>SSIS-009</num>
    <title>Date Regression</title>
    <premiered>2024-1-2 10:00</premiered>
    </movie>"""
    parsed = parse_movie_nfo(xml)
    assert parsed is not None
    assert parsed.release_date is not None
    assert (parsed.release_date.year, parsed.release_date.month, parsed.release_date.day) == (
        2024,
        1,
        2,
    )
