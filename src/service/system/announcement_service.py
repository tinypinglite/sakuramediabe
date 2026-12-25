from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from loguru import logger
from packaging.version import InvalidVersion, Version
from pydantic import ValidationError

from src.config.config import settings
from src.plugins.manifest import MANIFEST_FILENAME, load_manifest_from_file
from src.schema.system.announcements import (
    AnnouncementComponent,
    StatusAnnouncementResource,
    StatusAnnouncementsResource,
)


def _load_enabled_plugin_versions() -> dict[str, str]:
    """读取当前已启用且目录有效的插件版本号，供插件公告在服务端过滤。"""
    plugins_cfg = settings.plugins
    if not plugins_cfg.enabled:
        return {}
    root_dir = Path(plugins_cfg.root_dir).expanduser()
    if not root_dir.is_dir():
        return {}

    versions: dict[str, str] = {}
    for plugin_id in plugins_cfg.enabled:
        plugin_dir = root_dir / plugin_id
        if not (plugin_dir / MANIFEST_FILENAME).is_file():
            continue
        try:
            manifest = load_manifest_from_file(plugin_dir)
        except ValueError as exc:
            logger.warning(
                "Skipping plugin announcement version check plugin_id={} error={}",
                plugin_id,
                exc,
            )
            continue
        if manifest.plugin_id != plugin_id:
            logger.warning(
                "Skipping plugin announcement version check dir={} manifest_plugin_id={}",
                plugin_id,
                manifest.plugin_id,
            )
            continue
        versions[plugin_id] = manifest.version
    return versions


class AnnouncementService:
    DEFAULT_FEED_URL = (
        "https://tinypinglite.github.io/sakuramedia/announcements.json"
    )
    FEED_URL_ENV_KEY = "SAKURAMEDIA_ANNOUNCEMENTS_URL"
    ENABLED_ENV_KEY = "SAKURAMEDIA_ANNOUNCEMENTS_ENABLED"
    SUPPORTED_SCHEMA_VERSION = 1
    CACHE_TTL = timedelta(minutes=30)
    RETRY_DELAY = timedelta(minutes=5)
    REQUEST_TIMEOUT_SECONDS = 10.0

    def __init__(
        self,
        *,
        client_factory: Callable[[], httpx.Client] | None = None,
        clock: Callable[[], datetime] | None = None,
        plugin_versions_provider: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._client_factory = client_factory or self._default_client
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._plugin_versions_provider = (
            plugin_versions_provider or _load_enabled_plugin_versions
        )
        self._lock = threading.Lock()
        self._cached_items: list[StatusAnnouncementResource] | None = None
        self._cache_expires_at: datetime | None = None
        self._next_attempt_at: datetime | None = None
        self._etag: str | None = None

    def _default_client(self) -> httpx.Client:
        return httpx.Client(
            timeout=self.REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
        )

    @property
    def feed_url(self) -> str:
        return (
            os.getenv(self.FEED_URL_ENV_KEY, "").strip()
            or self.DEFAULT_FEED_URL
        )

    def is_enabled(self) -> bool:
        return (
            os.getenv(self.ENABLED_ENV_KEY, "").strip().lower()
            not in {"false", "0", "no", "off"}
        )

    def get_active(self) -> StatusAnnouncementsResource:
        if not self.is_enabled():
            return StatusAnnouncementsResource()

        now = self._now()
        self._refresh_if_needed(now)
        active_items = [
            item
            for item in (self._cached_items or [])
            if item.published_at <= now
            and (item.expires_at is None or item.expires_at > now)
        ]
        # 仅当存在插件公告时才读取已启用插件版本；插件升级或禁用后下一次请求即可生效。
        if any(
            item.component == AnnouncementComponent.PLUGIN for item in active_items
        ):
            plugin_versions = self._plugin_versions_provider()
            items = [
                item
                for item in active_items
                if item.component != AnnouncementComponent.PLUGIN
                or self._matches_plugin(item, plugin_versions)
            ]
        else:
            items = active_items
        items.sort(key=lambda item: item.published_at, reverse=True)
        return StatusAnnouncementsResource(items=items)

    @staticmethod
    def _matches_plugin(
        item: StatusAnnouncementResource,
        plugin_versions: Mapping[str, str],
    ) -> bool:
        if item.plugin_id is None:
            return False
        installed_raw = plugin_versions.get(item.plugin_id)
        if installed_raw is None:
            return False
        if (
            item.affected_from_version is None
            and item.resolved_in_version is None
        ):
            return True
        try:
            installed_version = Version(installed_raw)
        except InvalidVersion:
            # 插件已启用但本地版本号无法解析时宁可多显示，避免漏掉重要修复提醒。
            logger.warning(
                "Unable to parse installed plugin version plugin_id={} version={}",
                item.plugin_id,
                installed_raw,
            )
            return True
        if (
            item.affected_from_version is not None
            and installed_version < Version(item.affected_from_version)
        ):
            return False
        return (
            item.resolved_in_version is None
            or installed_version < Version(item.resolved_in_version)
        )

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _refresh_if_needed(self, now: datetime) -> None:
        if (
            self._cached_items is not None
            and self._cache_expires_at is not None
            and now < self._cache_expires_at
        ):
            return
        if self._next_attempt_at is not None and now < self._next_attempt_at:
            return

        if not self._lock.acquire(blocking=False):
            # 另一个请求已在刷新时直接读旧缓存，避免单账号场景下把请求线程
            # 卡在最长 10 秒的网络等待上。
            return
        try:
            if (
                self._cached_items is not None
                and self._cache_expires_at is not None
                and now < self._cache_expires_at
            ):
                return
            if self._next_attempt_at is not None and now < self._next_attempt_at:
                return
            self._refresh(now)
        finally:
            self._lock.release()

    def _refresh(self, now: datetime) -> None:
        feed_url = self.feed_url
        headers = {"Accept": "application/json"}
        if self._etag:
            headers["If-None-Match"] = self._etag

        try:
            with self._client_factory() as client:
                response = client.get(feed_url, headers=headers)
            if response.status_code == 304:
                if self._cached_items is not None:
                    self._cache_expires_at = now + self.CACHE_TTL
                    self._next_attempt_at = None
                    return
                raise ValueError("received 304 without a cached feed")
            response.raise_for_status()
            items = self._parse_feed(response.json())
        except (
            httpx.HTTPError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            self._next_attempt_at = now + self.RETRY_DELAY
            logger.warning(
                "Announcement feed refresh failed url={} error={}",
                feed_url,
                exc,
            )
            return

        self._cached_items = items
        self._cache_expires_at = now + self.CACHE_TTL
        self._next_attempt_at = None
        self._etag = response.headers.get("ETag")

    def _parse_feed(self, payload: Any) -> list[StatusAnnouncementResource]:
        if not isinstance(payload, dict):
            raise TypeError("announcement feed root must be an object")
        if payload.get("schema_version") != self.SUPPORTED_SCHEMA_VERSION:
            raise ValueError("unsupported announcement feed schema")
        raw_items = payload.get("announcements")
        if not isinstance(raw_items, list):
            raise TypeError("announcement feed items must be a list")

        items: list[StatusAnnouncementResource] = []
        seen_ids: set[str] = set()
        for raw_item in raw_items:
            try:
                item = StatusAnnouncementResource.model_validate(raw_item)
            except ValidationError as exc:
                logger.warning("Skipping invalid announcement entry: {}", exc)
                continue
            if item.id in seen_ids:
                logger.warning("Skipping duplicate announcement id={}", item.id)
                continue
            seen_ids.add(item.id)
            items.append(item)
        return items


announcement_service = AnnouncementService()
