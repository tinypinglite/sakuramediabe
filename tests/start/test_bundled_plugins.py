from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from src.plugins.bundled import install_bundled_plugins


def _load_fetch_bundled_plugins_module():
    script_path = (
        Path(__file__).resolve().parents[2]
        / "docker"
        / "backend"
        / "fetch_bundled_plugins.py"
    )
    spec = importlib.util.spec_from_file_location(
        "test_fetch_bundled_plugins", script_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous_module = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous_module is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous_module
    return module


_FETCH_MODULE = _load_fetch_bundled_plugins_module()


class _FakePluginManager:
    def __init__(self, root_dir, *, installed_versions=None):
        self.root_dir = root_dir
        self.installed_versions = installed_versions or {}
        self.install_calls: list[tuple[object, str, bool]] = []
        self.upgrade_calls: list[tuple[str, object, str]] = []

    def get_plugin(self, plugin_id: str):
        version = self.installed_versions.get(plugin_id)
        if version is None:
            return None
        return {"plugin_id": plugin_id, "version": version}

    def install_zip(self, archive_path, *, sha256, enable):
        self.install_calls.append((archive_path, sha256, enable))
        return {"plugin_id": "demo_plugin"}

    def upgrade_zip(self, plugin_id, archive_path, *, sha256):
        self.upgrade_calls.append((plugin_id, archive_path, sha256))
        return {"plugin_id": plugin_id}

    def set_enabled(self, plugin_id: str, enabled: bool) -> None:
        raise AssertionError("bundled install must not change existing enable state")


def _write_index(bundle_dir: Path, *, sha256: str = "a" * 64) -> None:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "plugin_id": "demo_plugin",
        "filename": "demo_plugin-1.0.0.zip",
        "version": "1.0.0",
        "sha256": sha256,
    }
    (bundle_dir / "official-plugins.json").write_text(
        json.dumps({"version": 1, "plugins": [entry]}), encoding="utf-8"
    )


def _prepare_bundle(tmp_path: Path):
    bundle_dir = tmp_path / "bundled"
    bundle_dir.mkdir()
    payload = b"plugin archive"
    archive_path = bundle_dir / "demo_plugin-1.0.0.zip"
    archive_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    _write_index(bundle_dir, sha256=digest)
    return bundle_dir, archive_path, digest


def _market_entry(
    plugin_id: str,
    *,
    version: str = "1.0.0",
    host_api_version: int = 18,
    sha256: str = "a" * 64,
    download_url: str | None = None,
    repo: str | None = None,
) -> dict:
    url = download_url or (
        f"https://github.com/tinypinglite/sakuramedia-plugin-market/releases/"
        f"download/{plugin_id}-v{version}/{plugin_id}-{version}.zip"
    )
    entry = {
        "plugin_id": plugin_id,
        "official": True,
        "latest": {
            "version": version,
            "host_api_version": host_api_version,
            "download_url": url,
            "sha256": sha256,
            "published_at": "2026-11-17T00:00:00Z",
        },
    }
    if repo is not None:
        entry["repo"] = repo
    return entry


def _market_index(entries: list[dict]) -> dict:
    return {"schema_version": 1, "plugins": entries}


def _release(tag: str, version: str, *, with_checksum: bool = False) -> dict:
    assets = [
        {
            "name": f"demo_plugin-{version}.zip",
            "browser_download_url": f"https://example.test/demo_plugin-{version}.zip",
        }
    ]
    if with_checksum:
        assets.append(
            {
                "name": f"demo_plugin-{version}.zip.sha256",
                "browser_download_url": f"https://example.test/demo_plugin-{version}.zip.sha256",
            }
        )
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets}


def _http_get(payloads: dict[str, object]):
    def http_get(url: str) -> bytes:
        payload = payloads[url]
        if isinstance(payload, bytes):
            return payload
        return json.dumps(payload).encode("utf-8")

    return http_get


def _plugin_zip(plugin_id: str, version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__init__.py", "")
        archive.writestr(
            "manifest.json",
            json.dumps({"plugin_id": plugin_id, "version": version}),
        )
    return buffer.getvalue()


def test_bundled_plugin_order_and_minimal_set():
    assert [spec.plugin_id for spec in _FETCH_MODULE.BUNDLED_PLUGINS] == [
        "sakuramedia_r18dev_metadata",
        "sakuramedia_javbus_metadata",
        "sakuramedia_javlibrary_metadata",
        "sakuramedia_dmm_metadata",
        "sakuramedia_mgstage_metadata",
        "sakuramedia_avmoo_metadata",
        "sakuramedia_jav321_metadata",
        "sakuramedia_fc2_metadata",
        "sakuramedia_fc2cmadb_metadata",
        "sakuramedia_fc2db_metadata",
        "sakuramedia_local_provider",
        "sakuramedia_115_provider",
        "sakuramedia_guangyapan_provider",
        "sakuramedia_javdb_ranking",
        "sakuramedia_more_rank_movies",
    ]
    open_plugin_ids = {
        spec.plugin_id
        for spec in _FETCH_MODULE.BUNDLED_PLUGINS
        if spec.release_repo == "tinypinglite/sakuramedia-open-plugins"
        and spec.uses_prefixed_tags
    }
    assert open_plugin_ids == {
        "sakuramedia_r18dev_metadata",
        "sakuramedia_javbus_metadata",
        "sakuramedia_javlibrary_metadata",
        "sakuramedia_dmm_metadata",
        "sakuramedia_mgstage_metadata",
        "sakuramedia_avmoo_metadata",
        "sakuramedia_jav321_metadata",
        "sakuramedia_fc2_metadata",
        "sakuramedia_fc2cmadb_metadata",
        "sakuramedia_fc2db_metadata",
        "sakuramedia_local_provider",
        "sakuramedia_115_provider",
        "sakuramedia_guangyapan_provider",
    }


def test_existing_directory_without_manifest_is_skipped(tmp_path):
    bundle_dir = tmp_path / "bundled"
    _write_index(bundle_dir)
    plugin_root = tmp_path / "plugins"
    (plugin_root / "demo_plugin").mkdir(parents=True)
    manager = _FakePluginManager(plugin_root)

    result = install_bundled_plugins(bundle_dir, manager=manager)

    assert result.skipped_existing == ("demo_plugin",)
    assert result.installed == () and result.upgraded == ()
    assert manager.install_calls == []


def test_new_plugin_is_installed_and_enabled(tmp_path):
    bundle_dir, archive_path, digest = _prepare_bundle(tmp_path)
    manager = _FakePluginManager(tmp_path / "plugins")

    result = install_bundled_plugins(bundle_dir, manager=manager)

    assert result.installed == ("demo_plugin",)
    assert result.upgraded == () and result.skipped_existing == ()
    assert manager.install_calls == [(archive_path, digest, True)]


@pytest.mark.parametrize(
    ("installed_version", "expected_upgraded", "expected_skipped", "expected_failed"),
    [
        ("0.9.0", ("demo_plugin",), (), []),
        ("1.0.0", (), ("demo_plugin",), []),
        ("1.1.0", (), ("demo_plugin",), []),
        ("not-a-version", (), (), ["demo_plugin"]),
    ],
)
def test_install_bundled_plugins_handles_installed_version_comparison(
    tmp_path, installed_version, expected_upgraded, expected_skipped, expected_failed
):
    bundle_dir, archive_path, digest = _prepare_bundle(tmp_path)
    plugin_root = tmp_path / "plugins"
    (plugin_root / "demo_plugin").mkdir(parents=True)
    manager = _FakePluginManager(
        plugin_root, installed_versions={"demo_plugin": installed_version}
    )

    result = install_bundled_plugins(bundle_dir, manager=manager)

    assert result.installed == ()
    assert result.upgraded == expected_upgraded
    assert result.skipped_existing == expected_skipped
    assert [plugin_id for plugin_id, _ in result.failed] == expected_failed
    expected_upgrades = (
        [("demo_plugin", archive_path, digest)] if expected_upgraded else []
    )
    assert manager.upgrade_calls == expected_upgrades


def test_resolve_plugins_reads_market_and_external_entries_with_single_fetch(monkeypatch):
    ext_repo = "tinypinglite/sakuramedia_local_provider"
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (
            _FETCH_MODULE.BundledPluginSpec("demo_a"),
            _FETCH_MODULE.BundledPluginSpec("demo_ext", release_repo=ext_repo),
        ),
    )
    calls: list[str] = []
    index_payload = _market_index(
        [
            _market_entry("demo_a", version="1.2.3", sha256="b" * 64),
            _market_entry(
                "demo_ext",
                version="2.0.0",
                sha256="c" * 64,
                repo=ext_repo,
                download_url=(
                    f"https://github.com/{ext_repo}/releases/download/"
                    "v2.0.0/demo_ext-2.0.0.zip"
                ),
            ),
        ]
    )

    def http_get(url: str) -> bytes:
        calls.append(url)
        return json.dumps(index_payload).encode("utf-8")

    resolved = _FETCH_MODULE.resolve_plugins(http_get=http_get)

    assert calls == [_FETCH_MODULE.MARKET_INDEX_URL]
    assert [(r.plugin_id, r.version, r.tag, r.repo) for r in resolved] == [
        ("demo_a", "1.2.3", "demo_a-v1.2.3", _FETCH_MODULE.MARKET_REPO),
        ("demo_ext", "2.0.0", "v2.0.0", ext_repo),
    ]
    assert resolved[0].asset_name == "demo_a-1.2.3.zip"
    assert resolved[0].checksum_sha256 == "b" * 64
    assert resolved[0].checksum_url is None


@pytest.mark.parametrize(
    ("spec_kwargs", "entries", "error_pattern"),
    [
        ({}, [], "market_index_missing_plugin"),
        (
            {},
            [_market_entry("demo_plugin", host_api_version=17)],
            "market_index_incompatible",
        ),
        (
            {},
            [_market_entry("demo_plugin", host_api_version=22)],
            "market_index_incompatible",
        ),
        (
            {},
            [_market_entry("demo_plugin", sha256="not-a-sha256")],
            "market_index_invalid",
        ),
        (
            {"release_repo": "tinypinglite/sakuramedia_local_provider"},
            [_market_entry("demo_plugin", version="1.2.3", repo="someone/else")],
            "market_index_repo_mismatch",
        ),
    ],
)
def test_resolve_plugins_rejects_invalid_market_index(
    monkeypatch, spec_kwargs, entries, error_pattern
):
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (_FETCH_MODULE.BundledPluginSpec("demo_plugin", **spec_kwargs),),
    )
    http_get = _http_get({_FETCH_MODULE.MARKET_INDEX_URL: _market_index(entries)})

    with pytest.raises(_FETCH_MODULE.BundledPluginError, match=error_pattern):
        _FETCH_MODULE.resolve_plugins(http_get=http_get)


@pytest.mark.parametrize(
    ("spec_kwargs", "expected_repo", "expected_tag", "with_checksum"),
    [
        ({}, _FETCH_MODULE.MARKET_REPO, "demo_plugin-v0.9.0", True),
        (
            {"release_repo": "tinypinglite/sakuramedia_local_provider"},
            "tinypinglite/sakuramedia_local_provider",
            "v0.9.0",
            False,
        ),
        (
            {
                "release_repo": "tinypinglite/sakuramedia-open-plugins",
                "prefixed_tags": True,
            },
            "tinypinglite/sakuramedia-open-plugins",
            "demo_plugin-v0.9.0",
            False,
        ),
    ],
)
def test_pinned_plugin_resolves_expected_release(
    monkeypatch, spec_kwargs, expected_repo, expected_tag, with_checksum
):
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (_FETCH_MODULE.BundledPluginSpec("demo_plugin", **spec_kwargs),),
    )
    release_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{expected_repo}/releases/tags/{expected_tag}"
    )
    http_get = _http_get(
        {release_url: _release(expected_tag, "0.9.0", with_checksum=with_checksum)}
    )

    resolved = _FETCH_MODULE.resolve_plugins(
        http_get=http_get,
        pins=_FETCH_MODULE.parse_pins(["demo_plugin=v0.9.0"]),
    )

    assert resolved[0].repo == expected_repo
    assert resolved[0].tag == expected_tag
    assert resolved[0].version == "0.9.0"
    assert resolved[0].checksum_sha256 is None
    if with_checksum:
        assert resolved[0].checksum_url == "https://example.test/demo_plugin-0.9.0.zip.sha256"


@pytest.mark.parametrize(
    ("spec_kwargs", "missing_url", "fallback_repo", "fallback_tag", "version"),
    [
        # 仓库迁到 monorepo 之前打的是 v<version>，这些 tag 还留在同一个仓里。
        (
            {
                "release_repo": "tinypinglite/sakuramedia-open-plugins",
                "prefixed_tags": True,
            },
            f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/tinypinglite/sakuramedia-open-plugins/releases/tags/demo_plugin-v0.2.18",
            "tinypinglite/sakuramedia-open-plugins",
            "v0.2.18",
            "0.2.18",
        ),
        (
            {"release_repo": "tinypinglite/sakuramedia_local_provider"},
            f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/tinypinglite/sakuramedia_local_provider/releases/tags/v0.2.17",
            _FETCH_MODULE.MARKET_REPO,
            "demo_plugin-v0.2.17",
            "0.2.17",
        ),
    ],
)
def test_pinned_plugin_fallback_chains(
    monkeypatch, spec_kwargs, missing_url, fallback_repo, fallback_tag, version
):
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (_FETCH_MODULE.BundledPluginSpec("demo_plugin", **spec_kwargs),),
    )
    fallback_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{fallback_repo}/releases/tags/{fallback_tag}"
    )
    release = _release(fallback_tag, version)

    def http_get(url: str) -> bytes:
        if url == missing_url:
            raise _FETCH_MODULE.BundledPluginError(f"http_error: status=404 url={url}")
        assert url == fallback_url, url
        return json.dumps(release).encode("utf-8")

    resolved = _FETCH_MODULE.resolve_plugins(
        http_get=http_get,
        pins=_FETCH_MODULE.parse_pins([f"demo_plugin=v{version}"]),
    )

    assert resolved[0].repo == fallback_repo
    assert resolved[0].tag == fallback_tag
    assert resolved[0].version == version


def test_fetch_plugins_uses_market_sha256_and_rejects_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        _FETCH_MODULE, "BUNDLED_PLUGINS", (_FETCH_MODULE.BundledPluginSpec("demo_plugin"),)
    )
    archive = _plugin_zip("demo_plugin", "1.0.0")
    digest = hashlib.sha256(archive).hexdigest()
    asset_url = "https://example.test/demo_plugin-1.0.0.zip"
    entry = _market_entry(
        "demo_plugin", version="1.0.0", sha256=digest, download_url=asset_url
    )
    http_get = _http_get(
        {_FETCH_MODULE.MARKET_INDEX_URL: _market_index([entry]), asset_url: archive}
    )

    resolved, index_path, build_info_path = _FETCH_MODULE.fetch_plugins(
        output_dir=tmp_path, http_get=http_get
    )

    assert resolved[0].version == "1.0.0"
    assert (tmp_path / "demo_plugin-1.0.0.zip").read_bytes() == archive
    assert json.loads(index_path.read_text(encoding="utf-8"))["plugins"] == [
        {
            "filename": "demo_plugin-1.0.0.zip",
            "plugin_id": "demo_plugin",
            "sha256": digest,
            "version": "1.0.0",
        }
    ]
    assert (
        json.loads(build_info_path.read_text(encoding="utf-8"))["plugins"][0]["repo"]
        == _FETCH_MODULE.MARKET_REPO
    )

    bad_entry = _market_entry(
        "demo_plugin", version="1.0.0", sha256="c" * 64, download_url=asset_url
    )
    bad_http_get = _http_get(
        {_FETCH_MODULE.MARKET_INDEX_URL: _market_index([bad_entry]), asset_url: archive}
    )
    with pytest.raises(_FETCH_MODULE.BundledPluginError, match="archive_checksum_mismatch"):
        _FETCH_MODULE.fetch_plugins(output_dir=tmp_path / "bad", http_get=bad_http_get)


class _JavLibraryFakeManager(_FakePluginManager):
    def install_zip(self, archive_path, *, sha256, enable):
        self.install_calls.append((archive_path, sha256, enable))
        return {"plugin_id": "sakuramedia_javlibrary_metadata"}


def _javlibrary_bundle(tmp_path: Path) -> Path:
    bundle_dir = tmp_path / "bundled"
    bundle_dir.mkdir()
    payload = b"javlibrary archive"
    (bundle_dir / "sakuramedia_javlibrary_metadata-1.0.0.zip").write_bytes(payload)
    entry = {
        "plugin_id": "sakuramedia_javlibrary_metadata",
        "filename": "sakuramedia_javlibrary_metadata-1.0.0.zip",
        "version": "1.0.0",
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    (bundle_dir / "official-plugins.json").write_text(
        json.dumps({"version": 1, "plugins": [entry]}), encoding="utf-8"
    )
    return bundle_dir


@pytest.fixture
def isolated_settings(monkeypatch):
    from src.config import config as config_module
    from src.plugins import bundled

    current = config_module.Settings.model_validate(config_module.settings.model_dump())
    saved: list[config_module.Settings] = []

    def fake_update_settings(new_settings):
        current.plugins = new_settings.plugins.model_copy(deep=True)
        saved.append(new_settings)
        return True

    monkeypatch.setattr(bundled, "settings", current)
    monkeypatch.setattr(bundled, "update_settings", fake_update_settings)
    return current, saved


def test_first_javlibrary_install_binds_empty_stats_and_review_sources(
    tmp_path, isolated_settings
):
    current, _saved = isolated_settings
    current.plugins.stats_source = None
    current.plugins.review_source = None

    result = install_bundled_plugins(
        _javlibrary_bundle(tmp_path),
        manager=_JavLibraryFakeManager(tmp_path / "plugins"),
    )

    assert result.installed == ("sakuramedia_javlibrary_metadata",)
    assert current.plugins.stats_source == "sakuramedia_javlibrary_metadata"
    assert current.plugins.review_source == "sakuramedia_javlibrary_metadata"


def test_first_javlibrary_install_keeps_existing_bindings(tmp_path, isolated_settings):
    current, _saved = isolated_settings
    current.plugins.stats_source = "other_stats_plugin"
    current.plugins.review_source = None

    install_bundled_plugins(
        _javlibrary_bundle(tmp_path),
        manager=_JavLibraryFakeManager(tmp_path / "plugins"),
    )

    assert current.plugins.stats_source == "other_stats_plugin"
    assert current.plugins.review_source == "sakuramedia_javlibrary_metadata"


def test_javlibrary_upgrade_does_not_touch_bindings(tmp_path, isolated_settings):
    current, saved = isolated_settings
    current.plugins.stats_source = None
    current.plugins.review_source = None
    plugin_root = tmp_path / "plugins"
    (plugin_root / "sakuramedia_javlibrary_metadata").mkdir(parents=True)
    manager = _JavLibraryFakeManager(
        plugin_root,
        installed_versions={"sakuramedia_javlibrary_metadata": "0.9.0"},
    )

    result = install_bundled_plugins(_javlibrary_bundle(tmp_path), manager=manager)

    assert result.upgraded == ("sakuramedia_javlibrary_metadata",)
    assert saved == []
    assert current.plugins.stats_source is None
    assert current.plugins.review_source is None


class _R18DevFakeManager(_FakePluginManager):
    def __init__(self, root_dir, *, installed_versions=None, on_install=None):
        super().__init__(root_dir, installed_versions=installed_versions)
        self._on_install = on_install

    def install_zip(self, archive_path, *, sha256, enable):
        self.install_calls.append((archive_path, sha256, enable))
        if self._on_install is not None:
            self._on_install("sakuramedia_r18dev_metadata")
        return {"plugin_id": "sakuramedia_r18dev_metadata"}


def _r18dev_bundle(tmp_path: Path) -> Path:
    bundle_dir = tmp_path / "bundled"
    bundle_dir.mkdir()
    payload = b"r18dev archive"
    (bundle_dir / "sakuramedia_r18dev_metadata-0.1.0.zip").write_bytes(payload)
    entry = {
        "plugin_id": "sakuramedia_r18dev_metadata",
        "filename": "sakuramedia_r18dev_metadata-0.1.0.zip",
        "version": "0.1.0",
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    (bundle_dir / "official-plugins.json").write_text(
        json.dumps({"version": 1, "plugins": [entry]}), encoding="utf-8"
    )
    return bundle_dir


def test_first_r18dev_install_promotes_to_front_of_enabled_sources(
    tmp_path, isolated_settings
):
    current, _saved = isolated_settings
    current.plugins.enabled = [
        "sakuramedia_javbus_metadata",
        "sakuramedia_dmm_metadata",
    ]
    manager = _R18DevFakeManager(
        tmp_path / "plugins",
        on_install=lambda plugin_id: current.plugins.enabled.append(plugin_id),
    )

    result = install_bundled_plugins(_r18dev_bundle(tmp_path), manager=manager)

    assert result.installed == ("sakuramedia_r18dev_metadata",)
    assert current.plugins.enabled == [
        "sakuramedia_r18dev_metadata",
        "sakuramedia_javbus_metadata",
        "sakuramedia_dmm_metadata",
    ]


def test_first_r18dev_install_skips_write_when_already_first(
    tmp_path, isolated_settings
):
    current, saved = isolated_settings
    current.plugins.enabled = [
        "sakuramedia_r18dev_metadata",
        "sakuramedia_javbus_metadata",
    ]

    result = install_bundled_plugins(
        _r18dev_bundle(tmp_path),
        manager=_R18DevFakeManager(tmp_path / "plugins"),
    )

    assert result.installed == ("sakuramedia_r18dev_metadata",)
    assert saved == []
    assert current.plugins.enabled == [
        "sakuramedia_r18dev_metadata",
        "sakuramedia_javbus_metadata",
    ]


def test_r18dev_upgrade_keeps_existing_enabled_order(tmp_path, isolated_settings):
    current, saved = isolated_settings
    current.plugins.enabled = [
        "sakuramedia_javbus_metadata",
        "sakuramedia_r18dev_metadata",
    ]
    plugin_root = tmp_path / "plugins"
    (plugin_root / "sakuramedia_r18dev_metadata").mkdir(parents=True)
    manager = _R18DevFakeManager(
        plugin_root,
        installed_versions={"sakuramedia_r18dev_metadata": "0.0.9"},
    )

    result = install_bundled_plugins(_r18dev_bundle(tmp_path), manager=manager)

    assert result.upgraded == ("sakuramedia_r18dev_metadata",)
    assert saved == []
    assert current.plugins.enabled == [
        "sakuramedia_javbus_metadata",
        "sakuramedia_r18dev_metadata",
    ]


def _plugin_release(
    plugin_id: str,
    version: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    with_zip: bool = True,
    with_checksum: bool = True,
) -> dict:
    assets: list[dict[str, str]] = []
    if with_zip:
        assets.append(
            {
                "name": f"{plugin_id}-{version}.zip",
                "browser_download_url": f"https://example.test/{plugin_id}-{version}.zip",
            }
        )
    if with_checksum:
        assets.append(
            {
                "name": f"{plugin_id}-{version}.zip.sha256",
                "browser_download_url": (
                    f"https://example.test/{plugin_id}-{version}.zip.sha256"
                ),
            }
        )
    return {
        "tag_name": f"{plugin_id}-v{version}",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


def test_resolve_plugins_include_prerelease_picks_highest_ready_version_and_caches(
    monkeypatch,
):
    open_repo = "tinypinglite/sakuramedia-open-plugins"
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (
            _FETCH_MODULE.BundledPluginSpec(
                "demo_beta_newer", release_repo=open_repo, prefixed_tags=True
            ),
            _FETCH_MODULE.BundledPluginSpec(
                "demo_stable_newer", release_repo=open_repo, prefixed_tags=True
            ),
            _FETCH_MODULE.BundledPluginSpec(
                "demo_migrated_fallback", release_repo=open_repo, prefixed_tags=True
            ),
            _FETCH_MODULE.BundledPluginSpec("demo_market_stable"),
        ),
    )
    open_releases = [
        {"tag_name": "r18dev-dataset", "draft": False, "prerelease": False, "assets": []},
        _plugin_release("demo_beta_newer", "0.2.0-beta.2", prerelease=True),
        _plugin_release("demo_beta_newer", "0.2.0-beta.10", prerelease=True),
        _plugin_release("demo_beta_newer", "0.2.0-beta.11", prerelease=True, draft=True),
        _plugin_release(
            "demo_beta_newer", "0.2.0-beta.12", prerelease=True, with_zip=False
        ),
        _plugin_release("demo_stable_newer", "0.2.0-beta.1", prerelease=True),
        _plugin_release("demo_stable_newer", "0.2.0", prerelease=False),
    ]
    market_releases = [
        _plugin_release("demo_beta_newer", "0.1.2", prerelease=False),
        _plugin_release("demo_migrated_fallback", "0.1.1", prerelease=False),
        _plugin_release("demo_market_stable", "0.1.9", prerelease=False),
    ]
    open_url = f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{open_repo}/releases?per_page=100&page=1"
    market_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{_FETCH_MODULE.MARKET_REPO}"
        "/releases?per_page=100&page=1"
    )
    calls: list[str] = []
    payloads = {open_url: open_releases, market_url: market_releases}

    def http_get(url: str) -> bytes:
        calls.append(url)
        return json.dumps(payloads[url]).encode("utf-8")

    resolved = _FETCH_MODULE.resolve_plugins(
        http_get=http_get, include_prerelease=True
    )

    assert calls == [open_url, market_url]
    assert [(item.plugin_id, item.version, item.repo) for item in resolved] == [
        ("demo_beta_newer", "0.2.0-beta.10", open_repo),
        ("demo_stable_newer", "0.2.0", open_repo),
        ("demo_migrated_fallback", "0.1.1", _FETCH_MODULE.MARKET_REPO),
        ("demo_market_stable", "0.1.9", _FETCH_MODULE.MARKET_REPO),
    ]


def test_resolve_plugins_include_prerelease_paginates_and_respects_pin(monkeypatch):
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (
            _FETCH_MODULE.BundledPluginSpec("demo_paged"),
            _FETCH_MODULE.BundledPluginSpec("demo_pinned"),
        ),
    )
    page1_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{_FETCH_MODULE.MARKET_REPO}"
        "/releases?per_page=100&page=1"
    )
    page2_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{_FETCH_MODULE.MARKET_REPO}"
        "/releases?per_page=100&page=2"
    )
    pinned_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{_FETCH_MODULE.MARKET_REPO}"
        "/releases/tags/demo_pinned-v0.1.0"
    )
    filler = [
        {"tag_name": f"other-v0.0.{idx}", "draft": False, "prerelease": False, "assets": []}
        for idx in range(100)
    ]
    http_get = _http_get(
        {
            page1_url: filler,
            page2_url: [_plugin_release("demo_paged", "0.3.0-beta.1", prerelease=True)],
            pinned_url: _plugin_release("demo_pinned", "0.1.0", prerelease=False),
        }
    )

    resolved = _FETCH_MODULE.resolve_plugins(
        http_get=http_get,
        pins=_FETCH_MODULE.parse_pins(["demo_pinned=v0.1.0"]),
        include_prerelease=True,
    )

    assert [(item.plugin_id, item.version) for item in resolved] == [
        ("demo_paged", "0.3.0-beta.1"),
        ("demo_pinned", "0.1.0"),
    ]


def test_fetch_plugins_include_prerelease_verifies_checksum_and_host_api(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        _FETCH_MODULE,
        "BUNDLED_PLUGINS",
        (_FETCH_MODULE.BundledPluginSpec("demo_beta"),),
    )
    releases_url = (
        f"{_FETCH_MODULE.GITHUB_API_ROOT}/repos/{_FETCH_MODULE.MARKET_REPO}"
        "/releases?per_page=100&page=1"
    )
    release = _plugin_release("demo_beta", "0.1.0-beta.1", prerelease=True)

    def _zip_with_api(host_api_version: int) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("__init__.py", "")
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "plugin_id": "demo_beta",
                        "version": "0.1.0-beta.1",
                        "host_api_version": host_api_version,
                    }
                ),
            )
        return buffer.getvalue()

    good_archive = _zip_with_api(_FETCH_MODULE.SUPPORTED_HOST_API_VERSION)
    good_sha = hashlib.sha256(good_archive).hexdigest()
    good_http_get = _http_get(
        {
            releases_url: [release],
            "https://example.test/demo_beta-0.1.0-beta.1.zip": good_archive,
            "https://example.test/demo_beta-0.1.0-beta.1.zip.sha256": (
                f"{good_sha}  demo_beta-0.1.0-beta.1.zip\n".encode()
            ),
        }
    )

    resolved, index_path, _ = _FETCH_MODULE.fetch_plugins(
        output_dir=tmp_path / "good",
        http_get=good_http_get,
        include_prerelease=True,
    )

    assert resolved[0].version == "0.1.0-beta.1"
    assert json.loads(index_path.read_text(encoding="utf-8"))["plugins"][0]["version"] == (
        "0.1.0-beta.1"
    )

    bad_archive = _zip_with_api(_FETCH_MODULE.SUPPORTED_HOST_API_VERSION + 1)
    bad_http_get = _http_get(
        {
            releases_url: [release],
            "https://example.test/demo_beta-0.1.0-beta.1.zip": bad_archive,
        }
    )
    with pytest.raises(
        _FETCH_MODULE.BundledPluginError, match="archive_manifest_incompatible"
    ):
        _FETCH_MODULE.fetch_plugins(
            output_dir=tmp_path / "bad",
            http_get=bad_http_get,
            include_prerelease=True,
        )
