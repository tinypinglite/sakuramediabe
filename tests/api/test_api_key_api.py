from src.model import ApiKey


def test_create_list_reveal_and_delete_api_key(client, auth_headers):
    created = client.post("/account/api-keys", json={"name": "MCP server"}, headers=auth_headers)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "MCP server"
    assert body["key"].startswith("sk-") and body["key_hint"] == body["key"][:11]
    assert body["recoverable"] is True and body["last_used_at"] is None
    key_id = body["id"]

    listed = client.get("/account/api-keys", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1 and items[0]["id"] == key_id and items[0]["recoverable"] is True
    assert "key" not in items[0]
    stored = ApiKey.get_by_id(key_id)
    assert stored.key_hash != body["key"] and len(stored.key_hash) == 64
    assert stored.key_value == body["key"]

    revealed = client.get(f"/account/api-keys/{key_id}/secret", headers=auth_headers)
    assert revealed.status_code == 200
    assert revealed.json()["key"] == body["key"]
    assert revealed.headers["cache-control"] == "no-store"

    # API Key 不能用来查看任何密钥明文。
    forbidden = client.get(
        f"/account/api-keys/{key_id}/secret",
        headers={"Authorization": f"Bearer {body['key']}"},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "session_required"

    assert client.delete(f"/account/api-keys/{key_id}", headers=auth_headers).status_code == 204
    assert client.get("/account/api-keys", headers=auth_headers).json() == []
    assert client.delete(f"/account/api-keys/{key_id}", headers=auth_headers).status_code == 404
    assert client.get("/account/api-keys/999/secret", headers=auth_headers).status_code == 404


def test_reveal_legacy_api_key_returns_conflict(client, auth_headers):
    legacy = ApiKey.create(name="legacy", key_hint="sk-legacy", key_hash="a" * 64, key_value=None)

    listed = client.get("/account/api-keys", headers=auth_headers).json()
    assert listed[0]["id"] == legacy.id and listed[0]["recoverable"] is False

    revealed = client.get(f"/account/api-keys/{legacy.id}/secret", headers=auth_headers)
    assert revealed.status_code == 409
    assert revealed.json()["error"]["code"] == "api_key_secret_unavailable"


def test_api_key_auth_throttling_and_revocation(client, account_user, auth_headers):
    created = client.post("/account/api-keys", json={"name": "集成"}, headers=auth_headers).json()
    api_headers = {"Authorization": f"Bearer {created['key']}"}

    account = client.get("/account", headers=api_headers)
    assert account.status_code == 200 and account.json()["username"] == account_user.username
    assert client.get("/status", headers=api_headers).status_code == 200

    first = ApiKey.get_by_id(created["id"]).last_used_at
    assert first is not None
    client.get("/account", headers=api_headers)
    assert ApiKey.get_by_id(created["id"]).last_used_at == first

    client.delete(f"/account/api-keys/{created['id']}", headers=auth_headers)
    rejected = client.get("/account", headers=api_headers)
    assert rejected.status_code == 401 and rejected.json()["error"]["code"] == "unauthorized"

    invalid = client.get("/account", headers={"Authorization": "Bearer sk-not-a-real-key"})
    assert invalid.status_code == 401 and invalid.json()["error"]["code"] == "unauthorized"


def test_api_key_management_requires_login(client, account_user):
    assert client.get("/account/api-keys").status_code == 401
    assert client.post("/account/api-keys", json={}).status_code == 401
    assert client.delete("/account/api-keys/1").status_code == 401
