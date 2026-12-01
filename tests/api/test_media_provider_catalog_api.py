from types import SimpleNamespace

from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    LibraryLoginSpec,
    WebLoginCookieCapture,
)


def test_media_provider_catalog_exposes_sorted_metadata_and_library_login(
    client, auth_headers, monkeypatch
):
    first = SimpleNamespace(
        provider_key="alpha",
        display_name="Alpha",
        library_config_fields=(
            ConfigField(
                key="cookie",
                label="Cookie",
                input="secret",
                required=True,
                description="登录凭据",
            ),
        ),
        playback_deliveries=("proxy",),
        downloads=None,
        library_login=LibraryLoginSpec(
            start_url="https://example.com/login",
            allowed_hosts=("example.com",),
            cookie_captures=(
                WebLoginCookieCapture(
                    url="https://example.com/",
                    capture_names=("SESSION",),
                    required_names=("SESSION",),
                ),
            ),
            managed_config_keys=("cookie",),
        ),
    )
    second = SimpleNamespace(
        provider_key="zeta",
        display_name="Zeta",
        library_config_fields=(),
        playback_deliveries=("proxy", "redirect"),
        downloads=SimpleNamespace(config_fields=()),
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "list_bundles", lambda: (first, second))

    response = client.get("/media-libraries/providers", headers=auth_headers)
    assert response.status_code == 200
    items = response.json()
    assert [item["provider_key"] for item in items] == ["alpha", "zeta"]
    assert items[0]["library_config_fields"][0]["input"] == "secret"
    assert items[0]["library_config_fields"][0]["description"] == "登录凭据"
    assert items[0]["playback_deliveries"] == ["proxy"]
    assert items[0]["download_config_fields"] is None
    assert items[0]["library_login"] == {
        "mode": "webview",
        "start_url": "https://example.com/login",
        "allowed_hosts": ["example.com"],
        "cookie_captures": [
            {
                "url": "https://example.com/",
                "capture_names": ["SESSION"],
                "required_names": ["SESSION"],
            }
        ],
        "local_storage_captures": [],
        "managed_config_keys": ["cookie"],
        "timeout_seconds": 300,
    }
    assert items[1]["playback_deliveries"] == ["proxy", "redirect"]
    assert items[1]["download_config_fields"] == []


def test_media_provider_catalog_localizes_display_name_and_config_fields(
    client, auth_headers, monkeypatch
):
    bundle = SimpleNamespace(
        provider_key="i18n",
        display_name="本地媒体库",
        display_name_i18n={"en": "Local library"},
        library_config_fields=(
            ConfigField(
                key="token",
                label="令牌",
                input="secret",
                required=True,
                description="说明",
                hint="提示",
                label_i18n={"en": "Token"},
                description_i18n={"en": "Description"},
                hint_i18n={"en": "Hint"},
            ),
        ),
        playback_deliveries=("proxy",),
        downloads=None,
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "list_bundles", lambda: (bundle,))

    response = client.get(
        "/media-libraries/providers",
        headers={**auth_headers, "Accept-Language": "en"},
    )

    assert response.status_code == 200
    provider = response.json()[0]
    assert provider["display_name"] == "Local library"
    field = provider["library_config_fields"][0]
    assert (field["label"], field["description"], field["hint"]) == (
        "Token",
        "Description",
        "Hint",
    )
    assert {"label_i18n", "description_i18n", "hint_i18n"}.isdisjoint(field)
