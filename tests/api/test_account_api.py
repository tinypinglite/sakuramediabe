def test_get_account_returns_current_account(client, account_user, auth_headers):
    response = client.get("/account", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["username"] == account_user.username
    assert body["language"] is None
    assert "created_at" in body and "last_login_at" in body
    assert "Z" not in body["created_at"] and "Z" not in body["last_login_at"]


def test_patch_account_updates_language_username_and_validates(
    client, account_user, auth_headers
):
    updated_lang = client.patch("/account", headers=auth_headers, json={"language": "en-US"})
    assert updated_lang.status_code == 200
    assert updated_lang.json()["language"] == "en"
    assert account_user.__class__.get_by_id(account_user.id).language == "en"

    invalid_lang = client.patch(
        "/account",
        headers={**auth_headers, "Accept-Language": "en"},
        json={"language": "fr"},
    )
    assert invalid_lang.status_code == 422
    assert invalid_lang.json()["error"]["code"] == "invalid_language"
    assert invalid_lang.json()["error"]["message"] == "Unsupported language: fr"

    empty = client.patch("/account", headers=auth_headers, json={})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "validation_error"

    renamed = client.patch("/account", headers=auth_headers, json={"username": "renamed-account"})
    assert renamed.status_code == 200
    assert renamed.json()["username"] == "renamed-account"


def test_change_password_replaces_old_password(client, account_user, auth_headers):
    response = client.post(
        "/account/password",
        headers=auth_headers,
        json={"current_password": "password123", "new_password": "new-password123"},
    )
    old_login = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "password123"},
    )
    new_login = client.post(
        "/auth/tokens",
        json={"username": account_user.username, "password": "new-password123"},
    )

    assert response.status_code == 204
    assert old_login.status_code == 401
    assert new_login.status_code == 201
