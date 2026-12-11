"""内置影片翻译配置单例服务（DB 存储，API/APS 实时生效）。"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from peewee import IntegrityError

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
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
_ENDPOINT_SUFFIXES = ("/chat/completions", "/responses")
_VALID_API_TYPES: frozenset[str] = frozenset({"chat_completions", "responses"})
_VALID_REASONING_EFFORTS: frozenset[str] = frozenset(
    {"none", "low", "medium", "high", "max", "auto"}
)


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

        row.enabled = validated.enabled
        row.api_key = validated.api_key
        row.base_url = validated.base_url
        row.model = validated.model
        row.api_type = validated.api_type
        row.reasoning_effort = validated.reasoning_effort
        row.timeout_seconds = validated.timeout_seconds
        row.min_release_year = validated.min_release_year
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
        return _to_resource(row)
