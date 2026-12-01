from src.model import User, UserRefreshToken


def test_create_access_token_returns_token_resource(client, account_user):
    response = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "password123"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["token_type"] == "Bearer"
    assert body["user"] == {"username": account_user.username, "language": None}
    assert "Z" not in body["expires_at"]
    assert "Z" not in body["refresh_expires_at"]
    assert UserRefreshToken.select().count() == 1


def test_first_login_persists_accept_language_without_overwriting_existing(
    client, account_user
):
    first = client.post(
        "/auth/tokens",
        headers={"Accept-Language": "en-US"},
        json={"username": account_user.username, "password": "password123"},
    )
    assert first.status_code == 201
    assert first.json()["user"]["language"] == "en"
    assert User.get_by_id(account_user.id).language == "en"

    second = client.post(
        "/auth/tokens",
        headers={"Accept-Language": "zh-CN"},
        json={"username": account_user.username, "password": "password123"},
    )
    assert second.status_code == 201
    assert second.json()["user"]["language"] == "en"
    assert User.get_by_id(account_user.id).language == "en"


def test_create_access_token_rejects_invalid_credentials(client, account_user):
    for headers in ({}, {"Accept-Language": "en"}):
        response = client.post(
            "/auth/tokens",
            headers=headers,
            json={"username": account_user.username, "password": "wrong-password"},
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "invalid_credentials"
        assert response.json()["error"]["message"] == "Username or password is incorrect"


def test_refresh_token_rotates_revokes_and_requires_access_token(client, account_user):
    create_response = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "password123"},
    )
    refresh_token = create_response.json()["refresh_token"]
    headers = {"Authorization": f"Bearer {create_response.json()['access_token']}"}

    unauthenticated = client.post(
        "/auth/token-refreshes", json={"refresh_token": refresh_token}
    )
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["error"]["code"] == "unauthorized"

    refreshed = client.post(
        "/auth/token-refreshes", json={"refresh_token": refresh_token}, headers=headers
    )
    replayed = client.post(
        "/auth/token-refreshes", json={"refresh_token": refresh_token}, headers=headers
    )
    assert refreshed.status_code == 201
    assert refreshed.json()["refresh_token"] != refresh_token
    assert replayed.status_code == 401
    assert replayed.json()["error"]["code"] == "invalid_refresh_token"


def test_docs_oauth_token_endpoint_accepts_username_password_form(client, account_user):
    response = client.post(
        "/auth/docs-token",
        data={"username": account_user.username, "password": "password123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert "access_token" in body
    assert body["token_type"] == "bearer"
