from src.config.config import settings
from src.plugins import ALL_METADATA_FIELDS, PluginMetadataSource
from src.service.catalog.plugin_sources import MetadataSourceService


def test_metadata_sources_expose_actor_movie_and_routing_capabilities(
    client, auth_headers, monkeypatch
):
    actor_movie_source = PluginMetadataSource(
        fetch_movie=lambda _number: None,
        fetch_actor_movies=lambda _query: None,
        excluded_prefixes=("FC2-",),
        provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
    )
    plain_source = PluginMetadataSource(
        fetch_movie=lambda _number: None,
        supported_number_kinds=("standard",),
    )
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        (
            ("actor_source", "Actor Source", {}, actor_movie_source),
            ("plain_source", "Plain Source", {}, plain_source),
        ),
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["actor_source", "plain_source"])

    response = client.get("/system/metadata-sources", headers=auth_headers)

    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "plugin_id": "actor_source",
            "display_name": "Actor Source",
            "supports_actor_movies": True,
            "supported_number_kinds": None,
            "supported_prefixes": [],
            "excluded_prefixes": ["FC2-"],
            "provided_fields": sorted(ALL_METADATA_FIELDS - frozenset({"summary"})),
        },
        {
            "plugin_id": "plain_source",
            "display_name": "Plain Source",
            "supports_actor_movies": False,
            "supported_number_kinds": ["standard"],
            "supported_prefixes": [],
            "excluded_prefixes": [],
            "provided_fields": sorted(ALL_METADATA_FIELDS),
        },
    ]


def test_metadata_field_priorities_crud_and_validation(
    client, auth_headers, monkeypatch
):
    dmm_source = PluginMetadataSource(
        fetch_movie=lambda _number: None,
        supported_number_kinds=("standard",),
        provided_fields=ALL_METADATA_FIELDS,
    )
    javbus_source = PluginMetadataSource(
        fetch_movie=lambda _number: None,
        excluded_prefixes=("FC2-",),
        provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
    )
    monkeypatch.setattr(
        MetadataSourceService,
        "sources",
        (
            ("javbus", "JavBus", {}, javbus_source),
            ("dmm", "DMM", {}, dmm_source),
        ),
    )
    monkeypatch.setattr(settings.plugins, "enabled", ["javbus", "dmm"])

    initial = client.get(
        "/system/metadata-sources/field-priorities", headers=auth_headers
    )
    assert initial.status_code == 200, initial.text
    assert initial.json()["field_priorities"] == {
        "base": [],
        "title": [],
        "summary": [],
        "images": [],
        "actors": [],
        "tags": [],
    }

    # javbus 未声明 summary，不能配置为 summary 优先源。
    rejected = client.put(
        "/system/metadata-sources/field-priorities",
        headers=auth_headers,
        json={"field_priorities": {"summary": ["javbus"]}},
    )
    assert rejected.status_code == 422

    # 未知槽位报错。
    unknown = client.put(
        "/system/metadata-sources/field-priorities",
        headers=auth_headers,
        json={"field_priorities": {"unknown_slot": ["dmm"]}},
    )
    assert unknown.status_code == 422

    updated = client.put(
        "/system/metadata-sources/field-priorities",
        headers=auth_headers,
        json={
            "field_priorities": {
                "title": ["dmm"],
                "summary": ["dmm"],
                "tags": ["javbus"],
            }
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["field_priorities"] == {
        "base": [],
        "title": ["dmm"],
        "summary": ["dmm"],
        "images": [],
        "actors": [],
        "tags": ["javbus"],
    }

    reloaded = client.get(
        "/system/metadata-sources/field-priorities", headers=auth_headers
    )
    assert reloaded.status_code == 200
    assert reloaded.json()["field_priorities"]["summary"] == ["dmm"]
