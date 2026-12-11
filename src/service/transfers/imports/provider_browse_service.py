"""Opaque provider source browsing."""

from src.common.errors import ApiError
from src.common.media_formats import is_supported_video_file_name
from src.plugins.provider_protocol import BrowsePage, ProviderOperationError
from src.schema.transfers.media_import import (
    ImportBrowseEntryResource,
    ImportBrowseRequest,
    ImportBrowseResponse,
)
from src.service.playback.provider_helpers import (
    provider_error,
    require_library,
    storage_provider,
)


def browse(payload: ImportBrowseRequest) -> ImportBrowseResponse:
    library = require_library(payload.library_id)
    if library.library_mode != "managed":
        raise ApiError(
            422,
            "media_import_target_external_scan_forbidden",
            "外部扫描媒体库不支持导入浏览",
            {"library_id": library.id},
        )
    storage = storage_provider(library)
    try:
        page = storage.browse(
            parent_ref=payload.parent_ref,
            cursor=payload.cursor,
            limit=payload.limit,
        )
    except ProviderOperationError as exc:
        raise provider_error(exc) from exc
    except Exception as exc:
        raise ApiError(502, "provider_browse_failed", "媒体提供方浏览失败") from exc
    if not isinstance(page, BrowsePage):
        raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效浏览结果")
    return ImportBrowseResponse(
        library_id=library.id,
        entries=[
            ImportBrowseEntryResource(
                source_ref=entry.source_ref,
                name=entry.name,
                entry_type=entry.entry_type,
                size_bytes=entry.size_bytes,
                modified_at=entry.modified_at,
                is_video=(
                    entry.entry_type == "file"
                    and is_supported_video_file_name(entry.name)
                ),
            )
            for entry in page.entries
        ],
        next_cursor=page.next_cursor,
    )
