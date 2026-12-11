"""影片详情手动单源刮削（列表/预览/图片签名访问/选择性应用/清理）API 测试。"""

from __future__ import annotations

import json
import time
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

from PIL import Image as PillowImage

from src.common.media_paths import manual_scrape_previews_root
from src.config.config import settings
from src.model import (
    TRANSLATION_STATUS_PENDING,
    TRANSLATION_STATUS_SKIPPED,
    TRANSLATION_STATUS_TRANSLATED,
    Actor,
    Image,
    Movie,
    MovieActor,
    MovieTag,
    MovieTranslation,
    Tag,
)
from src.plugins import (
    ALL_METADATA_FIELDS,
    PluginImageRef,
    PluginMetadataActor,
    PluginMetadataSource,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)
from src.service.catalog.ownership_gateway import (
    take_movie_actor_list_ownership,
    update_movie_host_manual,
    update_movie_host_translation,
)
from src.service.catalog.plugin_sources import MetadataSourceService
from src.service.system import activity_cleanup_service


def _jpeg_bytes(width: int = 400, height: int = 300, color=(180, 40, 60)) -> bytes:
    buf = BytesIO()
    PillowImage.new("RGB", (width, height), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_list_manual_scrape_sources_exposes_all_enabled_with_match_flag(
    client, auth_headers, monkeypatch
):
    Movie.create(movie_number="SSIS-101", title="Original Title")
    Movie.create(movie_number="FC2-PPV-123456", title="FC2 Original")

    standard_src = PluginMetadataSource(
        fetch_movie=lambda _n: None,
        supported_number_kinds=("standard",),
        provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
    )
    fc2_src = PluginMetadataSource(
        fetch_movie=lambda _n: None,
        supported_number_kinds=("fc2",),
        provided_fields=frozenset({"title", "cover_image"}),
    )
    disabled_src = PluginMetadataSource(fetch_movie=lambda _n: None)

    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        (
            ("dmm_meta", "DMM", {}, standard_src),
            ("fc2_meta", "FC2", {}, fc2_src),
            ("disabled_meta", "Disabled", {}, disabled_src),
        ),
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["dmm_meta", "fc2_meta"])

    resp = client.get("/movies/SSIS-101/manual-scrape/sources", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    items = resp.json()
    assert [item["plugin_id"] for item in items] == ["dmm_meta", "fc2_meta"]
    assert items[0]["matches_movie_number"] is True
    assert items[1]["matches_movie_number"] is False
    assert "summary" not in items[0]["provided_fields"]

    fc2_resp = client.get(
        "/movies/FC2-PPV-123456/manual-scrape/sources", headers=auth_headers
    )
    assert fc2_resp.status_code == 200
    fc2_items = fc2_resp.json()
    assert fc2_items[0]["matches_movie_number"] is False
    assert fc2_items[1]["matches_movie_number"] is True

    missing = client.get("/movies/NOPE-999/manual-scrape/sources", headers=auth_headers)
    assert missing.status_code == 404


def test_manual_scrape_v2_preview_signed_images_and_selective_apply(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    monkeypatch.setattr(settings.plugins, "root_dir", str(tmp_path / "plugins"))

    old_actor = Actor.create(name="旧演员", alias_name="旧演员", gender=1)
    old_tag = Tag.create(name="旧标签")
    movie = Movie.create(
        movie_number="SSIS-202",
        title="旧已翻标题",
        summary="旧简介",
        release_date=datetime(2023, 1, 1),
        duration_minutes=90,
        maker_name="旧厂商",
        director_name="旧导演",
        metadata_source={"plugin_id": "origin_src", "display_name": "Origin"},
    )
    MovieActor.create(movie=movie, actor=old_actor)
    MovieTag.create(movie=movie, tag=old_tag)
    # 模拟标题已被内置翻译接管且演员表被人工管理。
    update_movie_host_translation(movie.id, {"title": "旧已翻标题"})
    take_movie_actor_list_ownership(movie.id)
    MovieTranslation.create(
        movie=movie,
        raw_title="旧日文标题",
        raw_summary="旧日文简介",
        title_status=TRANSLATION_STATUS_TRANSLATED,
        summary_status=TRANSLATION_STATUS_TRANSLATED,
    )

    cover_bytes = _jpeg_bytes(800, 538, (20, 120, 200))
    plot_bytes = _jpeg_bytes(480, 320, (40, 180, 90))
    tiny_placeholder = _jpeg_bytes(80, 60, (10, 10, 10))

    def _fetch_metadata(number: str) -> PluginMovieMetadataDraft:
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="新日文标题",
            summary="新详细简介",
            release_date=date(2025, 6, 15),
            duration_minutes=140,
            maker_name="S1",
            director_name="新导演",
            series_name="新系列",
            actors=[PluginMetadataActor(name="新女优A", gender=1)],
            tags=["巨乳", "单体作品"],
            cover_image=PluginImageRef(url="https://example.com/cover.jpg"),
            plot_images=[
                PluginImageRef(url="https://example.com/plot-1.jpg"),
                PluginImageRef(url="https://example.com/plot-tiny.jpg"),
            ],
            source_url="https://example.com/SSIS-202",
            source_id="ssis202",
        )

    def _download_image(ref: PluginImageRef, target: Path) -> Path:
        if "cover" in ref.url:
            target.write_bytes(cover_bytes)
        elif "tiny" in ref.url:
            target.write_bytes(tiny_placeholder)
        else:
            target.write_bytes(plot_bytes)
        return target

    v2_source = PluginMetadataSource(
        fetch_metadata=_fetch_metadata,
        download_image=_download_image,
    )
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        (("dmm_meta", "DMM", {}, v2_source),),
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["dmm_meta"])

    # 1. 预览抓取
    preview_resp = client.post(
        "/movies/SSIS-202/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "dmm_meta"},
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    preview_id = preview["preview_id"]
    assert preview["source"]["plugin_id"] == "dmm_meta"
    assert preview["title"] == "新日文标题"
    assert preview["summary"] == "新详细简介"
    assert preview["failed_plot_image_count"] == 1
    assert preview["cover_image_warning"] is None
    assert preview["cover_image_url"] is not None
    assert len(preview["plot_image_urls"]) == 1
    assert set(preview["available_fields"]) == {
        "title",
        "summary",
        "cover_image",
        "plot_images",
        "release_date",
        "duration_minutes",
        "maker_name",
        "director_name",
        "series_name",
        "actors",
        "tags",
    }

    # 2. 签名预览图可直接经 /files/images 访问
    cover_fetch = client.get(preview["cover_image_url"])
    assert cover_fetch.status_code == 200
    assert cover_fetch.content == cover_bytes
    plot_fetch = client.get(preview["plot_image_urls"][0])
    assert plot_fetch.status_code == 200
    assert plot_fetch.content == plot_bytes

    # 3. 仅选择采用 title + cover_image + plot_images + actors；summary/maker/tags 应保持旧值
    apply_resp = client.post(
        "/movies/SSIS-202/manual-scrape/apply",
        headers=auth_headers,
        json={
            "preview_id": preview_id,
            "fields": ["title", "cover_image", "plot_images", "actors"],
        },
    )
    assert apply_resp.status_code == 200, apply_resp.text
    detail = apply_resp.json()
    assert detail["title"] == "新日文标题"
    assert detail["summary"] == "旧简介"
    assert detail["maker_name"] == "旧厂商"
    assert detail["director_name"] == "旧导演"
    assert detail["duration_minutes"] == 90
    assert [t["name"] for t in detail["tags"]] == ["旧标签"]
    assert [a["name"] for a in detail["actors"]] == ["新女优A"]
    assert detail["is_actors_manually_managed"] is False
    assert detail["cover_image"] is not None
    assert len(detail["plot_images"]) == 1
    assert detail["metadata_source"]["plugin_id"] == "dmm_meta"

    # 验证字段 owner 已释放且翻译表仅重置了 title，summary 维持已翻状态
    refreshed = Movie.get_by_id(movie.id)
    assert "title" not in (refreshed.field_owners or {})
    assert "actors" not in (refreshed.field_owners or {})
    tr = MovieTranslation.get(MovieTranslation.movie == movie.id)
    assert tr.raw_title == "新日文标题"
    assert tr.title_status == TRANSLATION_STATUS_PENDING
    assert tr.raw_summary == "旧日文简介"
    assert tr.summary_status == TRANSLATION_STATUS_TRANSLATED

    # 应用完成后暂存预览目录应立即回收，再次 apply 返回 404
    assert not (manual_scrape_previews_root() / preview_id).exists()
    reuse = client.post(
        "/movies/SSIS-202/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview_id, "fields": ["title"]},
    )
    assert reuse.status_code == 404


def test_manual_scrape_v2_partial_fields_and_cover_warning(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    Movie.create(
        movie_number="ABP-303",
        title="保留标题",
        summary="",
        duration_minutes=110,
        metadata_source={"plugin_id": "r18", "display_name": "R18.dev"},
    )

    tiny_cover = _jpeg_bytes(90, 122, (200, 200, 200))

    def _fetch_metadata(number: str) -> PluginMovieMetadataDraft:
        # 仅返回简介与占位封面，缺少 title/release_date/duration_minutes，不应报错。
        return PluginMovieMetadataDraft(
            movie_number=number,
            summary="补充的完整剧情简介",
            cover_image=PluginImageRef(url="https://example.com/now_printing.jpg"),
        )

    def _download_image(_ref: PluginImageRef, target: Path) -> Path:
        target.write_bytes(tiny_cover)
        return target

    partial_src = PluginMetadataSource(
        fetch_metadata=_fetch_metadata,
        download_image=_download_image,
    )
    monkeypatch.setattr(
        MetadataSourceService, "sources", (("summary_src", "SummarySrc", {}, partial_src),)
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["summary_src"])

    resp = client.post(
        "/movies/ABP-303/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "summary_src"},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    assert preview["available_fields"] == ["summary"]
    assert preview["cover_image_url"] is None
    assert preview["cover_image_warning"] is not None

    # 尝试应用不可用字段应 422
    bad_apply = client.post(
        "/movies/ABP-303/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview["preview_id"], "fields": ["cover_image"]},
    )
    assert bad_apply.status_code == 422

    # 应用 summary 后原 metadata_source 保留（部分摘取不覆盖主源），summary 更新
    ok_apply = client.post(
        "/movies/ABP-303/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview["preview_id"], "fields": ["summary"]},
    )
    assert ok_apply.status_code == 200, ok_apply.text
    body = ok_apply.json()
    assert body["summary"] == "补充的完整剧情简介"
    assert body["title"] == "保留标题"
    assert body["metadata_source"]["plugin_id"] == "r18"


def test_manual_scrape_legacy_v1_plugin_and_discard_and_errors(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    monkeypatch.setattr(settings.plugins, "root_dir", str(tmp_path / "plugins"))
    Movie.create(movie_number="IPX-404", title="Old")
    Movie.create(movie_number="IPX-405", title="Other")

    cover_bytes = _jpeg_bytes(600, 400, (120, 60, 180))

    def _legacy_fetch(number: str) -> PluginMovieMetadata | None:
        if number == "IPX-405":
            return None
        req_dir = tmp_path / "plugins" / "legacy_meta" / "data" / "metadata-tmp" / "req1"
        req_dir.mkdir(parents=True, exist_ok=True)
        cover_file = req_dir / "cover.jpg"
        cover_file.write_bytes(cover_bytes)
        return PluginMovieMetadata(
            movie_number=number,
            title="Legacy Title",
            release_date=date(2024, 8, 1),
            duration_minutes=130,
            cover_image_path=str(cover_file),
            summary="Legacy Summary",
            tags=["单体"],
        )

    legacy_src = PluginMetadataSource(fetch_movie=_legacy_fetch)
    monkeypatch.setattr(
        MetadataSourceService, "sources", (("legacy_meta", "Legacy", {}, legacy_src),)
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["legacy_meta"])

    # 未启用源 -> 404
    disabled_resp = client.post(
        "/movies/IPX-404/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "unknown_meta"},
    )
    assert disabled_resp.status_code == 404

    # 源未找到影片 -> 404
    not_found_resp = client.post(
        "/movies/IPX-405/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "legacy_meta"},
    )
    assert not_found_resp.status_code == 404

    # 旧协议预览成功且清理了插件 metadata-tmp 文件
    resp = client.post(
        "/movies/IPX-404/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "legacy_meta"},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    preview_id = preview["preview_id"]
    assert preview["title"] == "Legacy Title"
    assert preview["cover_image_url"] is not None
    assert not (
        tmp_path / "plugins" / "legacy_meta" / "data" / "metadata-tmp" / "req1" / "cover.jpg"
    ).exists()

    # 跨影片借用 preview_id 应被拒绝 (404)
    cross_movie = client.post(
        "/movies/IPX-405/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview_id, "fields": ["title"]},
    )
    assert cross_movie.status_code == 404

    # 主动丢弃预览幂等清理
    del_resp = client.delete(
        f"/movies/IPX-404/manual-scrape/previews/{preview_id}",
        headers=auth_headers,
    )
    assert del_resp.status_code == 204
    assert not (manual_scrape_previews_root() / preview_id).exists()
    del_again = client.delete(
        f"/movies/IPX-404/manual-scrape/previews/{preview_id}",
        headers=auth_headers,
    )
    assert del_again.status_code == 204


def test_manual_scrape_expired_preview_rejected(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    Movie.create(movie_number="SSIS-505", title="Old")

    src = PluginMetadataSource(
        fetch_metadata=lambda n: PluginMovieMetadataDraft(movie_number=n, title="New"),
        download_image=lambda _r, p: p,
    )
    monkeypatch.setattr(MetadataSourceService, "sources", (("m1", "M1", {}, src),))
    monkeypatch.setattr(settings.plugins, "enabled", ["m1"])

    resp = client.post(
        "/movies/SSIS-505/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "m1"},
    )
    assert resp.status_code == 200
    preview_id = resp.json()["preview_id"]

    # 人工改写 session.json 使预览过期
    session_file = manual_scrape_previews_root() / preview_id / "session.json"
    data = json.loads(session_file.read_text(encoding="utf-8"))
    data["expires_at"] = time.time() - 10
    session_file.write_text(json.dumps(data), encoding="utf-8")

    expired = client.post(
        "/movies/SSIS-505/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview_id, "fields": ["title"]},
    )
    assert expired.status_code == 404
    assert not (manual_scrape_previews_root() / preview_id).exists()


def test_manual_scrape_custom_query_movie_number_keeps_local_number(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    Movie.create(movie_number="FC2-123456", title="Old FC2 Title")

    received_queries: list[str] = []

    def _fetch_metadata(number: str) -> PluginMovieMetadataDraft:
        received_queries.append(number)
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="Scraped FC2 Title",
            summary="Scraped FC2 Summary",
        )

    fc2_src = PluginMetadataSource(
        fetch_metadata=_fetch_metadata,
        download_image=lambda _r, p: p,
    )
    monkeypatch.setattr(MetadataSourceService, "sources", (("fc2", "FC2", {}, fc2_src),))
    monkeypatch.setattr(settings.plugins, "enabled", ["fc2"])

    preview_resp = client.post(
        "/movies/FC2-123456/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "fc2", "query_movie_number": "FC2-PPV-123456"},
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert received_queries == ["FC2-PPV-123456"]
    assert preview["movie_number"] == "FC2-123456"
    assert preview["queried_movie_number"] == "FC2-PPV-123456"

    apply_resp = client.post(
        "/movies/FC2-123456/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview["preview_id"], "fields": ["title", "summary"]},
    )
    assert apply_resp.status_code == 200, apply_resp.text
    detail = apply_resp.json()
    assert detail["movie_number"] == "FC2-123456"
    assert detail["title"] == "Scraped FC2 Title"
    assert detail["summary"] == "Scraped FC2 Summary"


def test_manual_scrape_creates_pending_translation_when_manual_owner_had_no_row(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    movie = Movie.create(
        movie_number="SSIS-606",
        title="人工标题",
        summary="人工简介",
    )
    # 模拟无历史 MovieTranslation 行且 title/summary 均为人工接管。
    update_movie_host_manual([movie.id], {"title": "人工标题", "summary": "人工简介"})

    src = PluginMetadataSource(
        fetch_metadata=lambda n: PluginMovieMetadataDraft(
            movie_number="SSIS-606",
            title="新日文标题",
            summary="新日文简介",
            release_date=date(2025, 7, 1),
            duration_minutes=150,
            maker_name="S1",
            director_name="新导演",
            series_name="新系列",
            tags=["Big Tits", "单体作品"],
        ),
        download_image=lambda _r, p: p,
    )
    monkeypatch.setattr(MetadataSourceService, "sources", (("m1", "M1", {}, src),))
    monkeypatch.setattr(settings.plugins, "enabled", ["m1"])

    # 使用变体查询番号（无连字符）应能正常预览，且预览标签按宿主语言规范化。
    preview_resp = client.post(
        "/movies/SSIS-606/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "m1", "query_movie_number": "ssis606"},
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert "巨乳" in preview["tags"]
    assert "Big Tits" not in preview["tags"]

    # 仅采用 title + 其余基础字段 + tags；未勾选 summary 应保持 SKIPPED。
    apply_resp = client.post(
        "/movies/SSIS-606/manual-scrape/apply",
        headers=auth_headers,
        json={
            "preview_id": preview["preview_id"],
            "fields": [
                "title",
                "release_date",
                "duration_minutes",
                "maker_name",
                "director_name",
                "series_name",
                "tags",
            ],
        },
    )
    assert apply_resp.status_code == 200, apply_resp.text
    detail = apply_resp.json()
    assert detail["title"] == "新日文标题"
    assert detail["summary"] == "人工简介"
    assert detail["release_date"] == "2025-07-01"
    assert detail["duration_minutes"] == 150
    assert detail["maker_name"] == "S1"
    assert detail["director_name"] == "新导演"
    assert detail["series_name"] == "新系列"
    assert {tag["name"] for tag in detail["tags"]} == {"巨乳", "单体作品"}

    tr = MovieTranslation.get(MovieTranslation.movie == movie.id)
    assert tr.raw_title == "新日文标题"
    assert tr.title_status == TRANSLATION_STATUS_PENDING
    assert tr.summary_status == TRANSLATION_STATUS_SKIPPED


def test_manual_scrape_english_warning_legacy_corrupt_image_and_scheduled_cleanup(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    monkeypatch.setattr(settings.plugins, "root_dir", str(tmp_path / "plugins"))
    Movie.create(movie_number="IPX-707", title="Old")

    tiny_cover = _jpeg_bytes(90, 122, (200, 200, 200))
    good_plot = _jpeg_bytes(480, 320, (40, 180, 90))

    def _legacy_with_corrupt_plot(number: str) -> PluginMovieMetadata:
        req_dir = tmp_path / "plugins" / "legacy_bad" / "data" / "metadata-tmp" / "req1"
        req_dir.mkdir(parents=True, exist_ok=True)
        cover_file = req_dir / "cover.jpg"
        cover_file.write_bytes(tiny_cover)
        corrupt_plot = req_dir / "plot-1.jpg"
        corrupt_plot.write_bytes(b"not-a-valid-image")
        good_plot_file = req_dir / "plot-2.jpg"
        good_plot_file.write_bytes(good_plot)
        return PluginMovieMetadata(
            movie_number="IPX-707",
            title="Legacy Title",
            release_date=date(2024, 8, 1),
            duration_minutes=120,
            cover_image_path=str(cover_file),
            plot_image_paths=[str(corrupt_plot), str(good_plot_file)],
        )

    legacy_src = PluginMetadataSource(fetch_movie=_legacy_with_corrupt_plot)
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        (("legacy_bad", "LegacyBad", {}, legacy_src),),
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["legacy_bad"])

    resp = client.post(
        "/movies/IPX-707/manual-scrape/preview",
        headers={**auth_headers, "Accept-Language": "en"},
        json={"plugin_id": "legacy_bad", "query_movie_number": "ipx707"},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    assert preview["cover_image_url"] is None
    assert preview["cover_image_warning"] == "Image dimensions too small (90x122)"
    assert preview["failed_plot_image_count"] == 1
    assert len(preview["plot_image_urls"]) == 1

    # 过期暂存目录会被活动中心定时清理回收，未过期的保留。
    preview_id = preview["preview_id"]
    session_file = manual_scrape_previews_root() / preview_id / "session.json"
    data = json.loads(session_file.read_text(encoding="utf-8"))
    data["expires_at"] = time.time() - 5
    session_file.write_text(json.dumps(data), encoding="utf-8")

    stats = activity_cleanup_service.cleanup()
    assert stats["deleted_manual_scrape_previews"] == 1
    assert not (manual_scrape_previews_root() / preview_id).exists()


def test_manual_scrape_plot_only_keeps_existing_cropped_thin_cover(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    existing_cover = Image.create(origin="movies/aa/SSIS-808/cover.jpg")
    existing_thin = Image.create(origin="movies/aa/SSIS-808/thin-cover.jpg")
    movie = Movie.create(
        movie_number="SSIS-808",
        title="Keep Thin Cover",
        cover_image=existing_cover,
        thin_cover_image=existing_thin,
    )

    plot_bytes = _jpeg_bytes(480, 320, (40, 180, 90))
    src = PluginMetadataSource(
        fetch_metadata=lambda n: PluginMovieMetadataDraft(
            movie_number=n,
            plot_images=[PluginImageRef(url="https://example.com/plot-1.jpg")],
        ),
        download_image=lambda _r, target: (target.write_bytes(plot_bytes), target)[1],
    )
    monkeypatch.setattr(MetadataSourceService, "sources", (("m1", "M1", {}, src),))
    monkeypatch.setattr(settings.plugins, "enabled", ["m1"])

    preview = client.post(
        "/movies/SSIS-808/manual-scrape/preview",
        headers=auth_headers,
        json={"plugin_id": "m1"},
    ).json()
    apply_resp = client.post(
        "/movies/SSIS-808/manual-scrape/apply",
        headers=auth_headers,
        json={"preview_id": preview["preview_id"], "fields": ["plot_images"]},
    )
    assert apply_resp.status_code == 200, apply_resp.text
    refreshed = Movie.get_by_id(movie.id)
    assert refreshed.thin_cover_image_id == existing_thin.id
