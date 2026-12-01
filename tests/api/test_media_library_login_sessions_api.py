from types import SimpleNamespace

import pytest

from src.model import MediaLibrary
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    LibraryLoginSpec,
    PreparedLibrary,
    PreparedLibraryLogin,
    WebLoginCookieCapture,
)
from src.service.playback import media_library_login_service


def _bundle(provider_key: str = "demo"):
    return SimpleNamespace(
        provider_key=provider_key,
        display_name=provider_key.title(),
        library_config_fields=(
            ConfigField(key="session", label="Session", input="secret", required=True),
            ConfigField(key="path", label="Path", input="path", required=True),
            ConfigField(
                key="account_uid", label="Account", input="text", required=False, read_only=True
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
            managed_config_keys=("session",),
        ),
        prepare_library=lambda *, submitted_config, previous: PreparedLibrary(
            provider_config=dict(submitted_config), account_key="account"
        ),
        resolve_library_login=lambda *, captured: PreparedLibraryLogin(
            provider_config={
                "session": captured["cookies"][0]["values"]["SESSION"],
                "account_uid": "account",
            },
            account_key="account",
            account_label="account",
        ),
    )


def _create_session(client, auth_headers, *, session_value: str = "secret", provider_key: str = "demo"):
    return client.post(
        "/media-libraries/provider-login-sessions",
        json={
            "provider_key": provider_key,
            "cookies": [{"url": "https://example.com/", "values": {"SESSION": session_value}}],
        },
        headers=auth_headers,
    )


@pytest.fixture(autouse=True)
def _clear_login_sessions(monkeypatch):
    media_library_login_service._SESSIONS.clear()
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", _bundle)
    yield
    media_library_login_service._SESSIONS.clear()


def test_provider_login_session_create_delete_and_reject_incomplete(client, auth_headers):
    created = _create_session(client, auth_headers)
    assert created.status_code == 201
    payload = created.json()
    assert payload["provider_key"] == "demo"
    assert payload["account_label"] == "account"
    assert payload["id"] and "secret" not in created.text

    assert (
        client.delete(
            f"/media-libraries/provider-login-sessions/{payload['id']}", headers=auth_headers
        ).status_code
        == 204
    )

    incomplete = client.post(
        "/media-libraries/provider-login-sessions",
        json={"provider_key": "demo", "cookies": [{"url": "https://example.com/", "values": {}}]},
        headers=auth_headers,
    )
    assert incomplete.status_code == 422
    assert incomplete.json()["error"]["code"] == "invalid_provider_login_capture"


def test_create_library_consumes_login_session_and_enforces_constraints(client, auth_headers):
    session = _create_session(client, auth_headers, session_value="from-login").json()

    mismatch = client.post(
        "/media-libraries",
        json={
            "name": "mismatch",
            "provider_key": "other",
            "provider_config": {"path": "/media"},
            "auth_session_id": session["id"],
        },
        headers=auth_headers,
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "media_library_provider_login_session_provider_mismatch"

    conflict = client.post(
        "/media-libraries",
        json={
            "name": "conflict",
            "provider_key": "demo",
            "provider_config": {"session": "manual", "path": "/media"},
            "auth_session_id": session["id"],
        },
        headers=auth_headers,
    )
    assert conflict.status_code == 422
    assert conflict.json()["error"]["code"] == "media_library_login_managed_config_conflict"

    created = client.post(
        "/media-libraries",
        json={
            "name": "created-with-login",
            "provider_key": "demo",
            "provider_config": {"path": "/media"},
            "auth_session_id": session["id"],
        },
        headers=auth_headers,
    )
    assert created.status_code == 201
    assert created.json()["provider_config"]["path"] == "/media"
    assert MediaLibrary.get(MediaLibrary.id == created.json()["id"]).provider_config["session"] == "from-login"

    reused = client.post(
        "/media-libraries",
        json={
            "name": "reused-session",
            "provider_key": "demo",
            "provider_config": {"path": "/media"},
            "auth_session_id": session["id"],
        },
        headers=auth_headers,
    )
    assert reused.status_code == 404
    assert reused.json()["error"]["code"] == "media_library_provider_login_session_not_found"


def test_expired_provider_login_session_is_rejected(client, auth_headers, monkeypatch):
    monkeypatch.setattr(media_library_login_service, "LOGIN_SESSION_TTL_SECONDS", -1)
    session = _create_session(client, auth_headers).json()

    response = client.post(
        "/media-libraries",
        json={
            "name": "expired-session",
            "provider_key": "demo",
            "provider_config": {"path": "/media"},
            "auth_session_id": session["id"],
        },
        headers=auth_headers,
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "media_library_provider_login_session_not_found"


def test_update_library_replaces_managed_credentials_and_consumes_session(
    client, auth_headers, make_library
):
    library = make_library(
        "existing",
        provider_config={"session": "old", "path": "/old"},
        account_key="account",
    )
    session = _create_session(client, auth_headers, session_value="new").json()

    response = client.patch(
        f"/media-libraries/{library.id}",
        json={"provider_config": {"path": "/new"}, "auth_session_id": session["id"]},
        headers=auth_headers,
    )
    assert response.status_code == 200
    stored = MediaLibrary.get(MediaLibrary.id == library.id)
    assert stored.provider_config["session"] == "new"
    assert stored.provider_config["path"] == "/new"

    reused = client.patch(
        f"/media-libraries/{library.id}",
        json={"provider_config": {"path": "/again"}, "auth_session_id": session["id"]},
        headers=auth_headers,
    )
    assert reused.status_code == 404
    assert reused.json()["error"]["code"] == "media_library_provider_login_session_not_found"
