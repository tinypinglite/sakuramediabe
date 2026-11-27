"""Application services (lazy re-exports to avoid package-level import cycles)."""

from importlib import import_module

_LAZY_EXPORTS = {
    "CatalogImportService": ".catalog.movie_metadata_service",
    "ImageDownloadError": ".catalog.movie_image_service",
    "MediaImportService": ".transfers.imports.import_service",
}

__all__ = ["CatalogImportService", "ImageDownloadError", "MediaImportService"]


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
