from fastapi import APIRouter, Depends

from src.api.exception.errors import ApiError
from src.api.routers.deps import db_deps, get_current_user
from src.i18n.text import resolve_text
from src.plugins.extensions.metadata import metadata_source_provided_fields
from src.plugins.manager import PluginManager
from src.schema.system.plugins import (
    MetadataSourceFieldPrioritiesRequest,
    MetadataSourceFieldPrioritiesResource,
    MetadataSourceOrderRequest,
    MetadataSourceOrderResource,
    MetadataSourceResource,
)
from src.service.catalog import metadata_source_settings_service
from src.service.catalog.plugin_sources import MetadataSourceService

router = APIRouter(
    prefix="/system/metadata-sources",
    tags=["metadata-sources"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


def _items() -> list[MetadataSourceResource]:
    actor_movie_ids = {
        entry[0] for entry in MetadataSourceService.enabled_actor_movie_sources()
    }
    items: list[MetadataSourceResource] = []
    for plugin_id, name, name_i18n, source in MetadataSourceService.enabled_plugin_sources():
        supported_kinds = getattr(source, "supported_number_kinds", None)
        supported_prefixes = getattr(source, "supported_prefixes", ()) or ()
        excluded_prefixes = getattr(source, "excluded_prefixes", ()) or ()
        items.append(
            MetadataSourceResource(
                plugin_id=plugin_id,
                display_name=resolve_text(name, name_i18n),
                supports_actor_movies=plugin_id in actor_movie_ids,
                supported_number_kinds=(
                    list(supported_kinds) if supported_kinds is not None else None
                ),
                supported_prefixes=list(supported_prefixes),
                excluded_prefixes=list(excluded_prefixes),
                provided_fields=sorted(metadata_source_provided_fields(source)),
            )
        )
    return items


@router.get("", response_model=list[MetadataSourceResource])
def list_metadata_sources():
    return _items()


@router.put("/order", response_model=MetadataSourceOrderResource)
def reorder_metadata_sources(payload: MetadataSourceOrderRequest):
    metadata_ids = {
        plugin_id
        for plugin_id, _name, _name_i18n, _source in (
            MetadataSourceService.enabled_plugin_sources()
        )
    }
    try:
        PluginManager().reorder_enabled_metadata_sources(
            plugin_ids=payload.plugin_ids,
            metadata_plugin_ids=metadata_ids,
        )
    except ValueError as exc:
        raise ApiError(422, "invalid_metadata_source_order", str(exc)) from exc
    return MetadataSourceOrderResource(
        items=_items(),
        pending_restart=["app"],
    )


@router.get(
    "/field-priorities", response_model=MetadataSourceFieldPrioritiesResource
)
def get_metadata_field_priorities():
    return MetadataSourceFieldPrioritiesResource(
        field_priorities=dict(metadata_source_settings_service.get_field_priorities())
    )


@router.put(
    "/field-priorities", response_model=MetadataSourceFieldPrioritiesResource
)
def update_metadata_field_priorities(
    payload: MetadataSourceFieldPrioritiesRequest,
):
    updated = metadata_source_settings_service.update_field_priorities(
        payload.field_priorities
    )
    return MetadataSourceFieldPrioritiesResource(field_priorities=dict(updated))
