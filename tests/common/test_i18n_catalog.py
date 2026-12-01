import asyncio
import json
from contextlib import contextmanager
from string import Formatter

from src.api.exception.errors import ApiError
from src.api.exception.exception import api_error_handler
from src.i18n.catalog import (
    CATALOG_DIR,
    translate,
    translate_for_display,
    translate_from_catalogs,
)
from src.i18n.locale import (
    SUPPORTED_LANGUAGES,
    LanguageState,
    reset_language_state,
    set_language_state,
)


def _load_catalog(filename: str) -> dict:
    return json.loads((CATALOG_DIR / filename).read_text(encoding="utf-8"))


def _placeholders(value) -> set[str]:
    values = value.values() if isinstance(value, dict) else [value]
    result: set[str] = set()
    for text in values:
        if not isinstance(text, str):
            continue
        for _, field_name, _, _ in Formatter().parse(text):
            if field_name:
                result.add(field_name)
    return result


@contextmanager
def _language(locale: str):
    token = set_language_state(LanguageState(header_language=locale))
    try:
        yield
    finally:
        reset_language_state(token)


def test_catalogs_keep_key_and_placeholder_parity():
    zh = _load_catalog("zh-CN.json")
    en = _load_catalog("en.json")

    # zh-CN 是任务/通知的源文案；en 可以多出仅错误使用的 errors.*。
    assert set(zh) <= set(en)
    assert all(key.startswith("errors.") for key in set(en) - set(zh))
    for key in set(zh):
        assert _placeholders(zh[key]) == _placeholders(en[key]), key


def test_every_host_job_has_name_in_both_catalogs():
    from src.scheduler.registry import all_task_definitions

    zh = _load_catalog("zh-CN.json")
    en = _load_catalog("en.json")

    for job_def in all_task_definitions():
        if job_def.plugin_id is not None:
            continue
        key = f"tasks.{job_def.task_key}.name"
        assert key in zh, job_def.task_key
        assert key in en, job_def.task_key


def test_every_supported_language_has_catalog():
    missing = [
        language
        for language in SUPPORTED_LANGUAGES
        if not (CATALOG_DIR / f"{language}.json").is_file()
    ]
    assert missing == []


def test_new_media_notification_plural():
    assert (
        translate("notifications.new_media.content", locale="en", count=1)
        == "1 new movie added"
    )
    assert (
        translate("notifications.new_media.content", locale="en", count=3)
        == "3 new movies added"
    )
    assert (
        translate("notifications.new_media.content", locale="zh-CN", count=3)
        == "新增了 3 个影片"
    )


def test_translate_interpolates_params():
    assert (
        translate("errors.invalid_language", locale="en", language="fr")
        == "Unsupported language: fr"
    )
    assert (
        translate("notifications.task_failed.title", locale="en", task_name="Sync")
        == "Sync failed"
    )


def test_translate_from_catalogs_falls_back_to_default_language():
    catalogs = {
        "zh-CN": {"task.title": "默认标题"},
        "en": {},
    }

    assert translate_from_catalogs(catalogs, "task.title", locale="en") == "默认标题"
    assert (
        translate_from_catalogs(
            catalogs, "task.title", locale="en", fallback_to_default=False
        )
        == "task.title"
    )


def test_translate_missing_key_and_display_behavior():
    assert translate("missing.key", locale="en", default="Fallback") == "Fallback"
    assert translate("missing.key", locale="en") == "missing.key"
    # zh-CN 的错误不使用 catalog；fallback_to_default=False 不回退。
    assert "errors.invalid_language" in _load_catalog("en.json")
    assert "errors.invalid_language" not in _load_catalog("zh-CN.json")
    assert (
        translate(
            "errors.invalid_language",
            locale="zh-CN",
            fallback_to_default=False,
            language="fr",
        )
        == "errors.invalid_language"
    )
    assert translate_for_display("missing.key", locale="en") is None
    assert (
        translate_for_display("errors.invalid_language", locale="en", language="fr")
        == "Unsupported language: fr"
    )


def test_api_error_handler_localizes_messages_by_request_language():
    known_error = ApiError(
        400, "invalid_language", "不支持的语言", params={"language": "fr"}
    )
    unknown_404 = ApiError(404, "nonexistent_code", "资源不存在")
    unknown_500 = ApiError(500, "nonexistent_server_code", "服务异常")

    with _language("zh-CN"):
        zh_body = json.loads(asyncio.run(api_error_handler(None, known_error)).body)
    assert zh_body["error"]["message"] == "不支持的语言"

    with _language("en"):
        en_known = json.loads(asyncio.run(api_error_handler(None, known_error)).body)
        en_404 = json.loads(asyncio.run(api_error_handler(None, unknown_404)).body)
        en_500 = json.loads(asyncio.run(api_error_handler(None, unknown_500)).body)
    assert en_known["error"]["message"] == "Unsupported language: fr"
    assert en_404["error"]["message"] == "The requested resource was not found"
    assert en_500["error"]["message"] == "Internal server error"
