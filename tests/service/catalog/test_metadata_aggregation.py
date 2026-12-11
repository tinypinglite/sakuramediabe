"""多源番号路由、最小覆盖集并发抓取与两阶段按需图片下载测试。"""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path

import pytest
from PIL import Image as PillowImage

from src.common.movie_numbers import classify_movie_number
from src.config.config import settings
from src.metadata.errors import MetadataNotFoundError
from src.plugins.extensions.metadata import (
    ALL_METADATA_FIELDS,
    PluginImageRef,
    PluginMetadataActor,
    PluginMetadataSource,
    PluginMovieMetadataDraft,
)
from src.service.catalog import metadata_source_settings_service
from src.service.catalog.plugin_sources import (
    MetadataSourceError,
    MetadataSourceService,
)


def _write_jpeg(path: Path, size: tuple[int, int] = (800, 539)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    PillowImage.new("RGB", size, "white").save(path, format="JPEG")
    return path


def _register_sources(
    monkeypatch,
    tmp_path: Path,
    sources: list[tuple[str, PluginMetadataSource]],
    field_priorities: dict[str, list[str]] | None = None,
) -> Path:
    root = tmp_path / "plugins"
    monkeypatch.setattr(settings.plugins, "root_dir", str(root))
    monkeypatch.setattr(
        settings.plugins, "enabled", [plugin_id for plugin_id, _ in sources]
    )
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        tuple((pid, pid, {}, source) for pid, source in sources),
    )
    priorities = {
        "base": [],
        "title": [],
        "summary": [],
        "images": [],
        "actors": [],
        "tags": [],
    }
    if field_priorities:
        priorities.update(field_priorities)
    monkeypatch.setattr(
        metadata_source_settings_service,
        "get_field_priorities",
        lambda: dict(priorities),
    )
    return root


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SSIS-001", "standard"),
        ("3DSVR-1846", "standard"),
        ("T28-615", "standard"),
        ("24ID-062", "standard"),
        ("IBW-478z", "standard"),
        ("FC2-PPV-4972378", "fc2"),
        ("fc2-1234567", "fc2"),
        ("FC2PPV-1234567", "fc2"),
        ("072625_001", "uncensored_numeric"),
        ("072625-001", "uncensored_numeric"),
        ("HEYZO-0024", "other"),
        ("HEYDOUGA-4030-2113", "other"),
        ("n0646", "other"),
        ("91CM-245", "other"),
    ],
)
def test_classify_movie_number_covers_all_kinds(raw: str, expected: str):
    assert classify_movie_number(raw) == expected


def test_concurrent_cover_set_fetch_and_zero_wasted_image_downloads(
    monkeypatch, tmp_path: Path
):
    barrier = threading.Barrier(2, timeout=5)
    calls: list[str] = []
    downloaded_from: list[str] = []

    def javbus_meta(number: str) -> PluginMovieMetadataDraft:
        calls.append("javbus")
        barrier.wait()
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="JavBus 标题",
            release_date=date(2025, 1, 15),
            duration_minutes=120,
            cover_image=PluginImageRef(url="https://javbus.invalid/cover.jpg"),
            maker_name="S1",
            actors=[PluginMetadataActor(name="女優A", gender=1)],
            tags=["中文标签"],
            plot_images=[PluginImageRef(url="https://javbus.invalid/plot-1.jpg")],
            source_id="jb-1",
            source_url="https://javbus.invalid/SSIS-001",
        )

    def javbus_download(ref: PluginImageRef, target: Path) -> Path:
        downloaded_from.append(f"javbus:{ref.url}")
        return _write_jpeg(target)

    def dmm_meta(number: str) -> PluginMovieMetadataDraft:
        calls.append("dmm")
        barrier.wait()
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="DMM 官方日文标题",
            release_date=date(2025, 1, 15),
            duration_minutes=120,
            cover_image=PluginImageRef(url="https://dmm.invalid/cover.jpg"),
            summary="DMM 官方日文简介内容",
            tags=["日文标签"],
            plot_images=[PluginImageRef(url="https://dmm.invalid/plot-1.jpg")],
            source_id="ssis00001",
            source_url="https://dmm.invalid/ssis00001",
        )

    def dmm_download(ref: PluginImageRef, target: Path) -> Path:
        raise AssertionError("DMM 图片不应被下载")

    def avmoo_meta(_number: str):
        raise AssertionError("备胎源 AVMOO 在第一波不应被调用")

    def fc2_meta(_number: str):
        raise AssertionError("FC2 专站不应被常规有码番号路由命中")

    _register_sources(
        monkeypatch,
        tmp_path,
        [
            (
                "javbus",
                PluginMetadataSource(
                    fetch_metadata=javbus_meta,
                    download_image=javbus_download,
                    excluded_prefixes=("FC2-",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
            (
                "dmm",
                PluginMetadataSource(
                    fetch_metadata=dmm_meta,
                    download_image=dmm_download,
                    supported_number_kinds=("standard",),
                    provided_fields=ALL_METADATA_FIELDS,
                ),
            ),
            (
                "avmoo",
                PluginMetadataSource(
                    fetch_metadata=avmoo_meta,
                    download_image=lambda _r, p: _write_jpeg(p),
                    supported_number_kinds=("standard",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
            (
                "fc2",
                PluginMetadataSource(
                    fetch_metadata=fc2_meta,
                    download_image=lambda _r, p: _write_jpeg(p),
                    supported_number_kinds=("fc2",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"actors"}),
                ),
            ),
        ],
        field_priorities={"title": ["dmm"], "summary": ["dmm"], "tags": ["javbus"]},
    )

    with MetadataSourceService.fetch("SSIS-001") as outcome:
        assert set(calls) == {"javbus", "dmm"}
        assert outcome.detail.title == "DMM 官方日文标题"
        assert outcome.detail.summary == "DMM 官方日文简介内容"
        assert outcome.detail.tags == ["中文标签"]
        assert [actor.name for actor in outcome.detail.actors] == ["女優A"]
        assert outcome.source["plugin_id"] == "javbus"
        assert outcome.field_sources["title"] == "dmm"
        assert outcome.field_sources["summary"] == "dmm"
        assert outcome.field_sources["cover_image"] == "javbus"
        assert downloaded_from == [
            "javbus:https://javbus.invalid/cover.jpg",
            "javbus:https://javbus.invalid/plot-1.jpg",
        ]
        cover_path = Path(outcome.detail.cover_image_path)
        plot_path = Path(outcome.detail.plot_image_paths[0])
        assert cover_path.exists()
        assert plot_path.exists()

    assert not cover_path.exists()
    assert not plot_path.exists()


def test_fc2_routing_merges_fc2_and_fc2cmadb_concurrently(
    monkeypatch, tmp_path: Path
):
    barrier = threading.Barrier(2, timeout=5)
    downloads: list[str] = []

    def dmm_meta(_number: str):
        raise AssertionError("DMM 不应被 FC2 番号调用")

    def javbus_meta(_number: str):
        raise AssertionError("JavBus 排除了 FC2-，不应被调用")

    def fc2_meta(number: str) -> PluginMovieMetadataDraft:
        barrier.wait()
        return PluginMovieMetadataDraft(
            movie_number="FC2-PPV-4972378",
            title="FC2 官方标题",
            release_date=date(2025, 2, 1),
            duration_minutes=65,
            cover_image=PluginImageRef(url="https://fc2.invalid/cover.jpg"),
            summary="FC2 官方简介",
            maker_name="FC2-PPV",
            tags=["素人"],
            plot_images=[PluginImageRef(url="https://fc2.invalid/plot-1.jpg")],
        )

    def fc2cmadb_meta(number: str) -> PluginMovieMetadataDraft:
        barrier.wait()
        return PluginMovieMetadataDraft(
            movie_number="FC2-PPV-4972378",
            title="CMADB 标题",
            release_date=date(2025, 2, 1),
            duration_minutes=65,
            cover_image=PluginImageRef(url="https://cmadb.invalid/cover.jpg"),
            maker_name="FC2-PPV",
            actors=[PluginMetadataActor(name="FC2女优", gender=1)],
            tags=["标签2"],
        )

    _register_sources(
        monkeypatch,
        tmp_path,
        [
            (
                "dmm",
                PluginMetadataSource(
                    fetch_metadata=dmm_meta,
                    download_image=lambda _r, p: _write_jpeg(p),
                    supported_number_kinds=("standard",),
                    provided_fields=ALL_METADATA_FIELDS,
                ),
            ),
            (
                "javbus",
                PluginMetadataSource(
                    fetch_metadata=javbus_meta,
                    download_image=lambda _r, p: _write_jpeg(p),
                    excluded_prefixes=("FC2-",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
            (
                "fc2",
                PluginMetadataSource(
                    fetch_metadata=fc2_meta,
                    download_image=lambda ref, p: (
                        downloads.append(f"fc2:{ref.url}") or _write_jpeg(p)
                    ),
                    supported_number_kinds=("fc2",),
                    provided_fields=frozenset(
                        {
                            "title",
                            "release_date",
                            "duration_minutes",
                            "cover_image",
                            "summary",
                            "maker_name",
                            "tags",
                            "plot_images",
                        }
                    ),
                ),
            ),
            (
                "fc2cmadb",
                PluginMetadataSource(
                    fetch_metadata=fc2cmadb_meta,
                    download_image=lambda _r, _p: (_ for _ in ()).throw(
                        AssertionError("FC2CMADB 不应下载封面")
                    ),
                    supported_number_kinds=("fc2",),
                    provided_fields=frozenset(
                        {
                            "title",
                            "release_date",
                            "duration_minutes",
                            "cover_image",
                            "maker_name",
                            "actors",
                            "tags",
                        }
                    ),
                ),
            ),
        ],
        # summary 虽配了优先 dmm，但在 FC2 番号下 dmm 被路由跳过，自动落到 fc2。
        field_priorities={"summary": ["dmm"]},
    )

    with MetadataSourceService.fetch("FC2-4972378") as outcome:
        assert outcome.detail.movie_number == "FC2-PPV-4972378"
        assert outcome.detail.title == "FC2 官方标题"
        assert outcome.detail.summary == "FC2 官方简介"
        assert [a.name for a in outcome.detail.actors] == ["FC2女优"]
        assert len(outcome.detail.plot_image_paths) == 1
        assert downloads == [
            "fc2:https://fc2.invalid/cover.jpg",
            "fc2:https://fc2.invalid/plot-1.jpg",
        ]


def test_cover_placeholder_falls_back_to_already_fetched_source_without_refetch(
    monkeypatch, tmp_path: Path
):
    dmm_meta_calls = 0

    def javbus_meta(number: str) -> PluginMovieMetadataDraft:
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="JavBus",
            release_date=date(2025, 1, 1),
            duration_minutes=100,
            cover_image=PluginImageRef(url="https://javbus.invalid/tiny.jpg"),
            plot_images=[PluginImageRef(url="https://javbus.invalid/plot-1.jpg")],
        )

    def dmm_meta(number: str) -> PluginMovieMetadataDraft:
        nonlocal dmm_meta_calls
        dmm_meta_calls += 1
        return PluginMovieMetadataDraft(
            movie_number=number,
            title="DMM",
            release_date=date(2025, 1, 1),
            duration_minutes=100,
            cover_image=PluginImageRef(url="https://dmm.invalid/good.jpg"),
            summary="DMM 简介",
        )

    _register_sources(
        monkeypatch,
        tmp_path,
        [
            (
                "javbus",
                PluginMetadataSource(
                    fetch_metadata=javbus_meta,
                    download_image=lambda ref, p: _write_jpeg(
                        p, (90, 122) if "tiny" in ref.url else (800, 539)
                    ),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
            (
                "dmm",
                PluginMetadataSource(
                    fetch_metadata=dmm_meta,
                    download_image=lambda _r, p: _write_jpeg(p, (800, 539)),
                    provided_fields=ALL_METADATA_FIELDS,
                ),
            ),
        ],
    )

    with MetadataSourceService.fetch("ABP-123") as outcome:
        assert dmm_meta_calls == 1
        assert outcome.field_sources["cover_image"] == "dmm"
        assert outcome.field_sources["plot_images"] == "javbus"
        assert len(outcome.source_errors) == 1
        assert outcome.source_errors[0].plugin_id == "javbus"


def test_fetch_summary_only_skips_images_and_distinguishes_not_found_vs_error(
    monkeypatch, tmp_path: Path
):
    _register_sources(
        monkeypatch,
        tmp_path,
        [
            (
                "javbus",
                PluginMetadataSource(
                    fetch_metadata=lambda _n: (_ for _ in ()).throw(
                        AssertionError("不含 summary 的源不应被调用")
                    ),
                    download_image=lambda _r, p: _write_jpeg(p),
                    excluded_prefixes=("FC2-",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
            (
                "dmm",
                PluginMetadataSource(
                    fetch_metadata=lambda n: (
                        PluginMovieMetadataDraft(
                            movie_number=n, summary="DMM 简介文本"
                        )
                        if n == "SSIS-001"
                        else None
                    ),
                    download_image=lambda _r, _p: (_ for _ in ()).throw(
                        AssertionError("补简介绝不能下载图片")
                    ),
                    supported_number_kinds=("standard",),
                    provided_fields=ALL_METADATA_FIELDS,
                ),
            ),
        ],
    )

    summary, pid, failures = MetadataSourceService.fetch_summary_only("SSIS-001")
    assert summary == "DMM 简介文本"
    assert pid == "dmm"
    assert failures == ()

    summary2, pid2, failures2 = MetadataSourceService.fetch_summary_only("SSIS-999")
    assert summary2 is None and pid2 is None and failures2 == ()

    # 没有匹配 FC2 的启用源时返回空且无错误，fetch() 则报未找到。
    summary3, pid3, failures3 = MetadataSourceService.fetch_summary_only("FC2-12345")
    assert summary3 is None and pid3 is None and failures3 == ()
    with pytest.raises(MetadataNotFoundError), MetadataSourceService.fetch("FC2-12345"):
        pass


def test_merged_required_validation_fails_cleanly_when_incomplete(
    monkeypatch, tmp_path: Path
):
    _register_sources(
        monkeypatch,
        tmp_path,
        [
            (
                "partial",
                PluginMetadataSource(
                    fetch_metadata=lambda n: PluginMovieMetadataDraft(
                        movie_number=n, summary="只有简介"
                    ),
                    provided_fields=frozenset({"summary"}),
                ),
            )
        ],
    )
    with pytest.raises(MetadataSourceError, match="缺少必填字段"), MetadataSourceService.fetch(
        "ABP-001"
    ):
        pass
