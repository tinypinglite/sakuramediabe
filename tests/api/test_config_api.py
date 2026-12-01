"""统一配置 API 的持久化与兼容性回归。"""

from __future__ import annotations

import pytest
import toml

from src.config.config import (
    Settings,
    ensure_runtime_config,
    settings,
    update_settings,
)


@pytest.fixture()
def isolated_config_path(tmp_path, monkeypatch):
    config_path = tmp_path / "config.toml"
    monkeypatch.setitem(Settings.model_config, "toml_file", config_path)
    monkeypatch.setattr(settings, "plugins", settings.plugins.model_copy(deep=True))
    return config_path


def test_config_api_get_patch_merge_and_reject_unknown(
    client, auth_headers, isolated_config_path
):
    current = client.get("/config", headers=auth_headers)
    assert current.status_code == 200
    assert "effects" not in current.json()

    rejected = client.patch(
        "/config",
        headers=auth_headers,
        json={"metadata": {"javdb_host": "config-restart-only.example"}},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "unknown_config_field"
    assert not isolated_config_path.exists()
    assert not list(isolated_config_path.parent.glob(".config.toml.*.tmp"))

    first = client.patch(
        "/config",
        headers=auth_headers,
        json={
            "media": {"allowed_min_video_file_size": 1},
            "scheduler": {"movie_stats_sync_cron": "0 6 * * *", "worker_default_concurrency": 6},
        },
    )
    assert first.status_code == 200, first.text

    plugin_update = Settings.model_validate(settings.model_dump())
    plugin_update.plugins.settings = {"demo_plugin": {"enabled": True}}
    update_settings(plugin_update)

    second = client.patch(
        "/config",
        headers=auth_headers,
        json={"media": {"allowed_min_video_file_size": 2}},
    )
    assert second.status_code == 200, second.text
    persisted = toml.load(isolated_config_path)
    assert persisted["media"]["allowed_min_video_file_size"] == 2
    assert persisted["scheduler"]["movie_stats_sync_cron"] == "0 6 * * *"
    assert persisted["scheduler"]["worker_default_concurrency"] == 6
    assert persisted["plugins"]["settings"] == {"demo_plugin": {"enabled": True}}


def test_settings_load_obsolete_keys_and_preserve_custom_endpoint(
    isolated_config_path, monkeypatch
):
    """v0.6.x 写盘时残留的旧键必须能原样加载，且自定义端点不被首启覆盖。"""
    custom_url = "https://embedding.example.test/v1"
    monkeypatch.setattr(settings.auth, "secret_key", "test-secret")
    monkeypatch.setattr(settings.auth, "file_signature_secret", "test-file-secret")
    isolated_config_path.write_text(
        toml.dumps(
            {
                "media": {"allowed_min_video_file_size": 1, "inner_sub_tags": ["中字"]},
                "media_import": {"browse_roots": ["/mnt"]},
                "metadata": {"javdb_host": "custom.example"},
                "image_search": {"inference_base_url": custom_url},
                "unrelated": {"value": "keep"},
            }
        ),
        encoding="utf-8",
    )

    assert Settings().media.allowed_min_video_file_size == 1
    assert ensure_runtime_config() is False
    assert toml.load(isolated_config_path)["image_search"]["inference_base_url"] == custom_url
