from types import SimpleNamespace

import pytest

from src.config.config import settings
from src.metadata.errors import MetadataNotFoundError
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


def _ok(plugin_id: str, movie_number: str):
    return (
        SimpleNamespace(movie_number=movie_number, source_id="1", source_url="u"),
        {"plugin_id": plugin_id, "display_name": plugin_id},
        set(),
    )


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
