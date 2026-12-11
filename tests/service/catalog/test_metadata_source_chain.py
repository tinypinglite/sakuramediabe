import hashlib
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image as PillowImage

from src.config.config import settings
from src.metadata.errors import MetadataNotFoundError
from src.plugins.extensions.metadata import (
    PluginMetadataActor,
    PluginMetadataSource,
    PluginMovieMetadata,
)
from src.service.catalog import plugin_sources
from src.service.catalog.plugin_sources import (
    MetadataSourceError,
    MetadataSourceFailure,
    MetadataSourceService,
)


def _install_sources(monkeypatch, plugin_ids):
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        tuple((pid, pid, {}, SimpleNamespace()) for pid in plugin_ids),
    )
    monkeypatch.setattr(settings.plugins, "enabled", list(plugin_ids))


def _failure(plugin_id: str) -> MetadataSourceError:
    return MetadataSourceError(
        plugin_id,
        failures=(
            MetadataSourceFailure(
                plugin_id=plugin_id, source_name=plugin_id, detail=f"{plugin_id} failed"
            ),
        ),
    )


def _make_detail(
    movie_number: str,
    *,
    title: str = "测试标题",
    cover_image_path: str = "/tmp/cover.jpg",
    plot_image_paths: list[str] | None = None,
    summary: str = "",
    maker_name: str | None = None,
    director_name: str | None = None,
    series_name: str | None = None,
    actors: list[PluginMetadataActor] | None = None,
    tags: list[str] | None = None,
) -> PluginMovieMetadata:
    return PluginMovieMetadata(
        movie_number=movie_number,
        title=title,
        release_date=date(2024, 1, 1),
        duration_minutes=120,
        cover_image_path=cover_image_path,
        summary=summary,
        maker_name=maker_name,
        director_name=director_name,
        series_name=series_name,
        actors=actors or [],
        tags=tags or [],
        plot_image_paths=plot_image_paths if plot_image_paths is not None else [],
        source_id="1",
        source_url="https://example.invalid/movie",
    )


def _ok(
    plugin_id: str,
    movie_number: str,
    *,
    plot_image_paths: list[str] | None = None,
    **kwargs,
):
    plots = ["/tmp/plot-1.jpg"] if plot_image_paths is None else plot_image_paths
    return (
        _make_detail(movie_number, plot_image_paths=plots, **kwargs),
        {"plugin_id": plugin_id, "display_name": plugin_id},
        set(),
    )


def _save_image(path: Path, size: tuple[int, int], color: str = "white") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    PillowImage.new("RGB", size, color).save(path, format="JPEG")
    return path


def _register_real_plugins(monkeypatch, tmp_path: Path, handlers: dict):
    root = tmp_path / "plugins"
    monkeypatch.setattr(settings.plugins, "root_dir", str(root))
    plugin_ids = list(handlers.keys())
    monkeypatch.setattr(settings.plugins, "enabled", plugin_ids)
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        tuple(
            (
                pid,
                pid,
                {},
                PluginMetadataSource(fetch_movie=handler),
            )
            for pid, handler in handlers.items()
        ),
    )
    return root


def test_fetch_stops_at_first_hit_and_falls_through_not_found_or_error(monkeypatch):
    _install_sources(monkeypatch, ["first", "second"])
    calls: list[str] = []

    def first_hits(_cls, plugin_id, movie_number):
        calls.append(plugin_id)
        return _ok(plugin_id, movie_number)

    monkeypatch.setattr(
        MetadataSourceService, "_load_plugin", classmethod(first_hits)
    )
    with MetadataSourceService.fetch("ABP-001") as outcome:
        assert outcome.source["plugin_id"] == "first"
    assert calls == ["first"]

    _install_sources(monkeypatch, ["missing", "broken", "ok"])

    def fall_through(_cls, plugin_id, movie_number):
        if plugin_id == "missing":
            raise MetadataNotFoundError("movie", movie_number)
        if plugin_id == "broken":
            raise _failure(plugin_id)
        return _ok(plugin_id, movie_number)

    monkeypatch.setattr(
        MetadataSourceService, "_load_plugin", classmethod(fall_through)
    )
    with MetadataSourceService.fetch("ABP-001") as outcome:
        assert outcome.source["plugin_id"] == "ok"
        assert [item.plugin_id for item in outcome.source_errors] == ["broken"]


def test_fetch_supplements_missing_plots_and_empty_fields_then_stops(
    monkeypatch, tmp_path: Path
):
    _install_sources(monkeypatch, ["primary", "supplement", "third"])
    calls: list[str] = []

    p_cover = _save_image(tmp_path / "primary" / "cover.jpg", (400, 300))
    s_cover = _save_image(tmp_path / "supplement" / "cover.jpg", (400, 300))
    s_plot = _save_image(tmp_path / "supplement" / "plot-01.jpg", (600, 400))

    def loader(_cls, plugin_id, movie_number):
        calls.append(plugin_id)
        if plugin_id == "primary":
            return (
                _make_detail(
                    movie_number,
                    title="主源标题",
                    cover_image_path=str(p_cover),
                    plot_image_paths=[],
                    summary="",
                    maker_name="主源片商",
                    director_name=None,
                    series_name=None,
                    actors=[PluginMetadataActor(name="主源演员", gender=1)],
                    tags=[],
                ),
                {"plugin_id": "primary", "display_name": "主源"},
                {p_cover.resolve()},
            )
        if plugin_id == "supplement":
            return (
                _make_detail(
                    movie_number,
                    title="副源标题",
                    cover_image_path=str(s_cover),
                    plot_image_paths=[str(s_plot)],
                    summary="副源简介",
                    maker_name="副源片商",
                    director_name="副源导演",
                    series_name="副源系列",
                    actors=[PluginMetadataActor(name="副源演员")],
                    tags=["剧情", "单体"],
                ),
                {"plugin_id": "supplement", "display_name": "副源"},
                {s_cover.resolve(), s_plot.resolve()},
            )
        raise AssertionError("补齐剧照后不应继续查询第三个插件")

    monkeypatch.setattr(MetadataSourceService, "_load_plugin", classmethod(loader))

    with MetadataSourceService.fetch("ABW-052") as outcome:
        assert calls == ["primary", "supplement"]
        assert outcome.source["plugin_id"] == "primary"
        assert outcome.detail.title == "主源标题"
        assert outcome.detail.cover_image_path == str(p_cover)
        assert outcome.detail.plot_image_paths == [str(s_plot)]
        assert outcome.detail.summary == "副源简介"
        assert outcome.detail.maker_name == "主源片商"
        assert outcome.detail.director_name == "副源导演"
        assert outcome.detail.series_name == "副源系列"
        assert [actor.name for actor in outcome.detail.actors] == ["主源演员"]
        assert outcome.detail.tags == ["剧情", "单体"]
        # 副源未采纳的封面立即清理，被采纳的剧照和主源封面在上下文内保持可读。
        assert not s_cover.exists()
        assert p_cover.exists()
        assert s_plot.exists()

    assert not p_cover.exists()
    assert not s_plot.exists()


def test_fetch_keeps_primary_when_supplement_sources_fail_or_lack_plots(
    monkeypatch, tmp_path: Path
):
    _install_sources(monkeypatch, ["primary", "broken", "empty_plots"])
    p_cover = _save_image(tmp_path / "primary" / "cover.jpg", (400, 300))
    e_cover = _save_image(tmp_path / "empty" / "cover.jpg", (400, 300))

    def loader(_cls, plugin_id, movie_number):
        if plugin_id == "primary":
            return (
                _make_detail(
                    movie_number,
                    cover_image_path=str(p_cover),
                    plot_image_paths=[],
                    summary="",
                ),
                {"plugin_id": "primary", "display_name": "主源"},
                {p_cover.resolve()},
            )
        if plugin_id == "broken":
            raise _failure("broken")
        return (
            _make_detail(
                movie_number,
                cover_image_path=str(e_cover),
                plot_image_paths=[],
                summary="搭便车简介",
            ),
            {"plugin_id": "empty_plots", "display_name": "无剧照源"},
            {e_cover.resolve()},
        )

    monkeypatch.setattr(MetadataSourceService, "_load_plugin", classmethod(loader))

    with MetadataSourceService.fetch("ABW-052") as outcome:
        assert outcome.source["plugin_id"] == "primary"
        assert outcome.detail.plot_image_paths == []
        assert outcome.detail.summary == "搭便车简介"
        assert [item.plugin_id for item in outcome.source_errors] == ["broken"]
        assert not e_cover.exists()
        assert p_cover.exists()

    assert not p_cover.exists()


def test_load_plugin_filters_tiny_and_placeholder_images_and_triggers_supplement(
    monkeypatch, tmp_path: Path
):
    root = tmp_path / "plugins"

    def avmoo_fetch(movie_number: str) -> PluginMovieMetadata:
        req = root / "avmoo" / "data" / "metadata-tmp" / "req1"
        cover = _save_image(req / "cover.jpg", (800, 539))
        tiny_plot = _save_image(req / "plot-01.jpg", (90, 122))
        return _make_detail(
            movie_number,
            title="AVMOO标题",
            cover_image_path=str(cover),
            plot_image_paths=[str(tiny_plot)],
        )

    def javbus_fetch(movie_number: str) -> PluginMovieMetadata:
        req = root / "javbus" / "data" / "metadata-tmp" / "req2"
        cover = _save_image(req / "cover.jpg", (800, 539))
        good_plot = _save_image(req / "plot-01.jpg", (120, 200))
        return _make_detail(
            movie_number,
            title="JavBus标题",
            cover_image_path=str(cover),
            plot_image_paths=[str(good_plot)],
            tags=["中文标签"],
        )

    _register_real_plugins(
        monkeypatch,
        tmp_path,
        {"avmoo": avmoo_fetch, "javbus": javbus_fetch},
    )

    with MetadataSourceService.fetch("ABW-052") as outcome:
        assert outcome.source["plugin_id"] == "avmoo"
        assert outcome.detail.title == "AVMOO标题"
        assert len(outcome.detail.plot_image_paths) == 1
        assert "javbus" in outcome.detail.plot_image_paths[0]
        assert outcome.detail.tags == ["中文标签"]
        # avmoo 的 90x122 无效剧照已剔除并删除，javbus 的 120x200 合法竖图保留。
        assert not (root / "avmoo" / "data" / "metadata-tmp" / "req1" / "plot-01.jpg").exists()
        assert Path(outcome.detail.plot_image_paths[0]).exists()


def test_load_plugin_rejects_tiny_cover_and_falls_back_to_next_source(
    monkeypatch, tmp_path: Path
):
    root = tmp_path / "plugins"

    def bad_cover_fetch(movie_number: str) -> PluginMovieMetadata:
        req = root / "bad_cover" / "data" / "metadata-tmp" / "req1"
        tiny_cover = _save_image(req / "cover.jpg", (90, 122))
        return _make_detail(
            movie_number,
            cover_image_path=str(tiny_cover),
            plot_image_paths=[],
        )

    def good_fetch(movie_number: str) -> PluginMovieMetadata:
        req = root / "good" / "data" / "metadata-tmp" / "req2"
        cover = _save_image(req / "cover.jpg", (800, 539))
        plot = _save_image(req / "plot-01.jpg", (600, 400))
        return _make_detail(
            movie_number,
            title="有效封面源",
            cover_image_path=str(cover),
            plot_image_paths=[str(plot)],
        )

    _register_real_plugins(
        monkeypatch,
        tmp_path,
        {"bad_cover": bad_cover_fetch, "good": good_fetch},
    )

    with MetadataSourceService.fetch("ABW-052") as outcome:
        assert outcome.source["plugin_id"] == "good"
        assert outcome.detail.title == "有效封面源"
        assert [item.plugin_id for item in outcome.source_errors] == ["bad_cover"]
        assert "封面图片无效" in outcome.source_errors[0].detail
        assert not (root / "bad_cover" / "data" / "metadata-tmp" / "req1").exists()


def test_load_plugin_rejects_known_placeholder_md5_even_if_large(
    monkeypatch, tmp_path: Path
):
    root = tmp_path / "plugins"
    payload = b"fake-placeholder-bytes"

    monkeypatch.setattr(
        plugin_sources,
        "_PLACEHOLDER_IMAGE_MD5S",
        frozenset({hashlib.md5(payload).hexdigest()}),
    )

    def placeholder_fetch(movie_number: str) -> PluginMovieMetadata:
        req = root / "p1" / "data" / "metadata-tmp" / "req1"
        cover = _save_image(req / "cover.jpg", (800, 539))
        plot = req / "plot-01.jpg"
        plot.write_bytes(payload)
        return _make_detail(
            movie_number,
            cover_image_path=str(cover),
            plot_image_paths=[str(plot)],
        )

    _register_real_plugins(monkeypatch, tmp_path, {"p1": placeholder_fetch})

    with MetadataSourceService.fetch("ABW-052") as outcome:
        assert outcome.source["plugin_id"] == "p1"
        assert outcome.detail.plot_image_paths == []
        assert not (root / "p1" / "data" / "metadata-tmp" / "req1" / "plot-01.jpg").exists()


def test_fetch_error_semantics_for_all_failed_not_found_and_no_sources(monkeypatch):
    _install_sources(monkeypatch, ["one", "two"])
    monkeypatch.setattr(
        MetadataSourceService,
        "_load_plugin",
        classmethod(lambda _cls, pid, _num: (_ for _ in ()).throw(_failure(pid))),
    )
    with pytest.raises(MetadataSourceError) as exc_info, MetadataSourceService.fetch("ABP-001"):
        pass
    assert [item.plugin_id for item in exc_info.value.failures] == ["one", "two"]

    _install_sources(monkeypatch, ["one"])
    monkeypatch.setattr(
        MetadataSourceService,
        "_load_plugin",
        classmethod(
            lambda _cls, _pid, num: (_ for _ in ()).throw(
                MetadataNotFoundError("movie", num)
            )
        ),
    )
    with pytest.raises(MetadataNotFoundError), MetadataSourceService.fetch("ABP-001"):
        pass

    _install_sources(monkeypatch, [])
    with (
        pytest.raises(MetadataSourceError, match="未启用任何元数据插件"),
        MetadataSourceService.fetch("ABP-001"),
    ):
        pass
