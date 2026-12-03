"""基础库包入口：按需懒加载 re-export，避免导入轻量常量/错误时拉起 config 与签名模块。"""

from importlib import import_module

_EXPORTS: dict[str, str] = {
    "build_signed_clip_url": ".file_signatures",
    "build_signed_image_url": ".file_signatures",
    "build_signed_media_url": ".file_signatures",
    "build_signed_merged_media_url": ".file_signatures",
    "build_signed_subtitle_url": ".file_signatures",
    "build_strm_actor_url": ".strm_signatures",
    "build_strm_media_url": ".strm_signatures",
    "media_clip_root_path": ".file_signatures",
    "resolve_image_file_path": ".file_signatures",
    "sign_strm_actor": ".strm_signatures",
    "sign_strm_media": ".strm_signatures",
    "verify_clip_signature": ".file_signatures",
    "verify_image_signature": ".file_signatures",
    "verify_media_signature": ".file_signatures",
    "verify_merged_media_signature": ".file_signatures",
    "verify_strm_actor_signature": ".strm_signatures",
    "verify_strm_media_signature": ".strm_signatures",
    "verify_subtitle_signature": ".file_signatures",
    "configure_logging": ".logging",
    "get_logging_level_name": ".logging",
    "get_task_logger": ".logging",
    "movie_number_lookup_values": ".movie_numbers",
    "normalize_movie_number": ".movie_numbers",
    "parse_movie_number_from_text": ".movie_numbers",
    "remove_disturb": ".movie_numbers",
    "subtitle_matches_movie_number": ".movie_numbers",
    "get_runtime_timezone": ".runtime_time",
    "get_runtime_timezone_name": ".runtime_time",
    "parse_external_datetime": ".runtime_time",
    "runtime_now": ".runtime_time",
    "serialize_runtime_local": ".runtime_time",
    "to_db_utc_naive": ".runtime_time",
    "to_runtime_local_naive": ".runtime_time",
    "utc_now_for_db": ".runtime_time",
}

__all__ = [
    "build_signed_clip_url",
    "build_signed_image_url",
    "build_signed_media_url",
    "build_signed_merged_media_url",
    "build_signed_subtitle_url",
    "build_strm_actor_url",
    "build_strm_media_url",
    "configure_logging",
    "get_logging_level_name",
    "get_runtime_timezone",
    "get_runtime_timezone_name",
    "get_task_logger",
    "media_clip_root_path",
    "movie_number_lookup_values",
    "normalize_movie_number",
    "parse_external_datetime",
    "parse_movie_number_from_text",
    "remove_disturb",
    "resolve_image_file_path",
    "runtime_now",
    "serialize_runtime_local",
    "sign_strm_actor",
    "sign_strm_media",
    "subtitle_matches_movie_number",
    "to_db_utc_naive",
    "to_runtime_local_naive",
    "utc_now_for_db",
    "verify_clip_signature",
    "verify_image_signature",
    "verify_media_signature",
    "verify_merged_media_signature",
    "verify_strm_actor_signature",
    "verify_strm_media_signature",
    "verify_subtitle_signature",
]


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is not None:
        return getattr(import_module(module_name, __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
