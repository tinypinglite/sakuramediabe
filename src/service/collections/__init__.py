"""集合域公开导出（按需懒加载，避免包级循环导入）。"""

from importlib import import_module

_SUBMODULES = frozenset(
    {
        "clip_collection_service",
        "moment_collection_service",
        "ordered_collection",
        "playlist_service",
        "plugin_collection_service",
    }
)

__all__ = [
    "clip_collection_service",
    "moment_collection_service",
    "playlist_service",
    "plugin_collection_service",
]


def __getattr__(name: str):
    if name not in _SUBMODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(f".{name}", __name__)
    globals()[name] = module
    return module
