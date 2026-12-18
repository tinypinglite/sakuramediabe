"""解析并下载随镜像内置的官方插件包。

版本不写死：仓库里只维护内置 ``plugin_id`` 清单，每次构建都从插件市场的 ``index.json``
读取各插件的 latest 正式版本；需要复现历史镜像或临时回滚某个插件时用
``--pin <plugin_id>=v<version>`` 固定。

官方插件源码主要维护在私有 monorepo；开源插件维护在公开 monorepo
``tinypinglite/sakuramedia-open-plugins``（tag 带 ``<plugin_id>-`` 前缀）。市场仓承载全部
元数据；闭源插件的 ZIP 也放在市场仓，开源插件的 ZIP 在各自源码仓，由市场元数据记录地址。
因此未 pin 的正式发版构建期只访问市场 ``index.json``；后端发测试版（``--include-prerelease``）
时向各插件发布仓查询全部非 draft Release（含测试版），对每个插件取版本号最高的就绪包；
显式 ``--pin`` 时直接访问指定 tag 的 Release。

两种模式：
- ``resolve``：只解析并打印本次将内置的版本与资产地址，供发版前人工核查（开发态预检）；
- ``fetch``：镜像构建期下载 ZIP、校验 manifest 与 sha256，产出宿主安装索引。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GITHUB_API_ROOT = "https://api.github.com"
MARKET_REPO = "tinypinglite/sakuramedia-plugin-market"
MARKET_INDEX_URL = "https://tinypinglite.github.io/sakuramedia-plugin-market/index.json"
MIN_SUPPORTED_HOST_API_VERSION = 18
SUPPORTED_HOST_API_VERSION = 20
HTTP_TIMEOUT_SECONDS = 60.0
_RELEASES_PER_PAGE = 100
_MAX_RELEASE_PAGES = 10
# index.latest.version 是纯版本号；市场仓的 Release tag 是 <plugin_id>-v<version>。
_TAG_PATTERN = re.compile(r"^v(?P<version>[0-9][0-9A-Za-z.+-]*)$")
_VERSION_PATTERN = re.compile(r"^[0-9][0-9A-Za-z.+-]*$")
_MARKET_TAG_PATTERN = re.compile(
    r"^(?P<plugin_id>[a-z][a-z0-9_]*)-v(?P<version>[0-9][0-9A-Za-z.+-]*)$"
)
_PLAIN_TAG_PATTERN = re.compile(r"^v(?P<version>[0-9][0-9A-Za-z.+-]*)$")
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_PRERELEASE_STAGE_ORDER = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "rc": 2,
    "c": 2,
    "pre": 2,
    "preview": 2,
}
_SEMVER_KEY_PATTERN = re.compile(
    r"^(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-.]?(?P<pre_type>alpha|beta|preview|pre|rc|a|b|c)[-.]?(?P<pre_num>\d+))?$",
    re.IGNORECASE,
)
MANIFEST_FILENAME = "manifest.json"
PACKAGE_INIT_FILENAME = "__init__.py"
OFFICIAL_PLUGINS_INDEX_NAME = "official-plugins.json"
BUILD_INFO_NAME = "BUILD-INFO.json"


@dataclass(frozen=True)
class BundledPluginSpec:
    """一个内置插件：版本从插件市场 index 解析；个别插件从源码仓解析 pin。"""

    plugin_id: str
    # 源码发布仓（owner/name）。None 表示 pin 走市场仓。
    release_repo: str | None = None
    # 该仓的 tag 是否带 <plugin_id>- 前缀：市场仓和公开 monorepo 带，
    # 单插件仓不带。None 时按是否有 release_repo 推导。
    prefixed_tags: bool | None = None

    @property
    def uses_prefixed_tags(self) -> bool:
        if self.prefixed_tags is not None:
            return self.prefixed_tags
        return self.release_repo is None


@dataclass(frozen=True)
class ResolvedPlugin:
    """解析结果：本次构建将内置的具体版本与资产地址。"""

    plugin_id: str
    repo: str
    tag: str
    version: str
    asset_name: str
    asset_url: str
    checksum_url: str | None
    # index.latest.sha256；市场仓的 Release 路径则用 checksum_url 下载 .sha256。
    checksum_sha256: str | None = None


# Official plugins bundled into release images. Only list plugins whose latest
# market release targets a supported Host API version.
BUNDLED_PLUGINS: tuple[BundledPluginSpec, ...] = (
    # 元数据源的顺序即首次启动的默认调用顺序：
    # R18.dev → JavBus → JavLibrary → DMM / FANZA → MGStage → AVMOO → JAV321 → FC2 → FC2CMADB → FC2DB。
    BundledPluginSpec(
        "sakuramedia_r18dev_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_javbus_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_javlibrary_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_dmm_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_mgstage_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_avmoo_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_jav321_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_fc2_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_fc2cmadb_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_fc2db_metadata",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_local_provider",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_115_provider",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec(
        "sakuramedia_guangyapan_provider",
        release_repo="tinypinglite/sakuramedia-open-plugins",
        prefixed_tags=True,
    ),
    BundledPluginSpec("sakuramedia_javdb_ranking"),
    BundledPluginSpec("sakuramedia_more_rank_movies"),
)


class BundledPluginError(RuntimeError):
    """解析或下载内置插件失败；消息带 plugin_id，便于定位是哪一条出问题。"""


HttpGet = Callable[[str], bytes]


def _request_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sakuramediabe-bundled-plugins",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def build_http_get(token: str | None) -> HttpGet:
    """构造真实 HTTP 取回函数；测试用假函数替换即可离线单测。"""

    def http_get(url: str) -> bytes:
        request = urllib.request.Request(url, headers=_request_headers(token))
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise BundledPluginError(
                f"http_error: status={exc.code} url={url}"
            ) from exc
        except urllib.error.URLError as exc:
            raise BundledPluginError(
                f"network_error: url={url} reason={exc.reason}"
            ) from exc

    return http_get


def _load_json(payload: bytes, *, url: str) -> dict[str, Any]:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundledPluginError(f"response_invalid_json: url={url}") from exc
    if not isinstance(value, dict):
        raise BundledPluginError(f"response_invalid_json: url={url} expected object")
    return value


def _load_json_list(payload: bytes, *, url: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundledPluginError(f"response_invalid_json: url={url}") from exc
    if not isinstance(value, list):
        raise BundledPluginError(f"response_invalid_json: url={url} expected array")
    return [item for item in value if isinstance(item, dict)]


def _version_sort_key(version: str) -> tuple[tuple[int, ...], int, int, int] | None:
    """按 PEP 440 语义生成版本比较键（纯标准库实现，供精简 Docker stage 使用）。

    顺序满足 ``0.1.0-beta.2 < 0.1.0-beta.10 < 0.1.0 < 0.1.1-beta.1``。
    """
    match = _SEMVER_KEY_PATTERN.fullmatch(version.strip())
    if match is None:
        return None
    release = tuple(int(part) for part in match.group("release").split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    pre_type = match.group("pre_type")
    if pre_type is None:
        return (release, 1, 0, 0)
    return (
        release,
        0,
        _PRERELEASE_STAGE_ORDER[pre_type.lower()],
        int(match.group("pre_num")),
    )


def _asset_urls(payload: dict[str, Any], *, plugin_id: str) -> dict[str, str]:
    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise BundledPluginError(f"release_invalid: plugin_id={plugin_id} missing assets")
    urls: dict[str, str] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if isinstance(name, str) and isinstance(url, str):
            urls[name] = url
    return urls


def _release_api_url(spec: BundledPluginSpec, pinned_tag: str) -> str:
    """按发布仓决定 tag 形态：带前缀用 <plugin_id>-v<version>，否则用 v<version>。"""
    repo = spec.release_repo or MARKET_REPO
    tag = f"{spec.plugin_id}-{pinned_tag}" if spec.uses_prefixed_tags else pinned_tag
    return f"{GITHUB_API_ROOT}/repos/{repo}/releases/tags/{tag}"


def _parse_release(
    spec: BundledPluginSpec,
    payload: dict[str, Any],
    *,
    pinned: bool,
) -> ResolvedPlugin:
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise BundledPluginError(
            f"release_invalid: plugin_id={spec.plugin_id} missing tag_name"
        )
    if payload.get("draft"):
        raise BundledPluginError(
            f"release_invalid: plugin_id={spec.plugin_id} tag={tag} draft=true"
        )
    if spec.uses_prefixed_tags:
        match = _MARKET_TAG_PATTERN.match(tag)
        expected = "<plugin_id>-v<version>"
    else:
        match = _PLAIN_TAG_PATTERN.match(tag)
        expected = "v<version>"
    if match is None or (
        spec.uses_prefixed_tags and match.group("plugin_id") != spec.plugin_id
    ):
        raise BundledPluginError(
            f"release_invalid: plugin_id={spec.plugin_id} tag={tag} "
            f"expected {expected}"
        )
    # 自动挑选只认正式版；显式 pin 到的 tag 允许是预发布，便于临时排查。
    if payload.get("prerelease") and not pinned:
        raise BundledPluginError(
            f"release_invalid: plugin_id={spec.plugin_id} tag={tag} prerelease=true"
        )
    version = match.group("version")
    asset_name = f"{spec.plugin_id}-{version}.zip"
    urls = _asset_urls(payload, plugin_id=spec.plugin_id)
    asset_url = urls.get(asset_name)
    if asset_url is None:
        raise BundledPluginError(
            f"release_asset_missing: plugin_id={spec.plugin_id} tag={tag} "
            f"expected={asset_name} available={sorted(urls)}"
        )
    if not asset_url.startswith("https://"):
        raise BundledPluginError(
            f"release_asset_invalid: plugin_id={spec.plugin_id} url={asset_url}"
        )
    return ResolvedPlugin(
        plugin_id=spec.plugin_id,
        repo=spec.release_repo or MARKET_REPO,
        tag=tag,
        version=version,
        asset_name=asset_name,
        asset_url=asset_url,
        checksum_url=urls.get(f"{asset_name}.sha256"),
    )


def _market_index_entries(
    payload: dict[str, Any], *, url: str
) -> dict[str, dict[str, Any]]:
    """把市场 index.json 解析成 plugin_id -> entry，保留重复/结构校验。"""
    schema_version = payload.get("schema_version")
    if schema_version != 1:
        raise BundledPluginError(
            f"market_index_invalid: url={url} schema_version={schema_version}"
        )
    raw_plugins = payload.get("plugins")
    if not isinstance(raw_plugins, list):
        raise BundledPluginError(f"market_index_invalid: url={url} plugins")
    entries: dict[str, dict[str, Any]] = {}
    for item in raw_plugins:
        if not isinstance(item, dict):
            continue
        plugin_id = item.get("plugin_id")
        if not isinstance(plugin_id, str) or not plugin_id:
            continue
        if plugin_id in entries:
            raise BundledPluginError(
                f"market_index_invalid: url={url} duplicate plugin_id={plugin_id}"
            )
        entries[plugin_id] = item
    return entries


def _parse_market_latest(
    spec: BundledPluginSpec,
    entry: dict[str, Any],
) -> ResolvedPlugin:
    """把市场 index 的 latest 条目转换为构建期解析结果。"""
    latest = entry.get("latest")
    if not isinstance(latest, dict):
        raise BundledPluginError(
            f"market_index_invalid: plugin_id={spec.plugin_id} latest"
        )
    version = latest.get("version")
    host_api_version = latest.get("host_api_version")
    download_url = latest.get("download_url")
    sha256 = latest.get("sha256")

    if not isinstance(version, str) or _VERSION_PATTERN.match(version) is None:
        raise BundledPluginError(
            f"market_index_invalid: plugin_id={spec.plugin_id} version={version!r}"
        )
    if (
        not isinstance(host_api_version, int)
        or isinstance(host_api_version, bool)
        or not (
            MIN_SUPPORTED_HOST_API_VERSION
            <= host_api_version
            <= SUPPORTED_HOST_API_VERSION
        )
    ):
        raise BundledPluginError(
            "market_index_incompatible: "
            f"plugin_id={spec.plugin_id} host_api_version={host_api_version} "
            f"expected=[{MIN_SUPPORTED_HOST_API_VERSION},{SUPPORTED_HOST_API_VERSION}]"
        )
    if not isinstance(download_url, str) or not download_url.startswith("https://"):
        raise BundledPluginError(
            f"market_index_invalid: plugin_id={spec.plugin_id} download_url"
        )
    if not isinstance(sha256, str) or _SHA256_PATTERN.match(sha256) is None:
        raise BundledPluginError(
            f"market_index_invalid: plugin_id={spec.plugin_id} sha256"
        )

    repo = spec.release_repo or MARKET_REPO
    entry_repo = entry.get("repo")
    if spec.release_repo and entry_repo not in (None, spec.release_repo):
        raise BundledPluginError(
            "market_index_repo_mismatch: "
            f"plugin_id={spec.plugin_id} index={entry_repo} "
            f"expected={spec.release_repo}"
        )
    return ResolvedPlugin(
        plugin_id=spec.plugin_id,
        repo=repo,
        tag=(
            f"{spec.plugin_id}-v{version}"
            if spec.uses_prefixed_tags
            else f"v{version}"
        ),
        version=version,
        asset_name=f"{spec.plugin_id}-{version}.zip",
        asset_url=download_url,
        checksum_url=None,
        checksum_sha256=sha256.lower(),
    )


def _pinned_candidates(spec: BundledPluginSpec) -> list[BundledPluginSpec]:
    """pin 的尝试顺序：声明仓的前缀 tag → 同一仓的历史 plain tag → 市场仓。"""
    candidates = [spec, BundledPluginSpec(spec.plugin_id)]
    if spec.uses_prefixed_tags and spec.release_repo:
        # 仓库迁移前打的是 v<version>，迁移后这些 tag 仍留在同一个仓里。
        candidates.insert(1, replace(spec, prefixed_tags=False))
    seen: set[tuple[str | None, bool]] = set()
    unique: list[BundledPluginSpec] = []
    for candidate in candidates:
        key = (candidate.release_repo, candidate.uses_prefixed_tags)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _resolve_pinned(
    spec: BundledPluginSpec,
    pinned_tag: str,
    *,
    http_get: HttpGet,
) -> ResolvedPlugin:
    error: BundledPluginError | None = None
    for candidate in _pinned_candidates(spec):
        url = _release_api_url(candidate, pinned_tag)
        try:
            payload = _load_json(http_get(url), url=url)
        except BundledPluginError as exc:
            if "status=404" not in str(exc):
                raise
            error = exc
            continue
        return _parse_release(candidate, payload, pinned=True)
    assert error is not None
    raise error


def parse_pins(values: list[str]) -> dict[str, str]:
    """把 ``sakuramedia_x=v0.2.6`` 解析成 {plugin_id: tag}。"""
    pins: dict[str, str] = {}
    known = {spec.plugin_id for spec in BUNDLED_PLUGINS}
    for value in values:
        plugin_id, separator, tag = value.partition("=")
        plugin_id = plugin_id.strip()
        tag = tag.strip()
        if not separator or not plugin_id or not tag:
            raise BundledPluginError(f"invalid_pin: {value} expected <plugin_id>=v<version>")
        if plugin_id not in known:
            raise BundledPluginError(f"invalid_pin: unknown plugin_id={plugin_id}")
        if _TAG_PATTERN.match(tag) is None:
            raise BundledPluginError(f"invalid_pin: {value} expected tag v<version>")
        pins[plugin_id] = tag
    return pins


def _fetch_repo_releases(
    repo: str,
    *,
    http_get: HttpGet,
    cache: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """分页拉取并缓存仓库 Release 列表，避免同仓多插件重复调用 GitHub API。"""
    cached = cache.get(repo)
    if cached is not None:
        return cached
    releases: list[dict[str, Any]] = []
    for page in range(1, _MAX_RELEASE_PAGES + 1):
        url = (
            f"{GITHUB_API_ROOT}/repos/{repo}/releases"
            f"?per_page={_RELEASES_PER_PAGE}&page={page}"
        )
        page_items = _load_json_list(http_get(url), url=url)
        releases.extend(page_items)
        if len(page_items) < _RELEASES_PER_PAGE:
            break
    cache[repo] = releases
    return releases


def _try_parse_release_candidate(
    spec: BundledPluginSpec,
    payload: dict[str, Any],
) -> tuple[tuple[tuple[int, ...], int, int, int], ResolvedPlugin] | None:
    """尝试把单条 GitHub Release 解析为当前插件候选；不匹配或附件未就绪时返回 None。"""
    if payload.get("draft"):
        return None
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag:
        return None
    if spec.uses_prefixed_tags:
        match = _MARKET_TAG_PATTERN.match(tag)
        if match is None or match.group("plugin_id") != spec.plugin_id:
            return None
    else:
        match = _PLAIN_TAG_PATTERN.match(tag)
        if match is None:
            return None
    version = match.group("version")
    version_key = _version_sort_key(version)
    if version_key is None:
        return None
    asset_name = f"{spec.plugin_id}-{version}.zip"
    urls = _asset_urls(payload, plugin_id=spec.plugin_id)
    asset_url = urls.get(asset_name)
    if asset_url is None or not asset_url.startswith("https://"):
        return None
    return (
        version_key,
        ResolvedPlugin(
            plugin_id=spec.plugin_id,
            repo=spec.release_repo or MARKET_REPO,
            tag=tag,
            version=version,
            asset_name=asset_name,
            asset_url=asset_url,
            checksum_url=urls.get(f"{asset_name}.sha256"),
        ),
    )


def _release_search_candidates(spec: BundledPluginSpec) -> list[BundledPluginSpec]:
    """查询 Release 的候选仓：先查声明仓；已迁移的开源插件同时兼容市场仓历史正式版。"""
    if spec.release_repo is None or spec.release_repo == MARKET_REPO:
        return [spec]
    return [spec, BundledPluginSpec(spec.plugin_id)]


def _resolve_latest_with_prerelease(
    spec: BundledPluginSpec,
    *,
    http_get: HttpGet,
    release_cache: dict[str, list[dict[str, Any]]],
) -> ResolvedPlugin:
    """在正式版与测试版中挑选版本号最高的就绪 Release。"""
    primary_repo = spec.release_repo or MARKET_REPO
    best_key: tuple[tuple[tuple[int, ...], int, int, int], int] | None = None
    best_plugin: ResolvedPlugin | None = None
    searched_repos: list[str] = []
    for candidate_spec in _release_search_candidates(spec):
        repo = candidate_spec.release_repo or MARKET_REPO
        searched_repos.append(repo)
        is_primary = 1 if repo == primary_repo else 0
        for release in _fetch_repo_releases(
            repo, http_get=http_get, cache=release_cache
        ):
            parsed = _try_parse_release_candidate(candidate_spec, release)
            if parsed is None:
                continue
            version_key, resolved = parsed
            sort_key = (version_key, is_primary)
            if best_key is None or sort_key > best_key:
                best_key = sort_key
                best_plugin = resolved
    if best_plugin is None:
        raise BundledPluginError(
            "release_not_found: "
            f"plugin_id={spec.plugin_id} repos={','.join(searched_repos)}"
        )
    return best_plugin


def resolve_plugins(
    *,
    http_get: HttpGet,
    pins: dict[str, str] | None = None,
    include_prerelease: bool = False,
) -> list[ResolvedPlugin]:
    """按插件清单顺序解析全部插件的目标版本。

    - 显式 ``pins`` 优先级最高，直接走对应发布仓的 Release tag；
    - ``include_prerelease=True``（后端测试版发版）时向各插件发布仓拉取全部非 draft
      Release（含测试版），在正式版与测试版中取版本号最高的就绪包；
    - 默认（后端正式版发版）统一从市场 index 读取 latest 正式版，index 只请求一次。
    """
    pins = pins or {}
    latest_entries: dict[str, dict[str, Any]] | None = None
    release_cache: dict[str, list[dict[str, Any]]] = {}
    resolved: list[ResolvedPlugin] = []
    for spec in BUNDLED_PLUGINS:
        pinned_tag = pins.get(spec.plugin_id)
        if pinned_tag is not None:
            resolved.append(_resolve_pinned(spec, pinned_tag, http_get=http_get))
            continue
        if include_prerelease:
            resolved.append(
                _resolve_latest_with_prerelease(
                    spec, http_get=http_get, release_cache=release_cache
                )
            )
            continue
        if latest_entries is None:
            latest_entries = _market_index_entries(
                _load_json(http_get(MARKET_INDEX_URL), url=MARKET_INDEX_URL),
                url=MARKET_INDEX_URL,
            )
        entry = latest_entries.get(spec.plugin_id)
        if entry is None:
            raise BundledPluginError(
                "market_index_missing_plugin: "
                f"plugin_id={spec.plugin_id} url={MARKET_INDEX_URL}"
            )
        resolved.append(_parse_market_latest(spec, entry))
    return resolved


def _read_manifest_from_archive(payload: bytes, *, url: str) -> dict[str, Any]:
    """从插件 ZIP 根部读 manifest，并要求包根带 __init__.py。"""
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = archive.namelist()
            raw = archive.read(MANIFEST_FILENAME)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise BundledPluginError(
            f"archive_invalid: url={url} expected root {MANIFEST_FILENAME}"
        ) from exc
    if PACKAGE_INIT_FILENAME not in names:
        raise BundledPluginError(
            f"archive_invalid: url={url} missing root {PACKAGE_INIT_FILENAME}"
        )
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundledPluginError(f"archive_invalid: url={url} manifest not json") from exc
    if not isinstance(manifest, dict):
        raise BundledPluginError(
            f"archive_invalid: url={url} manifest must be an object"
        )
    return manifest


def _parse_published_sha256(payload: bytes, *, url: str) -> str:
    """解析 ``sha256sum`` 输出（``<hex>  <filename>``）。"""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BundledPluginError(f"checksum_invalid: url={url}") from exc
    for line in text.splitlines():
        fields = line.split()
        if not fields:
            continue
        digest = fields[0]
        if _SHA256_PATTERN.match(digest) is None:
            raise BundledPluginError(f"checksum_invalid: url={url} value={digest}")
        return digest.lower()
    raise BundledPluginError(f"checksum_invalid: url={url} empty")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _reset_output_dir(output_dir: Path) -> None:
    """清掉上一次构建的同名产物，避免残留 ZIP 混入镜像。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in (
        output_dir / OFFICIAL_PLUGINS_INDEX_NAME,
        output_dir / BUILD_INFO_NAME,
        *output_dir.glob("*.zip"),
    ):
        stale.unlink(missing_ok=True)


def fetch_plugins(
    *,
    output_dir: Path,
    http_get: HttpGet,
    pins: dict[str, str] | None = None,
    include_prerelease: bool = False,
) -> tuple[list[ResolvedPlugin], Path, Path]:
    """下载并校验全部内置插件，产出安装索引与构建信息。"""
    resolved = resolve_plugins(
        http_get=http_get,
        pins=pins,
        include_prerelease=include_prerelease,
    )
    output_dir = Path(output_dir)
    _reset_output_dir(output_dir)
    index_plugins: list[dict[str, str]] = []
    build_info_plugins: list[dict[str, str]] = []
    for item in resolved:
        payload = http_get(item.asset_url)
        manifest = _read_manifest_from_archive(payload, url=item.asset_url)
        if manifest.get("plugin_id") != item.plugin_id:
            raise BundledPluginError(
                "archive_manifest_mismatch: "
                f"plugin_id={item.plugin_id} manifest={manifest.get('plugin_id')}"
            )
        if str(manifest.get("version")) != item.version:
            raise BundledPluginError(
                "archive_manifest_mismatch: "
                f"plugin_id={item.plugin_id} tag={item.tag} "
                f"manifest={manifest.get('version')}"
            )
        host_api_version = manifest.get("host_api_version")
        if host_api_version is not None and (
            not isinstance(host_api_version, int)
            or isinstance(host_api_version, bool)
            or not (
                MIN_SUPPORTED_HOST_API_VERSION
                <= host_api_version
                <= SUPPORTED_HOST_API_VERSION
            )
        ):
            raise BundledPluginError(
                "archive_manifest_incompatible: "
                f"plugin_id={item.plugin_id} tag={item.tag} "
                f"host_api_version={host_api_version} "
                f"expected=[{MIN_SUPPORTED_HOST_API_VERSION},{SUPPORTED_HOST_API_VERSION}]"
            )
        digest = hashlib.sha256(payload).hexdigest()
        if item.checksum_sha256 is not None:
            # 市场 index 直接带 sha256，不需要额外下载 .sha256 资产。
            if item.checksum_sha256 != digest:
                raise BundledPluginError(
                    "archive_checksum_mismatch: "
                    f"plugin_id={item.plugin_id} market={item.checksum_sha256} "
                    f"actual={digest}"
                )
        elif item.checksum_url is not None:
            # provider 发布了 sha256 资产时交叉比对，防止下载链路损坏而 manifest 仍可读。
            published = _parse_published_sha256(
                http_get(item.checksum_url), url=item.checksum_url
            )
            if published != digest:
                raise BundledPluginError(
                    "archive_checksum_mismatch: "
                    f"plugin_id={item.plugin_id} published={published} actual={digest}"
                )
        (output_dir / item.asset_name).write_bytes(payload)
        index_plugins.append(
            {
                "plugin_id": item.plugin_id,
                "filename": item.asset_name,
                "version": item.version,
                "sha256": digest,
            }
        )
        build_info_plugins.append(
            {
                "plugin_id": item.plugin_id,
                "repo": item.repo,
                "tag": item.tag,
                "version": item.version,
                "filename": item.asset_name,
                "sha256": digest,
            }
        )

    index_path = output_dir / OFFICIAL_PLUGINS_INDEX_NAME
    _write_json(index_path, {"version": 1, "plugins": index_plugins})
    build_info_path = output_dir / BUILD_INFO_NAME
    _write_json(
        build_info_path,
        {
            "version": 1,
            "resolved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "plugins": build_info_plugins,
        },
    )
    return resolved, index_path, build_info_path


def _format_resolved(item: ResolvedPlugin) -> str:
    checksum = item.checksum_sha256 or item.checksum_url or "-"
    return (
        f"plugin_id={item.plugin_id} tag={item.tag} version={item.version} "
        f"asset={item.asset_url} checksum={checksum}"
    )


def _format_fetched(item: ResolvedPlugin, *, output_dir: Path) -> str:
    return (
        f"plugin_id={item.plugin_id} tag={item.tag} version={item.version} "
        f"file={output_dir / item.asset_name}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resolve and fetch the official plugin releases bundled into the image."
    )
    parser.add_argument(
        "--mode",
        choices=("resolve", "fetch"),
        default="resolve",
        help="resolve: print resolved versions; fetch: download and verify archives.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("bundled"),
        help="Output directory for --mode fetch (default: ./bundled).",
    )
    parser.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="PLUGIN_ID=vVERSION",
        help="Pin one plugin to an explicit release tag; repeatable.",
    )
    parser.add_argument(
        "--include-prerelease",
        action="store_true",
        help="Resolve highest version across stable and prerelease GitHub Releases.",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN") or None,
        help="GitHub token for API requests; defaults to $GITHUB_TOKEN.",
    )
    args = parser.parse_args(argv)

    http_get = build_http_get(args.token)
    try:
        pins = parse_pins(args.pin)
        if args.mode == "resolve":
            resolved = resolve_plugins(
                http_get=http_get,
                pins=pins,
                include_prerelease=args.include_prerelease,
            )
            for item in resolved:
                print(_format_resolved(item))
            return 0
        resolved, index_path, build_info_path = fetch_plugins(
            output_dir=args.output,
            http_get=http_get,
            pins=pins,
            include_prerelease=args.include_prerelease,
        )
    except BundledPluginError as exc:
        print(f"bundled plugins error: {exc}", file=sys.stderr)
        return 1

    for item in resolved:
        print(_format_fetched(item, output_dir=args.output))
    print(f"index={index_path} build_info={build_info_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
