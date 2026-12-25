import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.config.config import Plugins, settings
from src.service.system.announcement_service import AnnouncementService

FEED_URL = "https://example.test/announcements.json"
NOW = datetime(2026, 11, 12, 8, 0, tzinfo=timezone.utc)


def _item(
    item_id: str,
    *,
    level: str = "info",
    published_at: datetime = NOW - timedelta(minutes=5),
    expires_at: datetime | None = None,
    component: str = "all",
    plugin_id: str | None = None,
    affected_from_version: str | None = None,
    resolved_in_version: str | None = None,
    link: str | None = None,
) -> dict:
    payload = {
        "id": item_id,
        "level": level,
        "title_i18n": {"zh-CN": "标题", "en": "Title"},
        "body_i18n": {"zh-CN": "正文", "en": "Body"},
        "published_at": published_at.isoformat(),
        "expires_at": expires_at.isoformat() if expires_at else None,
        "component": component,
        "link": link,
    }
    if plugin_id is not None:
        payload["plugin_id"] = plugin_id
    if affected_from_version is not None:
        payload["affected_from_version"] = affected_from_version
    if resolved_in_version is not None:
        payload["resolved_in_version"] = resolved_in_version
    return payload


def _feed(*items: dict) -> dict:
    return {
        "schema_version": 1,
        "updated_at": NOW.isoformat(),
        "announcements": list(items),
    }


class _Clock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _service(
    handler,
    clock: _Clock | None = None,
    *,
    plugin_versions_provider=None,
) -> AnnouncementService:
    return AnnouncementService(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(handler),
        ),
        clock=clock or _Clock(),
        plugin_versions_provider=plugin_versions_provider,
    )


@pytest.fixture(autouse=True)
def _feed_url(monkeypatch):
    monkeypatch.setenv(AnnouncementService.FEED_URL_ENV_KEY, FEED_URL)
    monkeypatch.delenv(AnnouncementService.ENABLED_ENV_KEY, raising=False)


def test_returns_only_active_announcements_and_reuses_cache():
    calls = 0
    feed = _feed(
        _item("active"),
        _item(
            "expired",
            published_at=NOW - timedelta(hours=2),
            expires_at=NOW - timedelta(minutes=1),
        ),
        _item("future", published_at=NOW + timedelta(minutes=1)),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=feed)

    service = _service(handler)

    assert [item.id for item in service.get_active().items] == ["active"]
    assert [item.id for item in service.get_active().items] == ["active"]
    assert calls == 1


def test_invalid_and_duplicate_entries_are_skipped():
    invalid_i18n = _item("invalid-i18n")
    invalid_i18n["title_i18n"] = {"zh-CN": "只有中文"}
    invalid_link = _item("invalid-link", link="http://example.test/notice")
    invalid_host = _item("invalid-host", link="https://")
    feed = _feed(
        _item("valid"),
        invalid_i18n,
        invalid_link,
        invalid_host,
        _item("valid"),
    )

    service = _service(lambda request: httpx.Response(200, json=feed))

    assert [item.id for item in service.get_active().items] == ["valid"]


def test_etag_304_extends_cache():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json=_feed(_item("active")),
                headers={"ETag": '"v1"'},
            )
        return httpx.Response(304, headers={"ETag": '"v1"'})

    clock = _Clock()
    service = _service(handler, clock)

    assert len(service.get_active().items) == 1
    clock.value = NOW + timedelta(minutes=31)
    assert len(service.get_active().items) == 1

    assert len(calls) == 2
    assert calls[1].headers["If-None-Match"] == '"v1"'


def test_failure_keeps_stale_cache_and_retries_after_delay():
    clock = _Clock()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json=_feed(_item("stale")))
        return httpx.Response(500)

    service = _service(handler, clock)

    assert [item.id for item in service.get_active().items] == ["stale"]
    clock.value = NOW + timedelta(minutes=31)
    assert [item.id for item in service.get_active().items] == ["stale"]
    assert calls == 2

    clock.value = NOW + timedelta(minutes=36)
    assert [item.id for item in service.get_active().items] == ["stale"]
    assert calls == 3


def test_disabled_service_does_not_request_feed(monkeypatch):
    monkeypatch.setenv(AnnouncementService.ENABLED_ENV_KEY, "false")
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_feed(_item("active")))

    service = _service(handler)

    assert service.get_active().items == []
    assert called is False


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx.Response(200, json={**_feed(_item("active")), "schema_version": 2}),
        lambda: httpx.Response(500),
        lambda: httpx.Response(
            200, content=b"{not-json", headers={"Content-Type": "application/json"}
        ),
    ],
)
def test_invalid_or_failed_feed_returns_empty_without_raising(response_factory):
    service = _service(lambda _request: response_factory())

    assert service.get_active().items == []


def test_plugin_announcement_validation_skips_invalid_entries():
    feed = _feed(
        _item("missing-plugin-id", component="plugin", resolved_in_version="0.2.7"),
        _item(
            "bad-plugin-id",
            component="plugin",
            plugin_id="../guangyapan",
            resolved_in_version="0.2.7",
        ),
        _item(
            "plugin-id-on-all",
            component="all",
            plugin_id="sakuramedia_guangyapan_provider",
        ),
        _item(
            "plugin-id-on-backend",
            component="backend",
            plugin_id="sakuramedia_guangyapan_provider",
        ),
        _item(
            "invalid-version-bound",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            resolved_in_version="not-a-version",
        ),
        _item(
            "inverted-version-bounds",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            affected_from_version="0.2.7",
            resolved_in_version="0.2.7",
        ),
        _item(
            "valid-plugin",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            affected_from_version="0.2.0",
            resolved_in_version="0.2.7",
        ),
    )

    service = _service(
        lambda _request: httpx.Response(200, json=feed),
        plugin_versions_provider=lambda: {
            "sakuramedia_guangyapan_provider": "0.2.6",
        },
    )

    items = service.get_active().items
    assert [item.id for item in items] == ["valid-plugin"]
    assert items[0].component.value == "plugin"
    assert items[0].plugin_id == "sakuramedia_guangyapan_provider"


@pytest.mark.parametrize(
    ("installed_versions", "expected_ids"),
    [
        ({}, ["global"]),
        ({"sakuramedia_guangyapan_provider": "0.1.9"}, ["global", "all-versions", "upper-only"]),
        (
            {"sakuramedia_guangyapan_provider": "0.2.0"},
            ["global", "all-versions", "upper-only", "bounded"],
        ),
        (
            {"sakuramedia_guangyapan_provider": "0.2.7-beta.1"},
            ["global", "all-versions", "upper-only", "bounded"],
        ),
        ({"sakuramedia_guangyapan_provider": "0.2.7"}, ["global", "all-versions"]),
        ({"sakuramedia_guangyapan_provider": "0.3.0"}, ["global", "all-versions"]),
        (
            {"sakuramedia_guangyapan_provider": "dev-local"},
            ["global", "all-versions", "upper-only", "bounded"],
        ),
    ],
)
def test_plugin_announcements_filter_by_installed_plugin_version(
    installed_versions, expected_ids
):
    feed = _feed(
        _item("global", published_at=NOW - timedelta(minutes=1)),
        _item(
            "all-versions",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            published_at=NOW - timedelta(minutes=2),
        ),
        _item(
            "upper-only",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            resolved_in_version="v0.2.7",
            published_at=NOW - timedelta(minutes=3),
        ),
        _item(
            "bounded",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            affected_from_version="0.2.0",
            resolved_in_version="0.2.7",
            published_at=NOW - timedelta(minutes=4),
        ),
    )

    service = _service(
        lambda _request: httpx.Response(200, json=feed),
        plugin_versions_provider=lambda: installed_versions,
    )

    assert [item.id for item in service.get_active().items] == expected_ids


def test_plugin_version_provider_not_called_without_plugin_announcements():
    called = False

    def _provider():
        nonlocal called
        called = True
        return {}

    service = _service(
        lambda _request: httpx.Response(200, json=_feed(_item("global"))),
        plugin_versions_provider=_provider,
    )

    assert [item.id for item in service.get_active().items] == ["global"]
    assert called is False


def test_default_plugin_loader_reads_enabled_manifests_and_tracks_upgrades(
    tmp_path, monkeypatch
):
    def _write_manifest(dir_name: str, *, plugin_id: str, version: str) -> None:
        plugin_dir = tmp_path / dir_name
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "plugin_id": plugin_id,
                    "display_name": plugin_id,
                    "version": version,
                    "host_api_version": 20,
                }
            ),
            encoding="utf-8",
        )

    _write_manifest(
        "sakuramedia_guangyapan_provider",
        plugin_id="sakuramedia_guangyapan_provider",
        version="0.2.6",
    )
    _write_manifest(
        "sakuramedia_disabled_provider",
        plugin_id="sakuramedia_disabled_provider",
        version="0.1.0",
    )
    _write_manifest(
        "sakuramedia_mismatched_dir",
        plugin_id="sakuramedia_other_id",
        version="0.1.0",
    )
    broken_dir = tmp_path / "sakuramedia_broken_provider"
    broken_dir.mkdir()
    (broken_dir / "manifest.json").write_text("{broken", encoding="utf-8")

    monkeypatch.setattr(
        settings,
        "plugins",
        Plugins(
            root_dir=str(tmp_path),
            enabled=[
                "sakuramedia_guangyapan_provider",
                "sakuramedia_mismatched_dir",
                "sakuramedia_broken_provider",
                "sakuramedia_missing_provider",
            ],
        ),
    )

    feed_calls = 0
    feed = _feed(
        _item(
            "guangya-fix",
            level="warning",
            component="plugin",
            plugin_id="sakuramedia_guangyapan_provider",
            resolved_in_version="0.2.7",
        ),
        _item(
            "disabled-plugin-notice",
            component="plugin",
            plugin_id="sakuramedia_disabled_provider",
            resolved_in_version="0.2.0",
        ),
        _item(
            "mismatched-notice",
            component="plugin",
            plugin_id="sakuramedia_mismatched_dir",
        ),
        _item(
            "broken-notice",
            component="plugin",
            plugin_id="sakuramedia_broken_provider",
        ),
        _item(
            "missing-notice",
            component="plugin",
            plugin_id="sakuramedia_missing_provider",
        ),
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal feed_calls
        feed_calls += 1
        return httpx.Response(200, json=feed)

    service = _service(handler)

    assert [item.id for item in service.get_active().items] == ["guangya-fix"]

    # 升级插件后即使公告 feed 仍在缓存期内，下一次查询也会立刻过滤掉该公告。
    _write_manifest(
        "sakuramedia_guangyapan_provider",
        plugin_id="sakuramedia_guangyapan_provider",
        version="0.2.7",
    )
    assert service.get_active().items == []
    assert feed_calls == 1
