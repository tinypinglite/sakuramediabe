"""镜像内置官方插件的安装与升级：缺失时安装、镜像版本更高时升级、失败不阻断启动。

内置包由镜像构建期写入 ``/app/bundled-plugins``（``official-plugins.json`` + 各插件 ZIP）；
本地手动构建的镜像该目录为空，安装步骤自动跳过。规则固定为：

- 缺失时安装并启用；已安装时仅在镜像内版本更高时升级，保留 ``data/`` 与原有启停状态；
- 同版本或已安装版本更高时跳过，不降级、不覆盖用户本地更新的代码；
- 失败不阻断启动：单个插件失败只落盘记录，容器继续启动；
- 首次安装内置 R18.dev 时，将其置顶到 ``plugins.enabled`` 首位作为默认首选元数据源（升级/重启不改动用户顺序）；
- 首次安装内置 JavLibrary 时，把尚未绑定的互动数/评论来源默认绑定到它（已有绑定不覆盖）；
- 索引本身缺失/损坏属于镜像产物问题，由调用方决定如何提示。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packaging.version import Version

from src.config.config import Settings, settings, update_settings
from src.plugins.installer import compute_sha256
from src.plugins.manager import PluginManager
from src.plugins.manifest import PLUGIN_ID_PATTERN

BUNDLED_INDEX_NAME = "official-plugins.json"
BUNDLED_FAILURES_FILENAME = "bundled-plugin-failures.json"
DEFAULT_BUNDLE_DIR = Path("/app/bundled-plugins")
DEFAULT_PRIMARY_METADATA_SOURCE = "sakuramedia_r18dev_metadata"
DEFAULT_STATS_REVIEW_SOURCE = "sakuramedia_javlibrary_metadata"
_SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class BundledPluginError(RuntimeError):
    """内置插件索引缺失或损坏；区别于单个插件安装失败。"""


@dataclass(frozen=True)
class BundledPluginEntry:
    plugin_id: str
    filename: str
    version: str
    sha256: str


@dataclass(frozen=True)
class BundledInstallResult:
    index_available: bool
    installed: tuple[str, ...] = ()
    upgraded: tuple[str, ...] = ()
    skipped_existing: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.installed or self.upgraded)


def _failures_path(root_dir: Path) -> Path:
    return Path(root_dir) / ".runtime" / BUNDLED_FAILURES_FILENAME


def _write_failures(root_dir: Path, failures: dict[str, str]) -> None:
    """把安装失败落盘，供插件管理界面/排障直接读取；全部成功时清掉旧记录。"""

    path = _failures_path(root_dir)
    if not failures:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps(failures, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    temporary_path.replace(path)


def _parse_entry(item: Any, *, index_path: Path) -> BundledPluginEntry:
    if not isinstance(item, dict):
        raise BundledPluginError(f"bundled_index_invalid: {index_path} entry")
    plugin_id = item.get("plugin_id")
    filename = item.get("filename")
    version = item.get("version")
    sha256 = item.get("sha256")
    if not all(
        isinstance(value, str) and value
        for value in (plugin_id, filename, version, sha256)
    ):
        raise BundledPluginError(f"bundled_index_invalid: {index_path} fields")
    if Path(filename).name != filename:
        raise BundledPluginError(
            f"bundled_index_invalid: {index_path} filename={filename}"
        )
    if _SHA256_PATTERN.match(sha256) is None:
        raise BundledPluginError(
            f"bundled_index_invalid: {index_path} plugin_id={plugin_id} sha256"
        )
    if PLUGIN_ID_PATTERN.fullmatch(plugin_id) is None:
        raise BundledPluginError(
            f"bundled_index_invalid: {index_path} plugin_id={plugin_id}"
        )
    return BundledPluginEntry(
        plugin_id=plugin_id,
        filename=filename,
        version=version,
        sha256=sha256.lower(),
    )


def read_bundled_index(bundle_dir: Path) -> list[BundledPluginEntry] | None:
    """读取内置插件索引；目录里没有索引时返回 None（表示本镜像不含内置插件）。"""

    index_path = Path(bundle_dir) / BUNDLED_INDEX_NAME
    if not index_path.is_file():
        return None
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundledPluginError(
            f"bundled_index_unavailable: {index_path}: {exc}"
        ) from exc
    raw_plugins = payload.get("plugins") if isinstance(payload, dict) else None
    if not isinstance(raw_plugins, list) or not raw_plugins:
        raise BundledPluginError(f"bundled_index_invalid: {index_path} plugins")
    entries = [_parse_entry(item, index_path=index_path) for item in raw_plugins]
    plugin_ids = [entry.plugin_id for entry in entries]
    if len(plugin_ids) != len(set(plugin_ids)):
        raise BundledPluginError(f"bundled_index_invalid: {index_path} duplicate")
    return entries


def _archive_path(
    entry: BundledPluginEntry,
    *,
    bundle_dir: Path,
) -> Path:
    archive_path = bundle_dir / entry.filename
    if not archive_path.is_file():
        raise BundledPluginError(f"bundled_archive_missing: {archive_path}")
    if compute_sha256(archive_path) != entry.sha256:
        raise BundledPluginError(
            f"bundled_archive_checksum_mismatch: plugin_id={entry.plugin_id}"
        )
    return archive_path


def _install_entry(
    entry: BundledPluginEntry,
    *,
    bundle_dir: Path,
    manager: PluginManager,
) -> None:
    archive_path = _archive_path(entry, bundle_dir=bundle_dir)
    result = manager.install_zip(
        archive_path,
        sha256=entry.sha256,
        enable=True,
    )
    if result.get("plugin_id") != entry.plugin_id:
        raise BundledPluginError(
            "bundled_plugin_id_mismatch: "
            f"expected={entry.plugin_id} actual={result.get('plugin_id')}"
        )


def _upgrade_entry(
    entry: BundledPluginEntry,
    *,
    bundle_dir: Path,
    manager: PluginManager,
) -> None:
    archive_path = _archive_path(entry, bundle_dir=bundle_dir)
    result = manager.upgrade_zip(
        entry.plugin_id,
        archive_path,
        sha256=entry.sha256,
    )
    if result.get("plugin_id") != entry.plugin_id:
        raise BundledPluginError(
            "bundled_plugin_id_mismatch: "
            f"expected={entry.plugin_id} actual={result.get('plugin_id')}"
        )


def _promote_default_primary_metadata_source() -> None:
    """首次装上内置 R18.dev 时置顶为默认首选元数据源；升级与重启不改动用户顺序。"""
    enabled = settings.plugins.enabled
    if enabled and enabled[0] == DEFAULT_PRIMARY_METADATA_SOURCE:
        return
    current = Settings.model_validate(settings.model_dump())
    current.plugins.enabled = [
        DEFAULT_PRIMARY_METADATA_SOURCE,
        *(
            plugin_id
            for plugin_id in current.plugins.enabled
            if plugin_id != DEFAULT_PRIMARY_METADATA_SOURCE
        ),
    ]
    update_settings(current)


def _bind_default_stats_review_sources() -> None:
    """互动数/评论是单来源能力：首次装上内置 JavLibrary 时，空着的绑定默认指向它。"""
    if settings.plugins.stats_source and settings.plugins.review_source:
        return
    current = Settings.model_validate(settings.model_dump())
    current.plugins.stats_source = (
        current.plugins.stats_source or DEFAULT_STATS_REVIEW_SOURCE
    )
    current.plugins.review_source = (
        current.plugins.review_source or DEFAULT_STATS_REVIEW_SOURCE
    )
    update_settings(current)


def install_bundled_plugins(
    bundle_dir: Path = DEFAULT_BUNDLE_DIR,
    *,
    manager: PluginManager | None = None,
) -> BundledInstallResult:
    """安装缺失的内置插件，并在镜像内版本更高时升级已安装插件。"""

    plugin_manager = manager or PluginManager()
    bundle_dir = Path(bundle_dir)
    entries = read_bundled_index(bundle_dir)
    if entries is None:
        return BundledInstallResult(index_available=False)

    installed: list[str] = []
    upgraded: list[str] = []
    skipped: list[str] = []
    failures: dict[str, str] = {}
    for entry in entries:
        # 没有有效 manifest 的已有目录可能只是保留的 data/；保持现状，避免覆盖用户目录。
        target_exists = (plugin_manager.root_dir / entry.plugin_id).exists()
        if not target_exists:
            try:
                _install_entry(entry, bundle_dir=bundle_dir, manager=plugin_manager)
            except Exception as exc:  # 单个插件失败不能阻断容器启动
                failures[entry.plugin_id] = str(exc)
                continue
            installed.append(entry.plugin_id)
            continue

        try:
            installed_plugin = plugin_manager.get_plugin(entry.plugin_id)
            if installed_plugin is None:
                skipped.append(entry.plugin_id)
                continue
            installed_version = Version(installed_plugin["version"])
            bundled_version = Version(entry.version)
        except Exception as exc:  # 单个插件失败不能阻断容器启动
            failures[entry.plugin_id] = str(exc)
            continue

        if bundled_version <= installed_version:
            skipped.append(entry.plugin_id)
            continue

        try:
            _upgrade_entry(entry, bundle_dir=bundle_dir, manager=plugin_manager)
        except Exception as exc:  # 单个插件失败不能阻断容器启动
            failures[entry.plugin_id] = str(exc)
            continue
        upgraded.append(entry.plugin_id)

    if DEFAULT_PRIMARY_METADATA_SOURCE in installed:
        try:
            _promote_default_primary_metadata_source()
        except Exception as exc:  # 置顶失败不能阻断容器启动，用户可在元数据源页手动调整顺序
            failures[f"{DEFAULT_PRIMARY_METADATA_SOURCE}:priority"] = str(exc)
    if DEFAULT_STATS_REVIEW_SOURCE in installed:
        try:
            _bind_default_stats_review_sources()
        except Exception as exc:  # 绑定失败不能阻断容器启动，用户可在插件页手动绑定
            failures[f"{DEFAULT_STATS_REVIEW_SOURCE}:binding"] = str(exc)
    _write_failures(plugin_manager.root_dir, failures)
    return BundledInstallResult(
        index_available=True,
        installed=tuple(installed),
        upgraded=tuple(upgraded),
        skipped_existing=tuple(skipped),
        failed=tuple(sorted(failures.items())),
    )


__all__ = [
    "BUNDLED_FAILURES_FILENAME",
    "BUNDLED_INDEX_NAME",
    "DEFAULT_BUNDLE_DIR",
    "DEFAULT_PRIMARY_METADATA_SOURCE",
    "DEFAULT_STATS_REVIEW_SOURCE",
    "BundledInstallResult",
    "BundledPluginEntry",
    "BundledPluginError",
    "install_bundled_plugins",
    "read_bundled_index",
]
