"""索引器配置接口回归：Torznab 化后的配置与 api_key 保留/清空语义。"""

from src.model import DownloadClient, Indexer


def _create_download_client(make_library) -> DownloadClient:
    library = make_library("local-lib", provider_key="test")
    return DownloadClient.create(name="client-main", library=library, provider_config={})


def test_patch_api_key_set_omit_preserve_and_explicit_null_clear(
    client, auth_headers, make_library
):
    download_client = _create_download_client(make_library)
    base_item = {
        "name": "mteam",
        "url": "http://torznab/api",
        "kind": "pt",
        "download_client_ids": [download_client.id],
    }

    saved = client.patch(
        "/indexer-settings",
        headers=auth_headers,
        json={"indexers": [{**base_item, "api_key": "secret-key"}]},
    )
    assert saved.status_code == 200
    assert saved.json()["indexers"][0]["api_key"] == "secret-key"
    assert Indexer.get(Indexer.name == "mteam").api_key == "secret-key"

    # 旧前端整表保存省略 api_key 时必须保留既有 key。
    omitted = client.patch(
        "/indexer-settings", headers=auth_headers, json={"indexers": [base_item]}
    )
    assert omitted.status_code == 200
    assert omitted.json()["indexers"][0]["api_key"] == "secret-key"
    assert Indexer.get(Indexer.name == "mteam").api_key == "secret-key"

    # 显式传 null 才清空。
    cleared = client.patch(
        "/indexer-settings",
        headers=auth_headers,
        json={"indexers": [{**base_item, "api_key": None}]},
    )
    assert cleared.status_code == 200
    assert cleared.json()["indexers"][0]["api_key"] is None
    assert Indexer.get(Indexer.name == "mteam").api_key is None


def test_patch_preserves_unbound_legacy_indexers_and_rejects_empty_body(
    client, auth_headers, make_library
):
    download_client = _create_download_client(make_library)

    response = client.patch(
        "/indexer-settings",
        headers=auth_headers,
        json={
            "indexers": [
                {
                    "name": "legacy-unbound",
                    "url": "http://legacy.example/api",
                    "kind": "pt",
                    "download_client_ids": [],
                },
                {
                    "name": "recovered",
                    "url": "http://recovered.example/api",
                    "kind": "pt",
                    "download_client_ids": [download_client.id],
                },
            ]
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["indexers"] == [
        {
            "id": Indexer.get(Indexer.name == "legacy-unbound").id,
            "name": "legacy-unbound",
            "url": "http://legacy.example/api",
            "kind": "pt",
            "api_key": None,
            "download_clients": [],
        },
        {
            "id": Indexer.get(Indexer.name == "recovered").id,
            "name": "recovered",
            "url": "http://recovered.example/api",
            "kind": "pt",
            "api_key": None,
            "download_clients": [{"id": download_client.id, "name": "client-main"}],
        },
    ]

    empty = client.patch("/indexer-settings", headers=auth_headers, json={})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "empty_indexer_settings_update"
