from types import SimpleNamespace

from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    PreparedLibrary,
)


def test_media_library_rejects_explicit_read_only_config(client, auth_headers, monkeypatch):
    bundle = SimpleNamespace(
        provider_key="demo",
        library_config_fields=(
            ConfigField(key="account", label="Account", input="text", required=False, read_only=True),
        ),
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)

    response = client.post(
        "/media-libraries",
        json={"name": "read-only", "provider_key": "demo", "provider_config": {"account": "user"}},
        headers=auth_headers,
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_media_library_provider_config"


def test_media_library_allows_multiple_libraries_and_exposes_in_place_import(
    client, auth_headers, monkeypatch
):
    bundle = SimpleNamespace(
        provider_key="demo",
        library_config_fields=(),
        prepare_library=lambda **_kwargs: PreparedLibrary(
            provider_config={}, account_key="same-account"
        ),
        supports_in_place_import=True,
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "_bundles", {"demo": ("demo_plugin", bundle)})

    first = client.post(
        "/media-libraries",
        json={"name": "first", "provider_key": "demo", "provider_config": {}},
        headers=auth_headers,
    )
    second = client.post(
        "/media-libraries",
        json={"name": "second", "provider_key": "demo", "provider_config": {}},
        headers=auth_headers,
    )

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["account_key"] == second.json()["account_key"] == "same-account"
    assert first.json()["supports_in_place_import"] is True

    listed = client.get("/media-libraries", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json()[0]["supports_in_place_import"] is True
