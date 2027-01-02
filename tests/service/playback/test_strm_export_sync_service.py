import json
import os
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

from src.common.errors import ApiError
from src.common.media_paths import (
    movie_asset_relative_dir,
    movie_subtitle_dir,
    normalize_asset_dir_name,
)
from src.common.strm_signatures import sign_strm_actor, sign_strm_media
from src.config.config import settings
from src.model import (
    Actor,
    BackgroundTaskRun,
    Image,
    Media,
    MediaLibrary,
    MediaMediaTag,
    MediaTag,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieRating,
    MovieTag,
    StrmExportSettings,
    Subtitle,
    Tag,
    VideoItem,
)
from src.service.playback import (
    strm_export_settings_service,
    strm_export_sync_service,
)
from src.service.playback.strm_export_nfo import format_nfo_title
from src.service.system.activity.task_execution import TaskRunReporter


def _setup_export_env(
    tmp_path: Path,
    monkeypatch,
    *,
    enabled: bool = True,
    base_url: str = "https://media.example.com",
    library_ids: list[int] | None = None,
    export_extrafanart: bool = False,
    nfo_naming: str = "movie_nfo",
) -> tuple[Path, Path, StrmExportSettings]:
    image_root = tmp_path / "assets"
    clip_root = tmp_path / "clips"
    export_root = tmp_path / "strm-out"
    image_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(clip_root))
    row = StrmExportSettings.create(
        id=1,
        enabled=enabled,
        export_root_path=str(export_root),
        base_url=base_url,
        library_ids=library_ids or [],
        export_extrafanart=export_extrafanart,
        nfo_naming=nfo_naming,
    )
    return export_root, image_root, row


def _write_movie_pack(image_root: Path, movie_number: str, entries: dict[str, bytes]) -> str:
    rel_dir = movie_asset_relative_dir(normalize_asset_dir_name(movie_number)).as_posix()
    pack_dir = image_root / rel_dir
    pack_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(pack_dir / "assets.zip", "w", zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return rel_dir


def test_format_nfo_title_prefixes_movie_number_without_duplication():
    assert format_nfo_title("ABC-123", "") == "ABC-123"
    assert format_nfo_title("ABC-123", "测试影片") == "ABC-123 测试影片"
    assert format_nfo_title("ABC-123", "ABC-123 测试影片") == "ABC-123 测试影片"
    assert format_nfo_title("ABC-123", "abc-123：测试影片") == "abc-123：测试影片"
    assert format_nfo_title("ABC-123", "ABC-123") == "ABC-123"
    # ABC-1234 是不同番号，不能误判为已带 ABC-123 前缀。
    assert format_nfo_title("ABC-123", "ABC-1234 另一部") == "ABC-123 ABC-1234 另一部"


def test_strm_sync_full_export_nfo_assets_zip_loose_images_and_subtitles(
    test_db, monkeypatch, tmp_path
):
    export_root, image_root, cfg = _setup_export_env(
        tmp_path, monkeypatch, export_extrafanart=True
    )
    library = MediaLibrary.create(name="本地/影库", provider_key="local", provider_config={})

    # 从 assets.zip 提供封面、薄封面与两张剧情图；演员头像用松散文件。
    rel_dir = _write_movie_pack(
        image_root,
        "ABC-123",
        {
            "cover.jpg": b"cover-bytes",
            "thin-cover.webp": b"thin-bytes",
            "plot-1.jpg": b"plot-1-bytes",
            "plot-2.png": b"plot-2-bytes",
        },
    )
    cover = Image.create(origin=f"{rel_dir}/cover.jpg")
    thin_cover = Image.create(origin=f"{rel_dir}/thin-cover.webp")
    plot1 = Image.create(origin=f"{rel_dir}/plot-1.jpg")
    plot2 = Image.create(origin=f"{rel_dir}/plot-2.png")
    missing_plot = Image.create(origin=f"{rel_dir}/plot-missing.jpg")

    (image_root / "actors").mkdir(parents=True, exist_ok=True)
    (image_root / "actors/a1.jpg").write_bytes(b"actor-1-bytes")
    actor_img = Image.create(origin="actors/a1.jpg")

    canonical_actor = Actor.create(
        name="Original Name",
        display_name_override="Preferred Name",
        profile_image=actor_img,
    )
    tombstone_actor = Actor.create(name="Old Alias", merged_into=canonical_actor)
    plain_actor = Actor.create(name="No Avatar Actor")

    movie = Movie.create(
        movie_number="ABC-123",
        title="测试标题",
        summary="剧情简介内容",
        release_date=datetime(2025, 8, 15, 0, 0, 0),
        duration_minutes=125,
        maker_name="S1",
        director_name="某导演",
        series_name="经典系列",
        cover_image=cover,
        thin_cover_image=thin_cover,
    )
    MoviePlotImage.create(movie=movie, image=plot1)
    MoviePlotImage.create(movie=movie, image=plot2)
    MoviePlotImage.create(movie=movie, image=missing_plot)
    # 墓碑演员和规范演员都关联到影片：NFO 应去重只写一次规范演员并保留关联顺序。
    MovieActor.create(movie=movie, actor=tombstone_actor)
    MovieActor.create(movie=movie, actor=canonical_actor)
    MovieActor.create(movie=movie, actor=plain_actor)
    MovieTag.create(movie=movie, tag=Tag.create(name="剧情"))
    MovieTag.create(movie=movie, tag=Tag.create(name="单体作品"))
    MovieRating.create(movie=movie, values={"1": 4.5}, total_score=4.5)

    media = Media.create(
        movie=movie,
        library=library,
        file_name="ABC-123.mkv",
        resolution="1920x1080",
        duration_seconds=7500,
        video_info={
            "container": {"format_name": "matroska", "duration_seconds": 7500},
            "video": {"codec_name": "h264", "width": 1920, "height": 1080},
            "audio": {"codec_name": "aac", "channels": 2},
        },
    )
    MediaMediaTag.create(media=media, tag=MediaTag.create(name="中文字幕"))

    # 有效双字幕 + 越界无效字幕（应被跳过）
    sub_dir = movie_subtitle_dir("ABC-123")
    sub_dir.mkdir(parents=True, exist_ok=True)
    sub1 = sub_dir / "ABC-123-1.srt"
    sub2 = sub_dir / "ABC-123-2.ass"
    sub1.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
    sub2.write_text("[Script Info]\nTitle: test\n", encoding="utf-8")
    Subtitle.create(movie=movie, file_path=str(sub1))
    Subtitle.create(movie=movie, file_path=str(sub2))
    Subtitle.create(movie=movie, file_path=str(tmp_path / "outside.srt"))

    # 非 JAV VideoItem、失效媒体、黑名单影片、无媒体影片均不导出。
    Media.create(video_item=VideoItem.create(title="Plain"), library=library, file_name="v.mp4")
    blacklisted = Movie.create(movie_number="BLK-001", title="Black", is_blacklisted=True)
    Media.create(movie=blacklisted, library=library, file_name="BLK-001.mp4")
    Movie.create(movie_number="EMPTY-001", title="No Media")
    invalid_only = Movie.create(movie_number="INV-001", title="Invalid Only")
    Media.create(movie=invalid_only, library=library, file_name="INV-001.mp4", valid=False)

    task_run = BackgroundTaskRun.create(
        task_key="strm_export_sync",
        task_name="STRM 导出同步",
        trigger_type="manual",
        state="running",
    )
    reporter = TaskRunReporter(task_run_id=task_run.id)

    stats = strm_export_sync_service.run(reporter=reporter)
    assert stats == {
        "total": 1,
        "created": 1,
        "updated": 0,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
    }
    assert BackgroundTaskRun.get_by_id(task_run.id).progress_current == 1
    assert BackgroundTaskRun.get_by_id(task_run.id).progress_total == 1

    movie_dir = export_root / "本地_影库" / "ABC-123"
    assert movie_dir.is_dir()

    # .strm：纯 UTF-8 无 BOM、单行无尾换行
    strm_bytes = (movie_dir / "ABC-123.strm").read_bytes()
    assert not strm_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\n" not in strm_bytes and b"\r" not in strm_bytes
    expected_url = (
        f"https://media.example.com/strm/media/{media.id}/"
        f"{sign_strm_media(cfg.signing_secret, media.id)}/ABC-123.mkv"
    )
    assert strm_bytes.decode("utf-8") == expected_url

    # movie.nfo 校验
    nfo_bytes = (movie_dir / "movie.nfo").read_bytes()
    assert not nfo_bytes.startswith(b"\xef\xbb\xbf")
    assert nfo_bytes.startswith(b'<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n')
    root = ET.fromstring(nfo_bytes.decode("utf-8"))
    assert root.tag == "movie"
    assert root.findtext("title") == "ABC-123 测试标题"
    assert root.findtext("originaltitle") == "测试标题"
    assert root.findtext("sorttitle") == "ABC-123"
    assert root.findtext("num") == "ABC-123"
    assert root.findtext("id") == "ABC-123"
    uniqueid = root.find("uniqueid")
    assert uniqueid is not None and uniqueid.text == "ABC-123"
    assert uniqueid.attrib == {"type": "jav", "default": "true"}
    assert root.findtext("plot") == "剧情简介内容"
    assert root.findtext("outline") == "剧情简介内容"
    assert root.findtext("premiered") == "2025-08-15"
    assert root.findtext("releasedate") == "2025-08-15"
    assert root.findtext("year") == "2025"
    assert root.findtext("runtime") == "125"
    assert root.findtext("studio") == "S1"
    assert root.findtext("maker") == "S1"
    assert root.findtext("director") == "某导演"
    assert root.findtext("set/name") == "经典系列"
    assert root.findtext("userrating") == "4.5"
    assert [el.text for el in root.findall("genre")] == ["剧情", "单体作品"]
    assert [el.text for el in root.findall("tag")] == ["中文字幕", "剧情", "单体作品"]

    actors = root.findall("actor")
    assert len(actors) == 2
    assert actors[0].findtext("name") == "Preferred Name"
    assert actors[0].findtext("type") == "Actor"
    assert actors[0].findtext("thumb") == (
        f"https://media.example.com/strm/actors/{canonical_actor.id}/"
        f"{sign_strm_actor(cfg.signing_secret, canonical_actor.id)}/avatar.jpg"
    )
    assert actors[1].findtext("name") == "No Avatar Actor"
    assert actors[1].find("thumb") is None

    assert root.findtext("fileinfo/streamdetails/video/codec") == "h264"
    assert root.findtext("fileinfo/streamdetails/video/width") == "1920"
    assert root.findtext("fileinfo/streamdetails/video/height") == "1080"
    assert root.findtext("fileinfo/streamdetails/video/durationinseconds") == "7500"
    assert root.findtext("fileinfo/streamdetails/audio/codec") == "aac"
    assert root.findtext("fileinfo/streamdetails/audio/channels") == "2"

    # 图片与 extrafanart 导出（缺失的 plot-missing.jpg 被安全跳过）
    assert (movie_dir / "poster.webp").read_bytes() == b"thin-bytes"
    assert (movie_dir / "fanart.jpg").read_bytes() == b"cover-bytes"
    assert (movie_dir / "thumb.jpg").read_bytes() == b"cover-bytes"
    assert (movie_dir / "extrafanart" / "fanart1.jpg").read_bytes() == b"plot-1-bytes"
    assert (movie_dir / "extrafanart" / "fanart2.png").read_bytes() == b"plot-2-bytes"
    assert not (movie_dir / "extrafanart" / "fanart3.jpg").exists()

    # 多字幕命名与同盘硬链验证
    exported_sub1 = movie_dir / "ABC-123.1.srt"
    exported_sub2 = movie_dir / "ABC-123.2.ass"
    assert exported_sub1.read_text(encoding="utf-8") == sub1.read_text(encoding="utf-8")
    assert exported_sub2.read_text(encoding="utf-8") == sub2.read_text(encoding="utf-8")
    assert os.path.samefile(sub1, exported_sub1)


def test_strm_sync_multipart_multiversion_and_collision_disambiguation(
    test_db, monkeypatch, tmp_path
):
    export_root, _image_root, _cfg = _setup_export_env(tmp_path, monkeypatch)

    # 清洗后同名库碰撞 -> 全部追加 _{library.id}
    lib1 = MediaLibrary.create(name="我的/库", provider_key="local", provider_config={})
    lib2 = MediaLibrary.create(name="我的:库", provider_key="local", provider_config={})

    # 分段影片（CD1 / CD2）
    multipart_movie = Movie.create(movie_number="PART-001", title="PART-001 完整标题")
    Media.create(movie=multipart_movie, library=lib1, file_name="PART-001-CD2.mp4", duration_seconds=3600)
    Media.create(movie=multipart_movie, library=lib1, file_name="PART-001-cd1.mp4", duration_seconds=3600)

    # 多版本影片（含分辨率+标签、相同标签碰撞消歧、无分辨率无标签回退 media-{id}）
    mv_movie = Movie.create(movie_number="VER-001", title="多版本影片", duration_minutes=0)
    m_4k = Media.create(
        movie=mv_movie, library=lib1, file_name="ver_a.mp4", resolution="3840x2160", duration_seconds=50
    )
    m_1080_a = Media.create(
        movie=mv_movie, library=lib1, file_name="ver_b.mkv", resolution="1920x1080"
    )
    m_1080_b = Media.create(
        movie=mv_movie, library=lib1, file_name="ver_c.mkv", resolution="1920x1080"
    )
    m_plain = Media.create(movie=mv_movie, library=lib1, file_name="ver_d.unknownext")
    tag_sub = MediaTag.create(name="中文字幕")
    tag_unc = MediaTag.create(name="无码")
    MediaMediaTag.create(media=m_4k, tag=tag_sub)
    MediaMediaTag.create(media=m_4k, tag=tag_unc)

    # 单字幕挂到多版本每个 .strm 上
    sub_dir = movie_subtitle_dir("VER-001")
    sub_dir.mkdir(parents=True, exist_ok=True)
    single_sub = sub_dir / "VER-001-1.srt"
    single_sub.write_text("sub", encoding="utf-8")
    Subtitle.create(movie=mv_movie, file_path=str(single_sub))

    # 同库不同影片清洗后大小写撞名 -> 全部追加 _{movie.id}
    dup_a = Movie.create(movie_number="DUP-001", title="Upper")
    dup_b = Movie.create(movie_number="dup-001", title="Lower")
    Media.create(movie=dup_a, library=lib2, file_name="dup-a.mp4")
    Media.create(movie=dup_b, library=lib2, file_name="dup-b.mp4")

    stats = strm_export_sync_service.run()
    assert stats["total"] == 4
    assert stats["created"] == 4

    lib1_dir = export_root / f"我的_库_{lib1.id}"
    lib2_dir = export_root / f"我的_库_{lib2.id}"
    assert lib1_dir.is_dir() and lib2_dir.is_dir()

    # 分段命名
    part_dir = lib1_dir / "PART-001"
    assert sorted(p.name for p in part_dir.glob("*.strm")) == [
        "PART-001-cd1.strm",
        "PART-001-cd2.strm",
    ]
    part_nfo = ET.fromstring((part_dir / "movie.nfo").read_text(encoding="utf-8"))
    # 标题已含番号，不重复拼接；runtime 回退自 duration_seconds // 60 = 60
    assert part_nfo.findtext("title") == "PART-001 完整标题"
    assert part_nfo.findtext("runtime") == "60"

    # 多版本命名与未知扩展名回退 .mp4
    mv_dir = lib1_dir / "VER-001"
    expected_mv_strms = sorted(
        [
            "VER-001 - 4K 中文字幕 无码.strm",
            f"VER-001 - 1080p #{m_1080_a.id}.strm",
            f"VER-001 - 1080p #{m_1080_b.id}.strm",
            f"VER-001 - media-{m_plain.id}.strm",
        ]
    )
    assert sorted(p.name for p in mv_dir.glob("*.strm")) == expected_mv_strms
    assert (mv_dir / f"VER-001 - media-{m_plain.id}.strm").read_text(encoding="utf-8").endswith(
        "/VER-001.mp4"
    )
    # 单字幕同步到每个 .strm 的同主名 .srt
    assert sorted(p.name for p in mv_dir.glob("*.srt")) == [
        name.replace(".strm", ".srt") for name in expected_mv_strms
    ]
    # duration_seconds=50 时 runtime 兜底 max(1, 50 // 60) = 1
    mv_nfo = ET.fromstring((mv_dir / "movie.nfo").read_text(encoding="utf-8"))
    assert mv_nfo.findtext("runtime") == "1"

    # 影片目录大小写撞名消歧
    assert (lib2_dir / f"DUP-001_{dup_a.id}" / f"DUP-001_{dup_a.id}.strm").is_file()
    assert (lib2_dir / f"dup-001_{dup_b.id}" / f"dup-001_{dup_b.id}.strm").is_file()


def test_strm_sync_incremental_diffing_cleanup_safety_and_failure_isolation(
    test_db, monkeypatch, tmp_path
):
    export_root, image_root, cfg = _setup_export_env(
        tmp_path, monkeypatch, export_extrafanart=True
    )
    lib_a = MediaLibrary.create(name="LibA", provider_key="local", provider_config={})
    lib_b = MediaLibrary.create(name="LibB", provider_key="local", provider_config={})

    # 松散图片用于测试
    rel_a = movie_asset_relative_dir("INC-001").as_posix()
    (image_root / rel_a).mkdir(parents=True, exist_ok=True)
    (image_root / rel_a / "cover.jpg").write_bytes(b"cover-a")
    (image_root / rel_a / "plot1.jpg").write_bytes(b"plot-a")
    cover_a = Image.create(origin=f"{rel_a}/cover.jpg")
    plot_a = Image.create(origin=f"{rel_a}/plot1.jpg")

    movie_a = Movie.create(movie_number="INC-001", title="Movie A", cover_image=cover_a)
    MoviePlotImage.create(movie=movie_a, image=plot_a)
    media_a = Media.create(movie=movie_a, library=lib_a, file_name="INC-001.mp4")

    movie_b = Movie.create(movie_number="INC-002", title="Movie B")
    Media.create(movie=movie_b, library=lib_b, file_name="INC-002.mp4")

    # 1) 首次全量导出
    first = strm_export_sync_service.run()
    assert first == {
        "total": 2,
        "created": 2,
        "updated": 0,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
    }
    dir_a = export_root / "LibA" / "INC-001"
    dir_b = export_root / "LibB" / "INC-002"
    assert (dir_a / "extrafanart" / "fanart1.jpg").is_file()

    # 在两个目录放外部无关文件，用于验证清理安全边界
    keep_in_b = dir_b / "external-keep.txt"
    keep_in_b.write_text("do not delete", encoding="utf-8")

    # 2) 无变更重跑：零重写，完全不触发 read_image_bytes
    image_reads: list[str] = []
    real_read_image_bytes = strm_export_sync_service.read_image_bytes

    def spy_read_image_bytes(origin: str) -> bytes:
        image_reads.append(origin)
        return real_read_image_bytes(origin)

    monkeypatch.setattr(strm_export_sync_service, "read_image_bytes", spy_read_image_bytes)

    second = strm_export_sync_service.run()
    assert second == {
        "total": 2,
        "created": 0,
        "updated": 0,
        "unchanged": 2,
        "removed": 0,
        "failed": 0,
    }
    assert image_reads == []

    # 3) 仅轮换密钥并修改 base_url：只重写 .strm / movie.nfo，不重读/重写图片！
    strm_export_settings_service.reset_secret()
    cfg = StrmExportSettings.get_by_id(1)
    cfg.base_url = "https://cdn.example.com"
    cfg.save(only=[StrmExportSettings.base_url])

    third = strm_export_sync_service.run()
    assert third == {
        "total": 2,
        "created": 0,
        "updated": 2,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
    }
    assert image_reads == []
    assert (dir_a / "INC-001.strm").read_text(encoding="utf-8").startswith(
        "https://cdn.example.com/strm/media/"
    )

    # 4) 关闭 export_extrafanart：自动清理 extrafanart/* 及空目录 extrafanart/
    cfg.export_extrafanart = False
    cfg.save(only=[StrmExportSettings.export_extrafanart])
    fourth = strm_export_sync_service.run()
    assert fourth["updated"] == 1
    assert fourth["unchanged"] == 1
    assert not (dir_a / "extrafanart").exists()
    assert (dir_a / "poster.jpg").is_file()

    # 5) 改名媒体库 + 从范围中剔除 lib_b：
    #    - LibA -> LibA_Renamed 新目录写出、旧空目录回收；
    #    - LibB/INC-002 只删除清单登记文件，外部文件 external-keep.txt 必须保留！
    lib_a.name = "LibA_Renamed"
    lib_a.save(only=[MediaLibrary.name])
    cfg.library_ids = [lib_a.id]
    cfg.save(only=[StrmExportSettings.library_ids])

    fifth = strm_export_sync_service.run()
    assert fifth == {
        "total": 1,
        "created": 0,
        "updated": 1,
        "unchanged": 0,
        "removed": 1,
        "failed": 0,
    }
    assert (export_root / "LibA_Renamed" / "INC-001" / "INC-001.strm").is_file()
    assert not (export_root / "LibA").exists()
    assert not (dir_b / "INC-002.strm").exists()
    assert not (dir_b / "movie.nfo").exists()
    assert keep_in_b.read_text(encoding="utf-8") == "do not delete"
    assert export_root.is_dir()

    # 6) 单影片同步发生 IO 异常：不阻断、failed += 1、且保留旧清单项不丢失
    movie_c = Movie.create(movie_number="INC-003", title="Movie C")
    Media.create(movie=movie_c, library=lib_a, file_name="INC-003.mp4")
    # 触发 INC-001 重新写入（改 base_url）并在写入 INC-001 时注入 IOError
    cfg.base_url = "https://broken-once.example.com"
    cfg.save(only=[StrmExportSettings.base_url])
    real_write = strm_export_sync_service.atomic_write_bytes

    def failing_write(target_path: Path, data: bytes, *, sync: bool = False):
        if target_path.name == "INC-001.strm":
            raise OSError("simulated disk error")
        return real_write(target_path, data, sync=sync)

    monkeypatch.setattr(strm_export_sync_service, "atomic_write_bytes", failing_write)
    sixth = strm_export_sync_service.run()
    assert sixth == {
        "total": 2,
        "created": 1,
        "updated": 0,
        "unchanged": 0,
        "removed": 0,
        "failed": 1,
    }
    assert (export_root / "LibA_Renamed" / "INC-003" / "INC-003.strm").is_file()
    manifest = json.loads(
        (export_root / strm_export_sync_service.STATE_MANIFEST_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert f"{lib_a.id}:{movie_a.id}" in manifest["entries"]
    assert f"{lib_a.id}:{movie_c.id}" in manifest["entries"]

    # 7) 媒体失效后，关联已登记文件被清理且空目录回收
    monkeypatch.setattr(strm_export_sync_service, "atomic_write_bytes", real_write)
    media_a.valid = False
    media_a.save(only=[Media.valid])
    seventh = strm_export_sync_service.run()
    assert seventh["removed"] == 1
    assert not (export_root / "LibA_Renamed" / "INC-001").exists()


def test_strm_sync_disabled_behavior_differs_between_scheduled_and_manual(
    test_db, monkeypatch, tmp_path
):
    _setup_export_env(tmp_path, monkeypatch, enabled=False)

    scheduled_run = BackgroundTaskRun.create(
        task_key="strm_export_sync",
        task_name="STRM 导出同步",
        trigger_type="scheduled",
        state="running",
    )
    assert strm_export_sync_service.run(
        reporter=TaskRunReporter(task_run_id=scheduled_run.id)
    ) == {"skipped": True, "reason": "disabled"}

    manual_run = BackgroundTaskRun.create(
        task_key="strm_export_sync",
        task_name="STRM 导出同步",
        trigger_type="manual",
        state="running",
    )
    with pytest.raises(ApiError) as exc_info:
        strm_export_sync_service.run(
            reporter=TaskRunReporter(task_run_id=manual_run.id)
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "strm_export_disabled"


def test_strm_sync_revalidates_managed_path_overlap_before_writing(
    test_db, monkeypatch, tmp_path
):
    export_root, _image_root, _cfg = _setup_export_env(tmp_path, monkeypatch, enabled=True)
    # 模拟后续新增的媒体库与 export_root 重叠
    MediaLibrary.create(
        name="Conflicting Library",
        provider_key="local",
        provider_config={"media_root_path": str(export_root)},
    )

    with pytest.raises(ApiError) as exc_info:
        strm_export_sync_service.run()
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "strm_export_root_overlaps_managed_path"


def test_strm_sync_nfo_extracts_guangyapan_flat_and_115_video_only_streamdetails(
    test_db, monkeypatch, tmp_path
):
    export_root, _image_root, _cfg = _setup_export_env(tmp_path, monkeypatch, enabled=True)
    gy_lib = MediaLibrary.create(
        name="GuangyapanLib",
        provider_key="guangyapan",
        provider_config={"media_root_path": "/"},
    )
    c115_lib = MediaLibrary.create(
        name="Cloud115Lib",
        provider_key="115",
        provider_config={"media_root_path": "/"},
    )
    m_gy = Movie.create(movie_number="GY-001", title="Guangyapan Movie")
    Media.create(
        movie=m_gy,
        library=gy_lib,
        file_name="GY-001.mp4",
        duration_seconds=3600,
        video_info={
            "resolution": {"width": 1920, "height": 1080},
            "duration": 3600,
            "videoCodec": "h264",
            "bitRate": 4500000,
        },
    )
    m_115 = Movie.create(movie_number="C115-001", title="Cloud 115 Movie")
    Media.create(
        movie=m_115,
        library=c115_lib,
        file_name="C115-001.mkv",
        duration_seconds=5400,
        video_info={
            "container": {"duration_seconds": 5400},
            "video": {"codec_name": "hevc", "width": 3840, "height": 2160},
            "audio": None,
        },
    )

    stats = strm_export_sync_service.run()
    assert stats["created"] == 2
    assert stats["failed"] == 0

    gy_nfo = ET.fromstring(
        (export_root / "GuangyapanLib" / "GY-001" / "movie.nfo").read_text(encoding="utf-8")
    )
    assert gy_nfo.findtext("./fileinfo/streamdetails/video/codec") == "h264"
    assert gy_nfo.findtext("./fileinfo/streamdetails/video/width") == "1920"
    assert gy_nfo.findtext("./fileinfo/streamdetails/video/height") == "1080"
    assert gy_nfo.findtext("./fileinfo/streamdetails/video/durationinseconds") == "3600"
    assert gy_nfo.find("./fileinfo/streamdetails/audio") is None

    c115_nfo = ET.fromstring(
        (export_root / "Cloud115Lib" / "C115-001" / "movie.nfo").read_text(encoding="utf-8")
    )
    assert c115_nfo.findtext("./fileinfo/streamdetails/video/codec") == "hevc"
    assert c115_nfo.findtext("./fileinfo/streamdetails/video/width") == "3840"
    assert c115_nfo.findtext("./fileinfo/streamdetails/video/height") == "2160"
    assert c115_nfo.findtext("./fileinfo/streamdetails/video/durationinseconds") == "5400"


def test_strm_sync_heals_restored_artwork_and_protects_swapped_directories(
    test_db, monkeypatch, tmp_path
):
    export_root, image_root, _cfg = _setup_export_env(tmp_path, monkeypatch, enabled=True)
    lib_a = MediaLibrary.create(name="SwapA", provider_key="local")
    lib_b = MediaLibrary.create(name="SwapB", provider_key="local")

    rel_cover = f"{movie_asset_relative_dir(normalize_asset_dir_name('HEAL-001'))}/cover.jpg"
    cover_img = Image.create(origin=rel_cover)
    movie_a = Movie.create(movie_number="HEAL-001", title="Missing Cover Initially", cover_image=cover_img)
    Media.create(movie=movie_a, library=lib_a, file_name="HEAL-001.mp4")

    movie_b = Movie.create(movie_number="HEAL-001-B", title="Swap Partner")
    Media.create(movie=movie_b, library=lib_b, file_name="HEAL-001-B.mp4")

    # 1) 首次同步：cover.jpg 物理文件缺失，不报错、仅跳过图片
    first = strm_export_sync_service.run()
    assert first["created"] == 2
    assert first["failed"] == 0
    movie_a_dir = export_root / "SwapA" / "HEAL-001"
    assert not (movie_a_dir / "poster.jpg").exists()

    # 2) 图片仍缺失时二次同步：不反复重写（unchanged）
    second = strm_export_sync_service.run()
    assert second["unchanged"] == 2
    assert second["updated"] == 0

    # 3) 补回封面文件后：artwork_hash 感知 stat 变化并自动补写 poster/fanart/thumb
    cover_disk = image_root / rel_cover
    cover_disk.parent.mkdir(parents=True, exist_ok=True)
    cover_disk.write_bytes(b"restored-cover-jpeg")
    third = strm_export_sync_service.run()
    assert third["updated"] == 1
    assert third["unchanged"] == 1
    assert (movie_a_dir / "poster.jpg").read_bytes() == b"restored-cover-jpeg"
    assert (movie_a_dir / "fanart.jpg").read_bytes() == b"restored-cover-jpeg"
    assert (movie_a_dir / "thumb.jpg").read_bytes() == b"restored-cover-jpeg"

    # 4) 互换两个媒体库名称（含同一路径 SwapA/HEAL-001 <-> SwapB/HEAL-001）：
    #    protected_paths 必须保护新写入的文件不被延迟清理误删
    lib_a.name = "SwapTmp"
    lib_a.save(only=[MediaLibrary.name])
    lib_b.name = "SwapA"
    lib_b.save(only=[MediaLibrary.name])
    lib_a.name = "SwapB"
    lib_a.save(only=[MediaLibrary.name])
    fourth = strm_export_sync_service.run()
    assert fourth["updated"] == 2
    assert (export_root / "SwapB" / "HEAL-001" / "HEAL-001.strm").is_file()
    assert (export_root / "SwapA" / "HEAL-001-B" / "HEAL-001-B.strm").is_file()
    assert not (export_root / "SwapA" / "HEAL-001").exists()

    # 5) 恶意/损坏的清单（含 .. 越界路径）：清理阶段不得删除 export_root 外的文件
    outside_file = tmp_path / "outside-secret.txt"
    outside_file.write_text("must survive", encoding="utf-8")
    manifest_path = export_root / strm_export_sync_service.STATE_MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entries"]["999:999"] = {
        "relative_dir": "..",
        "strm_hash": "x",
        "nfo_hash": "x",
        "artwork_hash": "x",
        "subtitle_hash": "x",
        "files": {"strm": ["outside-secret.txt"], "nfo": [], "artwork": [], "subtitle": []},
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    fifth = strm_export_sync_service.run()
    assert fifth["removed"] == 1
    assert outside_file.read_text(encoding="utf-8") == "must survive"


def test_strm_sync_scheduled_skips_target_existence_and_unchanged_manifest_rewrite(
    test_db, monkeypatch, tmp_path
):
    from src.config.config import Scheduler

    assert Scheduler().strm_export_sync_cron == "0 6 * * *"

    export_root, image_root, _cfg = _setup_export_env(
        tmp_path, monkeypatch, export_extrafanart=True
    )
    library = MediaLibrary.create(name="SchedLib", provider_key="local", provider_config={})
    rel_dir = _write_movie_pack(
        image_root,
        "SCH-001",
        {
            "cover.jpg": b"cover-bytes",
            "plot-1.jpg": b"plot-1-bytes",
        },
    )
    cover = Image.create(origin=f"{rel_dir}/cover.jpg")
    plot1 = Image.create(origin=f"{rel_dir}/plot-1.jpg")
    movie = Movie.create(
        movie_number="SCH-001",
        title="Scheduled Movie",
        duration_minutes=100,
        cover_image=cover,
    )
    MoviePlotImage.create(movie=movie, image=plot1)
    Media.create(movie=movie, library=library, file_name="SCH-001.mp4")

    first = strm_export_sync_service.run()
    assert first["created"] == 1

    movie_dir = export_root / "SchedLib" / "SCH-001"
    assert (movie_dir / "poster.jpg").is_file()
    assert (movie_dir / "extrafanart" / "fanart1.jpg").is_file()

    # 无变更二次同步：不重写 state manifest，也不构建 protected_paths。
    manifest_writes = 0
    protected_collects = 0
    real_save_manifest = strm_export_sync_service._save_state_manifest
    real_collect_protected = strm_export_sync_service._collect_protected_paths

    def spy_save_manifest(root: Path, entries: dict):
        nonlocal manifest_writes
        manifest_writes += 1
        return real_save_manifest(root, entries)

    def spy_collect_protected(root_resolved: Path, entries: dict):
        nonlocal protected_collects
        protected_collects += 1
        return real_collect_protected(root_resolved, entries)

    monkeypatch.setattr(strm_export_sync_service, "_save_state_manifest", spy_save_manifest)
    monkeypatch.setattr(
        strm_export_sync_service, "_collect_protected_paths", spy_collect_protected
    )

    scheduled_run = BackgroundTaskRun.create(
        task_key="strm_export_sync",
        task_name="STRM 导出同步",
        trigger_type="scheduled",
        state="running",
    )
    second = strm_export_sync_service.run(
        reporter=TaskRunReporter(task_run_id=scheduled_run.id)
    )
    assert second == {
        "total": 1,
        "created": 0,
        "updated": 0,
        "unchanged": 1,
        "removed": 0,
        "failed": 0,
    }
    assert manifest_writes == 0
    assert protected_collects == 0

    # 手工删除导出目录图片后，scheduled 信任清单跳过逐文件检查；DB 变更仍正常更新 NFO。
    (movie_dir / "poster.jpg").unlink()
    (movie_dir / "extrafanart" / "fanart1.jpg").unlink()
    third = strm_export_sync_service.run(trigger_type="scheduled")
    assert third["unchanged"] == 1
    assert not (movie_dir / "poster.jpg").exists()
    assert not (movie_dir / "extrafanart" / "fanart1.jpg").exists()
    assert manifest_writes == 0

    movie.duration_minutes = 120
    movie.save(only=[Movie.duration_minutes])
    fourth = strm_export_sync_service.run(trigger_type="scheduled")
    assert fourth["updated"] == 1
    assert "<runtime>120</runtime>" in (movie_dir / "movie.nfo").read_text(encoding="utf-8")
    assert not (movie_dir / "poster.jpg").exists()
    assert manifest_writes == 1

    # 手动触发同步：检查目标盘存在性并自动自愈补写删失图片。
    fifth = strm_export_sync_service.run(trigger_type="manual")
    assert fifth["updated"] == 1
    assert (movie_dir / "poster.jpg").read_bytes() == b"cover-bytes"
    assert (movie_dir / "extrafanart" / "fanart1.jpg").read_bytes() == b"plot-1-bytes"
    assert manifest_writes == 2


def test_strm_sync_packed_assets_and_symlink_escape_safety(
    test_db, monkeypatch, tmp_path
):
    export_root, image_root, _cfg = _setup_export_env(
        tmp_path, monkeypatch, export_extrafanart=True
    )
    library = MediaLibrary.create(name="PackLib", provider_key="local", provider_config={})

    rel_dir = _write_movie_pack(
        image_root,
        "PACK-001",
        {
            "cover.jpg": b"cover-v1",
            "plot-1.jpg": b"plot-v1",
        },
    )
    cover = Image.create(origin=f"{rel_dir}/cover.jpg")
    plot1 = Image.create(origin=f"{rel_dir}/plot-1.jpg")
    movie = Movie.create(movie_number="PACK-001", title="Packed Movie", cover_image=cover)
    MoviePlotImage.create(movie=movie, image=plot1)
    Media.create(movie=movie, library=library, file_name="PACK-001.mp4")

    # 另一部影片含指向 image_root 外的软链：只能触发单部隔离失败，不得读出外部字节也不得阻断 PACK-001。
    outside_secret = tmp_path / "secret.jpg"
    outside_secret.write_bytes(b"outside-bytes")
    esc_rel_dir = "movies/00/ESC-001"
    (image_root / esc_rel_dir).mkdir(parents=True, exist_ok=True)
    symlink_origin = f"{esc_rel_dir}/cover.jpg"
    (image_root / symlink_origin).symlink_to(outside_secret)
    escaped_cover = Image.create(origin=symlink_origin)
    escaped_movie = Movie.create(
        movie_number="ESC-001", title="Escaped Movie", cover_image=escaped_cover
    )
    escaped_media = Media.create(
        movie=escaped_movie, library=library, file_name="ESC-001.mp4"
    )

    first = strm_export_sync_service.run()
    assert first["created"] == 1
    assert first["failed"] == 1
    movie_dir = export_root / "PackLib" / "PACK-001"
    assert (movie_dir / "poster.jpg").read_bytes() == b"cover-v1"
    assert (movie_dir / "extrafanart" / "fanart1.jpg").read_bytes() == b"plot-v1"
    assert not (export_root / "PackLib" / "ESC-001" / "poster.jpg").exists()

    # 使越界影片媒体失效后，重新打包 assets.zip（大小/mtime 变化）无需存在松散图也能触发更新。
    escaped_media.valid = False
    escaped_media.save(only=[Media.valid])

    _write_movie_pack(
        image_root,
        "PACK-001",
        {
            "cover.jpg": b"cover-v2-longer",
            "plot-1.jpg": b"plot-v2-longer",
        },
    )
    second = strm_export_sync_service.run(trigger_type="scheduled")
    assert second["updated"] == 1
    assert second["failed"] == 0
    assert (movie_dir / "poster.jpg").read_bytes() == b"cover-v2-longer"
    assert (movie_dir / "extrafanart" / "fanart1.jpg").read_bytes() == b"plot-v2-longer"


def test_strm_sync_nfo_naming_modes_and_incremental_transitions(
    test_db, monkeypatch, tmp_path
):
    export_root, image_root, cfg = _setup_export_env(
        tmp_path, monkeypatch, nfo_naming="movie_nfo"
    )
    library = MediaLibrary.create(name="ZSpaceLib", provider_key="local", provider_config={})

    rel_single = movie_asset_relative_dir("SINGLE-001").as_posix()
    (image_root / rel_single).mkdir(parents=True, exist_ok=True)
    (image_root / rel_single / "cover.jpg").write_bytes(b"single-cover")
    single_cover = Image.create(origin=f"{rel_single}/cover.jpg")

    # 1) 单文件影片
    single_movie = Movie.create(
        movie_number="SINGLE-001", title="单文件影片", cover_image=single_cover
    )
    Media.create(movie=single_movie, library=library, file_name="SINGLE-001.mp4")

    # 2) 多盘分段影片（CD1/CD2）
    part_movie = Movie.create(movie_number="CD-001", title="分段影片")
    Media.create(movie=part_movie, library=library, file_name="CD-001-cd1.mp4")
    Media.create(movie=part_movie, library=library, file_name="CD-001-cd2.mp4")

    # 3) 多版本影片
    mv_movie = Movie.create(movie_number="MV-001", title="多版本影片")
    Media.create(movie=mv_movie, library=library, file_name="mv-4k.mp4", resolution="3840x2160")
    mv_1080 = Media.create(
        movie=mv_movie, library=library, file_name="mv-1080.mp4", resolution="1920x1080"
    )

    # 4) 番号与 movie.nfo 大小写撞名的边界影片
    colliding_movie = Movie.create(movie_number="MOVIE", title="撞名边界")
    Media.create(movie=colliding_movie, library=library, file_name="MOVIE.mp4")

    # 初始默认 movie_nfo 模式：每个目录只有 movie.nfo
    first = strm_export_sync_service.run()
    assert first == {
        "total": 4,
        "created": 4,
        "updated": 0,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
    }
    single_dir = export_root / "ZSpaceLib" / "SINGLE-001"
    part_dir = export_root / "ZSpaceLib" / "CD-001"
    mv_dir = export_root / "ZSpaceLib" / "MV-001"
    colliding_dir = export_root / "ZSpaceLib" / "MOVIE"
    for directory in (single_dir, part_dir, mv_dir, colliding_dir):
        assert sorted(p.name for p in directory.glob("*.nfo")) == ["movie.nfo"]
    original_nfo_bytes = (single_dir / "movie.nfo").read_bytes()

    # 监控图片读取：切换 NFO 命名模式不得重新读取图片
    image_reads: list[str] = []
    real_read_image_bytes = strm_export_sync_service.read_image_bytes

    def spy_read_image_bytes(origin: str) -> bytes:
        image_reads.append(origin)
        return real_read_image_bytes(origin)

    monkeypatch.setattr(strm_export_sync_service, "read_image_bytes", spy_read_image_bytes)

    # 切换到 same_as_strm：只更新 NFO 分类，按每条 .strm stem 写出并清理旧 movie.nfo
    cfg.nfo_naming = "same_as_strm"
    cfg.save(only=[StrmExportSettings.nfo_naming])
    second = strm_export_sync_service.run()
    assert second == {
        "total": 4,
        "created": 0,
        "updated": 4,
        "unchanged": 0,
        "removed": 0,
        "failed": 0,
    }
    assert image_reads == []
    assert sorted(p.name for p in single_dir.glob("*.nfo")) == ["SINGLE-001.nfo"]
    assert (single_dir / "SINGLE-001.nfo").read_bytes() == original_nfo_bytes
    assert sorted(p.name for p in part_dir.glob("*.nfo")) == [
        "CD-001-cd1.nfo",
        "CD-001-cd2.nfo",
    ]
    assert sorted(p.name for p in mv_dir.glob("*.nfo")) == [
        "MV-001 - 1080p.nfo",
        "MV-001 - 4K.nfo",
    ]
    assert (colliding_dir / "MOVIE.nfo").is_file()
    assert (colliding_dir / "MOVIE.nfo").read_text(encoding="utf-8").startswith("<?xml")

    # 多版本媒体删掉一条（退化为单文件）：同名 NFO 联动收敛为 MV-001.nfo，旧版本 NFO 被清理
    mv_1080.valid = False
    mv_1080.save(only=[Media.valid])
    third = strm_export_sync_service.run()
    assert third["updated"] == 1
    assert third["unchanged"] == 3
    assert sorted(p.name for p in mv_dir.glob("*.strm")) == ["MV-001.strm"]
    assert sorted(p.name for p in mv_dir.glob("*.nfo")) == ["MV-001.nfo"]

    # 切换到 both：同时保留 movie.nfo 与每条 .strm 同名 .nfo；撞名 MOVIE 去重只保留 movie.nfo
    cfg.nfo_naming = "both"
    cfg.save(only=[StrmExportSettings.nfo_naming])
    fourth = strm_export_sync_service.run()
    assert fourth["updated"] == 4
    assert fourth["failed"] == 0
    assert image_reads == []
    assert sorted(p.name for p in single_dir.glob("*.nfo")) == [
        "SINGLE-001.nfo",
        "movie.nfo",
    ]
    assert sorted(p.name for p in part_dir.glob("*.nfo")) == [
        "CD-001-cd1.nfo",
        "CD-001-cd2.nfo",
        "movie.nfo",
    ]
    assert sorted(p.name for p in mv_dir.glob("*.nfo")) == [
        "MV-001.nfo",
        "movie.nfo",
    ]
    assert [p.name.casefold() for p in colliding_dir.glob("*.nfo")] == ["movie.nfo"]

    # 切回 movie_nfo：自动清理所有同名 .nfo，仅保留 movie.nfo，且二次重跑全量 unchanged
    cfg.nfo_naming = "movie_nfo"
    cfg.save(only=[StrmExportSettings.nfo_naming])
    fifth = strm_export_sync_service.run()
    assert fifth["updated"] == 3  # colliding_dir 在 both 时已收敛为 ("movie.nfo",)，无需重写
    assert fifth["unchanged"] == 1
    assert fifth["failed"] == 0
    for directory in (single_dir, part_dir, mv_dir, colliding_dir):
        assert [p.name.casefold() for p in directory.glob("*.nfo")] == ["movie.nfo"]

    sixth = strm_export_sync_service.run(trigger_type="scheduled")
    assert sixth == {
        "total": 4,
        "created": 0,
        "updated": 0,
        "unchanged": 4,
        "removed": 0,
        "failed": 0,
    }
