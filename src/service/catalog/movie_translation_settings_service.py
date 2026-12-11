"""内置影片翻译配置单例服务（DB 存储，API/APS 实时生效）。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import toml
from loguru import logger
from peewee import IntegrityError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import (
    Settings,
    disable_persisted_plugin,
    settings_write_lock,
)
from src.model import (
    DEFAULT_TRANSLATION_API_TYPE,
    DEFAULT_TRANSLATION_BASE_URL,
    DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
    DEFAULT_TRANSLATION_MODEL,
    DEFAULT_TRANSLATION_REASONING_EFFORT,
    DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
    MovieTranslationSettings,
    get_database,
)
from src.schema.system.movie_translation import (
    MovieTranslationSettingsResource,
    MovieTranslationSettingsUpdateRequest,
    MovieTranslationTestRequest,
    TranslationApiType,
    TranslationReasoningEffort,
)

DEEPSEEK_API_HOST = "api.deepseek.com"
LEGACY_TRANSLATE_PLUGIN_ID = "sakuramedia_movie_scrape_translate"
_ENDPOINT_SUFFIXES = ("/chat/completions", "/responses")
_VALID_API_TYPES: frozenset[str] = frozenset({"chat_completions", "responses"})
_VALID_REASONING_EFFORTS: frozenset[str] = frozenset(
    {"none", "low", "medium", "high", "max", "auto"}
)
_MAX_API_KEY_LENGTH = 512
_MAX_BASE_URL_LENGTH = 1024
_MAX_MODEL_LENGTH = 255


@dataclass(frozen=True)
class EffectiveTranslationConfig:
    enabled: bool
    api_key: str
    base_url: str
    model: str
    api_type: TranslationApiType
    reasoning_effort: TranslationReasoningEffort
    timeout_seconds: float
    min_release_year: int | None


_DEFAULT_EFFECTIVE_CONFIG = EffectiveTranslationConfig(
    enabled=False,
    api_key="",
    base_url=DEFAULT_TRANSLATION_BASE_URL,
    model=DEFAULT_TRANSLATION_MODEL,
    api_type=DEFAULT_TRANSLATION_API_TYPE,
    reasoning_effort=DEFAULT_TRANSLATION_REASONING_EFFORT,
    timeout_seconds=float(DEFAULT_TRANSLATION_TIMEOUT_SECONDS),
    min_release_year=DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
)


def seed_default_movie_translation_settings(database=None) -> None:
    """初始化内置翻译设置单例（id = 1）。"""
    db = database or get_database()
    with db.atomic():
        if (
            MovieTranslationSettings.select(MovieTranslationSettings.id)
            .where(MovieTranslationSettings.id == 1)
            .exists()
        ):
            return
        now = utc_now_for_db()
        try:
            MovieTranslationSettings.create(
                id=1,
                enabled=False,
                api_key="",
                base_url=DEFAULT_TRANSLATION_BASE_URL,
                model=DEFAULT_TRANSLATION_MODEL,
                api_type=DEFAULT_TRANSLATION_API_TYPE,
                reasoning_effort=DEFAULT_TRANSLATION_REASONING_EFFORT,
                timeout_seconds=DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
                min_release_year=DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
                created_at=now,
                updated_at=now,
            )
        except IntegrityError:
            pass


def _get_or_create_row(*, for_update: bool = False) -> MovieTranslationSettings:
    query = MovieTranslationSettings.select().where(MovieTranslationSettings.id == 1)
    if for_update:
        query = query.for_update()
    row = query.get_or_none()
    if row is not None:
        return row
    now = utc_now_for_db()
    try:
        return MovieTranslationSettings.create(
            id=1,
            enabled=False,
            api_key="",
            base_url=DEFAULT_TRANSLATION_BASE_URL,
            model=DEFAULT_TRANSLATION_MODEL,
            api_type=DEFAULT_TRANSLATION_API_TYPE,
            reasoning_effort=DEFAULT_TRANSLATION_REASONING_EFFORT,
            timeout_seconds=DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
            min_release_year=DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
            created_at=now,
            updated_at=now,
        )
    except IntegrityError:
        retry = MovieTranslationSettings.select().where(
            MovieTranslationSettings.id == 1
        )
        if for_update:
            retry = retry.for_update()
        return retry.get()


def _normalize_and_validate_base_url(raw_url: str, *, required: bool) -> str:
    url = (raw_url or "").strip()
    if not url:
        if required:
            raise ApiError(
                422, "invalid_translation_settings", "翻译服务地址不能为空"
            )
        return ""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ApiError(
            422,
            "invalid_translation_settings",
            "翻译服务地址必须是 http(s) 服务根地址",
        )
    if parsed.username or parsed.password:
        raise ApiError(
            422, "invalid_translation_settings", "翻译服务地址不能包含凭据"
        )
    if parsed.query or parsed.fragment:
        raise ApiError(
            422,
            "invalid_translation_settings",
            "翻译服务地址不能包含查询参数或片段",
        )
    normalized_path = parsed.path.rstrip("/")
    if normalized_path.endswith(_ENDPOINT_SUFFIXES):
        raise ApiError(
            422,
            "invalid_translation_settings",
            "请填写服务根地址，不要包含 /chat/completions 或 /responses",
        )
    if normalized_path == "/v1":
        url = url.rstrip("/")[:-3]
    return url.rstrip("/")


def _validate_effective_config(
    *,
    enabled: bool,
    api_key: str,
    base_url: str,
    model: str,
    api_type: str,
    reasoning_effort: str,
    timeout_seconds: float,
    min_release_year: int | None,
    require_target: bool,
) -> EffectiveTranslationConfig:
    if api_type not in _VALID_API_TYPES:
        raise ApiError(
            422, "invalid_translation_settings", f"不支持的 API 类型: {api_type}"
        )
    if reasoning_effort not in _VALID_REASONING_EFFORTS:
        raise ApiError(
            422,
            "invalid_translation_settings",
            f"不支持的思考强度: {reasoning_effort}",
        )
    if not (0 < timeout_seconds <= 300):
        raise ApiError(
            422, "invalid_translation_settings", "翻译超时必须在 (0, 300] 秒之间"
        )
    if min_release_year is not None and not (1950 <= min_release_year <= 2100):
        raise ApiError(
            422,
            "invalid_translation_settings",
            "最早发行年份必须在 1950 到 2100 之间",
        )
    normalized_url = _normalize_and_validate_base_url(
        base_url, required=enabled or require_target
    )
    cleaned_model = (model or "").strip()
    cleaned_key = (api_key or "").strip()
    if (enabled or require_target) and not cleaned_model:
        raise ApiError(
            422, "invalid_translation_settings", "翻译模型不能为空"
        )
    hostname = (urlsplit(normalized_url).hostname or "").lower()
    if (enabled or require_target) and hostname == DEEPSEEK_API_HOST and not cleaned_key:
        raise ApiError(
            422, "invalid_translation_settings", "使用 DeepSeek 服务时请填写 API 密钥"
        )
    return EffectiveTranslationConfig(
        enabled=enabled,
        api_key=cleaned_key,
        base_url=normalized_url,
        model=cleaned_model,
        api_type=api_type,  # type: ignore[arg-type]
        reasoning_effort=reasoning_effort,  # type: ignore[arg-type]
        timeout_seconds=float(timeout_seconds),
        min_release_year=min_release_year,
    )


def get_effective_config() -> EffectiveTranslationConfig:
    row = _get_or_create_row()
    return EffectiveTranslationConfig(
        enabled=bool(row.enabled),
        api_key=(row.api_key or "").strip(),
        base_url=(row.base_url or DEFAULT_TRANSLATION_BASE_URL).strip(),
        model=(row.model or DEFAULT_TRANSLATION_MODEL).strip(),
        api_type=(
            row.api_type
            if row.api_type in _VALID_API_TYPES
            else DEFAULT_TRANSLATION_API_TYPE
        ),  # type: ignore[arg-type]
        reasoning_effort=(
            row.reasoning_effort
            if row.reasoning_effort in _VALID_REASONING_EFFORTS
            else DEFAULT_TRANSLATION_REASONING_EFFORT
        ),  # type: ignore[arg-type]
        timeout_seconds=float(row.timeout_seconds or DEFAULT_TRANSLATION_TIMEOUT_SECONDS),
        min_release_year=row.min_release_year,
    )


def build_test_config(
    payload: MovieTranslationTestRequest | None = None,
) -> EffectiveTranslationConfig:
    current = get_effective_config()
    if payload is None:
        return _validate_effective_config(
            enabled=current.enabled,
            api_key=current.api_key,
            base_url=current.base_url,
            model=current.model,
            api_type=current.api_type,
            reasoning_effort=current.reasoning_effort,
            timeout_seconds=current.timeout_seconds,
            min_release_year=current.min_release_year,
            require_target=True,
        )
    base_url = payload.base_url if payload.base_url is not None else current.base_url
    hostname = (urlsplit(base_url.strip()).hostname or "").lower()
    reasoning_effort = payload.reasoning_effort
    if reasoning_effort is None:
        if (
            payload.base_url is not None
            and hostname != DEEPSEEK_API_HOST
            and current.reasoning_effort == "none"
        ):
            reasoning_effort = "auto"
        else:
            reasoning_effort = current.reasoning_effort
    return _validate_effective_config(
        enabled=True,
        api_key=payload.api_key if payload.api_key is not None else current.api_key,
        base_url=base_url,
        model=payload.model if payload.model is not None else current.model,
        api_type=payload.api_type if payload.api_type is not None else current.api_type,
        reasoning_effort=reasoning_effort,
        timeout_seconds=(
            payload.timeout_seconds
            if payload.timeout_seconds is not None
            else current.timeout_seconds
        ),
        min_release_year=current.min_release_year,
        require_target=True,
    )


def _to_resource(row: MovieTranslationSettings) -> MovieTranslationSettingsResource:
    return MovieTranslationSettingsResource(
        enabled=bool(row.enabled),
        has_api_key=bool((row.api_key or "").strip()),
        base_url=(row.base_url or DEFAULT_TRANSLATION_BASE_URL).strip(),
        model=(row.model or DEFAULT_TRANSLATION_MODEL).strip(),
        api_type=(
            row.api_type
            if row.api_type in _VALID_API_TYPES
            else DEFAULT_TRANSLATION_API_TYPE
        ),  # type: ignore[arg-type]
        reasoning_effort=(
            row.reasoning_effort
            if row.reasoning_effort in _VALID_REASONING_EFFORTS
            else DEFAULT_TRANSLATION_REASONING_EFFORT
        ),  # type: ignore[arg-type]
        timeout_seconds=float(row.timeout_seconds or DEFAULT_TRANSLATION_TIMEOUT_SECONDS),
        min_release_year=row.min_release_year,
        updated_at=row.updated_at,
    )


def get_resource() -> MovieTranslationSettingsResource:
    return _to_resource(_get_or_create_row())


def _save_effective_config(
    row: MovieTranslationSettings,
    config: EffectiveTranslationConfig,
) -> None:
    row.enabled = config.enabled
    row.api_key = config.api_key
    row.base_url = config.base_url
    row.model = config.model
    row.api_type = config.api_type
    row.reasoning_effort = config.reasoning_effort
    row.timeout_seconds = config.timeout_seconds
    row.min_release_year = config.min_release_year
    row.save(
        only=[
            MovieTranslationSettings.enabled,
            MovieTranslationSettings.api_key,
            MovieTranslationSettings.base_url,
            MovieTranslationSettings.model,
            MovieTranslationSettings.api_type,
            MovieTranslationSettings.reasoning_effort,
            MovieTranslationSettings.timeout_seconds,
            MovieTranslationSettings.min_release_year,
        ]
    )


def _matches_effective_config(
    row: MovieTranslationSettings,
    config: EffectiveTranslationConfig,
) -> bool:
    return (
        bool(row.enabled) == config.enabled
        and (row.api_key or "").strip() == config.api_key
        and (row.base_url or "").strip() == config.base_url
        and (row.model or "").strip() == config.model
        and (row.api_type or DEFAULT_TRANSLATION_API_TYPE) == config.api_type
        and (row.reasoning_effort or DEFAULT_TRANSLATION_REASONING_EFFORT)
        == config.reasoning_effort
        and float(row.timeout_seconds or DEFAULT_TRANSLATION_TIMEOUT_SECONDS)
        == config.timeout_seconds
        and row.min_release_year == config.min_release_year
    )


def _load_legacy_plugin_state() -> tuple[bool, dict[str, Any] | None]:
    """读取 config.toml 中旧翻译插件的启用状态与私有配置；未配置时返回 (False, None)。"""
    path = Path(Settings.model_config["toml_file"])
    if not path.is_file():
        return False, None
    try:
        values = toml.load(path)
    except (OSError, toml.TomlDecodeError) as exc:
        logger.warning(
            "读取配置文件失败，跳过旧翻译插件配置迁移 path={} error={}",
            path,
            exc,
        )
        return False, None

    plugins_section = values.get("plugins")
    if not isinstance(plugins_section, dict):
        return False, None

    enabled_list = plugins_section.get("enabled")
    was_enabled = (
        isinstance(enabled_list, list)
        and LEGACY_TRANSLATE_PLUGIN_ID in enabled_list
    )

    settings_section = plugins_section.get("settings")
    raw_plugin_settings = (
        settings_section.get(LEGACY_TRANSLATE_PLUGIN_ID)
        if isinstance(settings_section, dict)
        else None
    )
    if raw_plugin_settings is not None and not isinstance(raw_plugin_settings, dict):
        logger.warning(
            "旧翻译插件配置格式异常，已忽略其字段值 plugin_id={}",
            LEGACY_TRANSLATE_PLUGIN_ID,
        )
        raw_plugin_settings = None
    return was_enabled, raw_plugin_settings


def _build_migrated_config(
    raw_settings: Mapping[str, Any],
    *,
    plugin_enabled: bool,
) -> EffectiveTranslationConfig:
    """将旧插件配置映射为内置翻译配置；字段非法时回退默认值并保持关闭，防止错发密钥。"""
    force_disable = False

    def _warn_fallback(field_name: str, reason: str, *, disable: bool = True) -> None:
        nonlocal force_disable
        logger.warning(
            "旧翻译插件 {} {}，已回退默认值{}",
            field_name,
            reason,
            "并保持关闭" if disable else "",
        )
        if disable:
            force_disable = True

    raw_enabled = raw_settings.get("translation_enabled", False)
    if isinstance(raw_enabled, bool):
        translation_enabled = raw_enabled
    else:
        _warn_fallback("translation_enabled", "值非法")
        translation_enabled = False

    raw_api_key = raw_settings.get("api_key", "")
    if isinstance(raw_api_key, str) and len(raw_api_key.strip()) <= _MAX_API_KEY_LENGTH:
        api_key = raw_api_key.strip()
    else:
        _warn_fallback("api_key", "值非法或超长")
        api_key = ""

    raw_base_url = raw_settings.get("base_url")
    base_url = DEFAULT_TRANSLATION_BASE_URL
    if raw_base_url is not None:
        if not isinstance(raw_base_url, str):
            _warn_fallback("base_url", "类型非法")
        elif not raw_base_url.strip():
            if translation_enabled:
                _warn_fallback("base_url", "启用时为空")
        else:
            try:
                normalized_url = _normalize_and_validate_base_url(
                    raw_base_url, required=False
                )
                if len(normalized_url) > _MAX_BASE_URL_LENGTH:
                    raise ApiError(422, "invalid_translation_settings", "翻译服务地址超长")
                base_url = normalized_url
            except ApiError as exc:
                _warn_fallback("base_url", f"校验失败({exc.message})")

    raw_model = raw_settings.get("model")
    model = DEFAULT_TRANSLATION_MODEL
    if raw_model is not None:
        if not isinstance(raw_model, str) or len(raw_model.strip()) > _MAX_MODEL_LENGTH:
            _warn_fallback("model", "非法或超长")
        elif not raw_model.strip():
            if translation_enabled:
                _warn_fallback("model", "启用时为空")
        else:
            model = raw_model.strip()

    raw_api_type = raw_settings.get("api_type")
    api_type = DEFAULT_TRANSLATION_API_TYPE
    if raw_api_type is not None:
        if isinstance(raw_api_type, str) and raw_api_type.strip() in _VALID_API_TYPES:
            api_type = raw_api_type.strip()
        else:
            _warn_fallback("api_type", "值非法")

    # 与旧插件一致：非 DeepSeek 服务且未显式指定思考强度时按 auto 处理，避免 400。
    hostname = (urlsplit(base_url).hostname or "").lower()
    reasoning_effort = (
        DEFAULT_TRANSLATION_REASONING_EFFORT
        if hostname == DEEPSEEK_API_HOST
        else "auto"
    )
    raw_effort = raw_settings.get("reasoning_effort")
    if raw_effort is not None:
        if isinstance(raw_effort, str) and raw_effort.strip() in _VALID_REASONING_EFFORTS:
            reasoning_effort = raw_effort.strip()
        else:
            _warn_fallback("reasoning_effort", "值非法")

    raw_timeout = raw_settings.get("translation_timeout_seconds")
    timeout_seconds = DEFAULT_TRANSLATION_TIMEOUT_SECONDS
    if raw_timeout is not None:
        if (
            isinstance(raw_timeout, (int, float))
            and not isinstance(raw_timeout, bool)
            and math.isfinite(raw_timeout)
            and 0 < float(raw_timeout) <= 300
        ):
            timeout_seconds = float(raw_timeout)
        else:
            _warn_fallback("translation_timeout_seconds", "值非法", disable=False)

    validate_args = {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "api_type": api_type,
        "reasoning_effort": reasoning_effort,
        "timeout_seconds": timeout_seconds,
        "min_release_year": DEFAULT_TRANSLATION_MIN_RELEASE_YEAR,
        "require_target": False,
    }
    desired_enabled = plugin_enabled and translation_enabled and not force_disable
    try:
        return _validate_effective_config(enabled=desired_enabled, **validate_args)
    except ApiError as exc:
        logger.warning(
            "旧翻译插件配置未通过启用校验，已保留字段并保持关闭 reason={}",
            exc.message,
        )
        return _validate_effective_config(enabled=False, **validate_args)


def migrate_legacy_translate_plugin_settings(database=None) -> bool:
    """一次性迁移旧翻译插件配置至内置设置，并停用旧插件以防双任务并发冲突。"""
    with settings_write_lock():
        was_enabled, raw_settings = _load_legacy_plugin_state()
        if not was_enabled and not raw_settings:
            return False

        db = database or get_database()
        if "movie_translation_settings" not in db.get_tables():
            return False

        migrated_settings = False
        migrated_enabled = False
        with db.bind_ctx(
            [MovieTranslationSettings], bind_refs=False, bind_backrefs=False
        ):
            if raw_settings:
                with db.atomic():
                    row = _get_or_create_row(for_update=True)
                    if _matches_effective_config(row, _DEFAULT_EFFECTIVE_CONFIG):
                        migrated = _build_migrated_config(
                            raw_settings, plugin_enabled=was_enabled
                        )
                        if not _matches_effective_config(row, migrated):
                            _save_effective_config(row, migrated)
                            migrated_settings = True
                            migrated_enabled = migrated.enabled
                    else:
                        logger.info(
                            "内置翻译配置已存在自定义值，保留现状并跳过旧插件字段覆盖 plugin_id={}",
                            LEGACY_TRANSLATE_PLUGIN_ID,
                        )

        disabled_plugin = False
        if was_enabled:
            try:
                disabled_plugin = disable_persisted_plugin(LEGACY_TRANSLATE_PLUGIN_ID)
            except (OSError, toml.TomlDecodeError) as exc:
                logger.warning(
                    "停用旧翻译插件写盘失败，请在插件管理页手动停用 plugin_id={} error={}",
                    LEGACY_TRANSLATE_PLUGIN_ID,
                    exc,
                )

        if migrated_settings or disabled_plugin:
            logger.info(
                "旧翻译插件迁移完成 plugin_id={} migrated_settings={} builtin_enabled={} disabled_plugin={}",
                LEGACY_TRANSLATE_PLUGIN_ID,
                migrated_settings,
                migrated_enabled,
                disabled_plugin,
            )
            return True
        return False


def update(
    payload: MovieTranslationSettingsUpdateRequest,
) -> MovieTranslationSettingsResource:
    fields_set = payload.model_fields_set
    with get_database().atomic():
        row = _get_or_create_row(for_update=True)
        enabled = payload.enabled if "enabled" in fields_set and payload.enabled is not None else bool(row.enabled)
        api_key = (
            payload.api_key
            if "api_key" in fields_set and payload.api_key is not None
            else (row.api_key or "")
        )
        base_url = (
            payload.base_url
            if "base_url" in fields_set and payload.base_url is not None
            else (row.base_url or DEFAULT_TRANSLATION_BASE_URL)
        )
        model = (
            payload.model
            if "model" in fields_set and payload.model is not None
            else (row.model or DEFAULT_TRANSLATION_MODEL)
        )
        api_type = (
            payload.api_type
            if "api_type" in fields_set and payload.api_type is not None
            else (row.api_type or DEFAULT_TRANSLATION_API_TYPE)
        )
        reasoning_effort = (
            payload.reasoning_effort
            if "reasoning_effort" in fields_set and payload.reasoning_effort is not None
            else (row.reasoning_effort or DEFAULT_TRANSLATION_REASONING_EFFORT)
        )
        # 切换为非 DeepSeek 服务且用户未显式指定思考强度时，默认回退 auto 避免 400。
        hostname = (urlsplit(base_url.strip()).hostname or "").lower()
        if (
            "base_url" in fields_set
            and "reasoning_effort" not in fields_set
            and hostname != DEEPSEEK_API_HOST
            and reasoning_effort == "none"
        ):
            reasoning_effort = "auto"

        timeout_seconds = (
            payload.timeout_seconds
            if "timeout_seconds" in fields_set and payload.timeout_seconds is not None
            else float(row.timeout_seconds or DEFAULT_TRANSLATION_TIMEOUT_SECONDS)
        )
        min_release_year = (
            payload.min_release_year
            if "min_release_year" in fields_set
            else row.min_release_year
        )

        validated = _validate_effective_config(
            enabled=enabled,
            api_key=api_key,
            base_url=base_url,
            model=model,
            api_type=api_type,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            min_release_year=min_release_year,
            require_target=False,
        )

        _save_effective_config(row, validated)
        return _to_resource(row)
