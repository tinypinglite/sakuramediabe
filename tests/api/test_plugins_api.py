"""插件管理 API 骨架回归：鉴权、zip 上传安装、启停、升级与移除。"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from src.config.config import settings
from src.plugins import HOST_API_VERSION
from src.plugins.operation_lock import plugin_operation_lock


@pytest.fixture(autouse=True)
def plugin_root(tmp_path, monkeypatch):
    root = tmp_path / "plugins"
    monkeypatch.setattr(settings, "plugins", settings.plugins.model_copy(deep=True))
    settings.plugins.enabled = []
    settings.plugins.settings = {}
    monkeypatch.setattr("src.plugins.manager._plugin_root", lambda: root)
    monkeypatch.setattr(
        "src.plugins.manager.update_settings",
        lambda new_settings: setattr(
            settings.plugins, "enabled", list(new_settings.plugins.enabled)
        ),
    )
    return root


def _zip_bytes(
    plugin_id: str = "api_plugin",
    version: str = "1.0.0",
    dependencies: list[str] | None = None,
) -> bytes:
    manifest = json.dumps(
        {
            "plugin_id": plugin_id,
            "display_name": "API 演示",
            "version": version,
            "host_api_version": HOST_API_VERSION,
            **({"dependencies": dependencies} if dependencies is not None else {}),
        },
        ensure_ascii=False,
    )
    register = (
        "from src.plugins import HOST_API_VERSION, PluginRegistration\n"
        "def register(context):\n"
        f"    return PluginRegistration(plugin_id='{plugin_id}', display_name='API 演示', "
        f"version='{version}', host_api_version=HOST_API_VERSION, jobs=())\n"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("__init__.py", register)
    return buffer.getvalue()


def test_plugins_endpoints_require_authentication(client):
    response = client.get("/system/plugins")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_install_plugin_from_zip_and_manage(client, auth_headers):
    archive = _zip_bytes()
    sha256 = hashlib.sha256(archive).hexdigest()

    response = client.post(
        "/system/plugins",
        headers=auth_headers,
        files={"file": ("demo.zip", archive, "application/zip")},
        data={"sha256": sha256, "enable": "false"},
    )
    assert response.status_code == 201, response.text
    assert response.json() == {
        "plugin_id": "api_plugin",
        "version": "1.0.0",
        "pending_restart": ["app"],
    }

    plugins = client.get("/system/plugins", headers=auth_headers).json()
    assert [item["plugin_id"] for item in plugins] == ["api_plugin"]
    assert plugins[0]["enabled"] is False

    detail = client.get("/system/plugins/api_plugin", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["data_dir"].endswith("data")

    enabled = client.patch(
        "/system/plugins/api_plugin", params={"enabled": True}, headers=auth_headers
    )
    assert enabled.status_code == 200 and enabled.json()["enabled"] is True

    deleted = client.delete("/system/plugins/api_plugin", headers=auth_headers)
    assert deleted.status_code == 200 and deleted.json()["plugin_id"] == "api_plugin"
    assert client.get("/system/plugins/api_plugin", headers=auth_headers).status_code == 404


def test_install_plugin_rejects_invalid_zip(client, auth_headers):
    response = client.post(
        "/system/plugins",
        headers=auth_headers,
        files={"file": ("bad.zip", b"not a zip", "application/zip")},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "plugin_install_failed"


def test_install_plugin_with_dependencies_requires_container_restart(client, auth_headers):
    response = client.post(
        "/system/plugins",
        headers=auth_headers,
        files={
            "file": (
                "dependency-plugin.zip",
                _zip_bytes(
                    plugin_id="dependency_plugin",
                    dependencies=["missing-package>=1"],
                ),
                "application/zip",
            )
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["pending_restart"] == ["container"]


def test_upgrade_plugin_replaces_higher_version_and_preserves_enabled_state(
    client, auth_headers
):
    assert (
        client.post(
            "/system/plugins",
            headers=auth_headers,
            files={"file": ("demo.zip", _zip_bytes(version="1.0.0"), "application/zip")},
            data={"enable": "false"},
        ).status_code
        == 201
    )

    upgraded = client.post(
        "/system/plugins/api_plugin/upgrade",
        headers=auth_headers,
        files={"file": ("demo-v2.zip", _zip_bytes(version="1.1.0"), "application/zip")},
    )
    assert upgraded.status_code == 200, upgraded.text
    assert upgraded.json() == {
        "plugin_id": "api_plugin",
        "version": "1.1.0",
        "pending_restart": ["app"],
    }
    assert settings.plugins.enabled == []

    mismatch = client.post(
        "/system/plugins/api_plugin/upgrade",
        headers=auth_headers,
        files={
            "file": (
                "other.zip",
                _zip_bytes(plugin_id="other_plugin", version="2.0.0"),
                "application/zip",
            )
        },
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "plugin_upgrade_failed"
    assert client.get("/system/plugins", headers=auth_headers).json()[0]["version"] == "1.1.0"


def test_plugin_install_and_upgrade_return_busy_during_move(
    client, auth_headers, plugin_root
):
    assert (
        client.post(
            "/system/plugins",
            headers=auth_headers,
            files={"file": ("demo.zip", _zip_bytes(), "application/zip")},
            data={"enable": "false"},
        ).status_code
        == 201
    )
    with plugin_operation_lock(plugin_root, shared=True):
        for url in ("/system/plugins", "/system/plugins/api_plugin/upgrade"):
            response = client.post(
                url,
                headers=auth_headers,
                files={"file": ("demo.zip", _zip_bytes(version="2.0.0"), "application/zip")},
            )
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "plugin_operation_busy"
    assert client.get("/system/plugins", headers=auth_headers).json()[0]["version"] == "1.0.0"
