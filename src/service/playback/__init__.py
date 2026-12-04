"""播放与媒体库域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_SUBMODULES = frozenset(
    {
        "media_clip_service",
        "media_library_login_service",
        "media_library_service",
        "media_maintenance_service",
        "media_metadata_probe_service",
        "media_playback_service",
        "media_point_claim_service",
        "media_point_service",
        "media_read_service",
        "media_service",
        "media_state_migration_service",
        "media_tag_service",
        "media_thumbnail_service",
        "media_thumbnail_storage",
        "operation_locks",
        "provider_helpers",
        "search_filters",
        "strm_export_nfo",
        "strm_export_settings_service",
        "strm_export_sync_service",
        "strm_playback_service",
    }
)

__all__ = [
    "media_clip_service",
    "media_library_login_service",
    "media_library_service",
    "media_maintenance_service",
    "media_metadata_probe_service",
    "media_playback_service",
    "media_point_claim_service",
    "media_point_service",
    "media_read_service",
    "media_service",
    "media_state_migration_service",
    "media_tag_service",
    "media_thumbnail_service",
    "media_thumbnail_storage",
    "strm_export_nfo",
    "strm_export_settings_service",
    "strm_export_sync_service",
    "strm_playback_service",
]


def __getattr__(name: str):
    if name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f".{name}", __name__)
    globals()[name] = module
    return module
