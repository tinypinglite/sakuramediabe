import json
import os
import pathlib
import secrets
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlparse

import toml
from apscheduler.triggers.cron import CronTrigger
from loguru import logger
from pydantic import (
    BaseModel,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from src.common.constants import PLUGIN_ID_PATTERN

DEFAULT_SIGLIP2_INFERENCE_URL = "http://siglip2-embed:8080"


# 校验分档：
# - 无 context（默认，覆盖启动期 Settings() 从 toml 加载）：仅 warn 保留原值，避免存量非法配置让进程启动即崩。
# - context={"strict": True}（覆盖配置 API 写入路径）：直接 raise，阻止把非法值写入磁盘。
def _validation_is_strict(info: ValidationInfo | None) -> bool:
    if info is None:
        return False
    context = info.context
    if isinstance(context, dict):
        return bool(context.get("strict"))
    return False


def _check_http_url(value: str, label: str, info: ValidationInfo | None) -> str:
    parsed = urlparse((value or "").strip())
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return value
    message = f"{label} 必须是 http 或 https URL"
    if _validation_is_strict(info):
        raise ValueError(message)
    logger.warning("配置 {} 不是合法的 http/https URL（当前值={!r}），将原样保留使用", label, value)
    return value


class DatabaseEngine(str, Enum):
    POSTGRES = "postgres"


class Database(BaseModel):
    engine: DatabaseEngine = DatabaseEngine.POSTGRES
    url: str = "postgresql://sakuramedia:sakuramedia@postgres:5432/sakuramedia"


class Auth(BaseModel):
    username: str = "account"
    password: str = "account"
    # 空字符串作为“未初始化”哨兵：首次启动由 ensure_runtime_secrets() 生成随机值并落盘。
    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 30
    refresh_token_expire_minutes: int = 60 * 24 * 7
    # 同样首启自举并持久化；不再每次启动随机生成，避免重启后既有签名 URL 全部失效。
    file_signature_secret: str = ""


class Media(BaseModel):
    allowed_min_video_file_size: int = 268435456 # 256MB
    import_image_root_path: str = "/data/cache/assets"
    # 缩略图抽帧临时目录：未配置时默认落在 import_image_root_path/.tmp，避免写入容器 /tmp overlay2；
    # 宿主机若挂载了 tmpfs（如 /tmp/sakuramedia）可显式指向该路径以消除中转写盘。
    temp_dir: str | None = None
    # 片段产物独立存储根目录，部署时单独挂卷映射到本地。
    media_clip_root_path: str = "/data/media-clips"
    # 用户可圈选的片段最大时长（秒），仅约束区间长度，与切片生成耗时无关。
    media_clip_max_duration_seconds: int = 900

class Metadata(BaseModel):
    # 不再提供显式代理配置：所有外部站点请求统一跟随容器环境变量
    # HTTP_PROXY / HTTPS_PROXY / NO_PROXY 分流（httpx trust_env 默认开启）。
    gfriends_filetree_url: str = "https://cdn.jsdelivr.net/gh/xinxin8816/gfriends/Filetree.json"
    gfriends_cdn_base_url: str = "https://cdn.jsdelivr.net/gh/xinxin8816/gfriends"
    gfriends_filetree_cache_path: str = "/data/cache/gfriends/gfriends-filetree.json"
    # 镜像构建期下载的只读 seed；运行时缓存缺失时作为首启兜底。
    gfriends_bundled_filetree_path: str | None = (
        "/app/metadata-data/gfriends-filetree.json.gz"
    )
    gfriends_filetree_cache_ttl_hours: int = 24 * 7
    import_metadata_max_workers: int = 3

    @field_validator("gfriends_filetree_url", "gfriends_cdn_base_url")
    @classmethod
    def _check_gfriends_urls(cls, value: str, info: ValidationInfo) -> str:
        return _check_http_url(value, "gfriends URL", info)



class Plugins(BaseModel):
    """仓库内可信插件配置；插件必须出现在 enabled 中才会被导入。"""

    # 插件根目录：生产默认 /data/plugins；本地开发可指向 ./storage/plugins。
    root_dir: str = "/data/plugins"
    enabled: list[str] = Field(default_factory=list)
    # 互动数/评论是单来源能力：与元数据来源的顺序 fallback 分离。
    stats_source: str | None = None
    review_source: str | None = None
    job_crons: dict[str, dict[str, str]] = Field(default_factory=dict)
    settings: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("enabled")
    @classmethod
    def _validate_enabled_plugin_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("plugins.enabled 不允许包含重复插件 ID")
        for plugin_id in value:
            if not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
                raise ValueError(
                    f"插件 ID 只能包含小写字母、数字、下划线且必须以字母开头: {plugin_id}"
                )
        return value

    @field_validator("stats_source", "review_source")
    @classmethod
    def _validate_bound_plugin_ids(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not PLUGIN_ID_PATTERN.fullmatch(normalized):
            raise ValueError(
                f"绑定插件 ID 只能包含小写字母、数字、下划线且必须以字母开头: {value}"
            )
        return normalized

    @model_validator(mode="after")
    def _validate_plugin_config_namespaces(self):
        # 未启用插件允许保留配置，但配置命名空间本身仍必须是合法插件 ID。
        for section_name, section in (
            ("job_crons", self.job_crons),
            ("settings", self.settings),
        ):
            for plugin_id in section:
                if not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
                    raise ValueError(
                        f"plugins.{section_name} 包含非法插件 ID: {plugin_id}"
                    )
        return self


class Scheduler(BaseModel):
    enabled: bool = True
    worker_default_concurrency: int = Field(default=4, ge=1, le=32)
    log_dir: str = "/data/logs"
    actor_subscription_sync_cron: str = "0 2 * * *"
    subscribed_movie_auto_download_cron: str = "30 2 * * *"
    download_task_sync_cron: str = "* * * * *"
    download_task_auto_import_cron: str = "* * * * *"
    movie_stats_sync_cron: str = "0 5 * * *"
    media_file_hash_backfill_cron: str = "0 3 * * *"
    media_content_hash_backfill_cron: str = "15 3 * * *"
    # 115 使用整库远端清单对账；每天一次且 Provider 内部限速，避免逐条探测触发风控。
    media_file_scan_cron: str = "0 4 * * *"
    # 外部扫描库定时轮询到期检查（lightweight_poll，无到期库不记任务记录）。
    external_library_auto_scan_cron: str = "*/5 * * * *"
    # 在文件巡检之后认领孤儿时刻：巡检可能刚把媒体恢复为有效。
    media_point_claim_cron: str = "30 4 * * *"
    # 空跑只查 DB 不读盘，30 分钟一次足够；有新导入时缩略图会在同一活跃窗口内跟上。
    media_thumbnail_cron: str = "*/30 * * * *"
    strm_export_sync_cron: str = "0 6 * * *"
    movie_summary_backfill_cron: str = "0 4 * * *"
    movie_translation_cron: str = "30 4 * * *"
    image_search_index_cron: str = "*/5 * * * *"
    movie_similarity_recompute_cron: str = "30 3 * * *"
    moment_recommendation_generate_cron: str = "0 4 * * *"
    daily_recommendation_generate_cron: str = "0 5 * * *"
    activity_cleanup_cron: str = "30 5 * * *"
    # GFriends Filetree 缓存刷新：默认每周一 04:00，对齐 disk cache 默认 7 天 TTL。
    gfriends_filetree_refresh_cron: str = "0 4 * * 1"
    # 用户在任务中心手动关闭自动调度的 task_key 列表（覆盖内建与插件任务）。
    disabled_jobs: list[str] = Field(default_factory=list)
    # 活动中心保留期：每个 task_key 只保留最近 N 条运行记录，已读通知保留最近 N 天。
    # 具体语义见 ActivityCleanupService。
    activity_task_run_retention_per_key: int = 200
    activity_notification_read_retention_days: int = 3

    @field_validator("disabled_jobs")
    @classmethod
    def _normalize_disabled_jobs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in value:
            key = item.strip()
            if not key or key in seen:
                continue
            seen.add(key)
            normalized.append(key)
        return normalized

    @model_validator(mode="before")
    @classmethod
    def _validate_cron_expressions(cls, data, info: ValidationInfo):
        # 严格档（配置 API 写入）遇非法 cron 直接拒；宽松档（启动加载）仅 warn，避免存量非法 cron 让进程启动即崩，
        # 由 aps 进程装配时再报错更定位得到。
        if not isinstance(data, dict):
            return data
        strict = _validation_is_strict(info)
        for name, value in data.items():
            if not (isinstance(name, str) and name.endswith("_cron") and isinstance(value, str)):
                continue
            try:
                CronTrigger.from_crontab(value)
            except (ValueError, TypeError) as exc:
                if strict:
                    raise ValueError(f"{name} 不是合法的 cron 表达式: {value}") from exc
                logger.warning(
                    "scheduler.{} 不是合法的 cron 表达式（当前值={!r}）：{}；将原样保留，实际调度时可能失败",
                    name, value, exc,
                )
        return data



class Downloads(BaseModel):
    # 新片持续查询，老片连续未找到达到上限后进入 exhausted，等待用户显式重开。
    subscription_search_fresh_days: int = Field(default=90, ge=1)
    subscription_search_stale_attempt_limit: int = Field(default=3, ge=1)
    torznab_timeout_seconds: float = Field(default=60.0, gt=0)


class Logging(BaseModel):
    level: str = "INFO"


class ImageSearch(BaseModel):
    enabled: bool = False
    inference_base_url: str = DEFAULT_SIGLIP2_INFERENCE_URL
    # CPU 后端逐张推理，一批 16 张会串行跑满 16 次；30s 不足以覆盖，中途超时会让整批作废。
    inference_timeout_seconds: float = 120.0
    inference_connect_timeout_seconds: float = 3.0
    inference_api_key: str | None = None
    inference_batch_size: int = 16
    session_ttl_seconds: int = 600
    default_page_size: int = 20
    max_page_size: int = 100
    search_scan_batch_size: int = 100
    # 每轮每类图片最多各取这一批，任务会循环到两类队列都为空。
    index_upsert_batch_size: int = Field(default=500, ge=1)

    @field_validator("inference_base_url")
    @classmethod
    def _check_inference_base_url(cls, value: str, info: ValidationInfo) -> str:
        return _check_http_url(value, "inference_base_url", info)


class Qdrant(BaseModel):
    enabled: bool = False
    url: str = "http://qdrant:6333"
    api_key: str = ""

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str, info: ValidationInfo) -> str:
        return _check_http_url(value, "qdrant.url", info)


_DATA_CONFIG_PATH = Path('/data/config/config.toml')
if _DATA_CONFIG_PATH.exists():
    SETTINGS_TOML_PATH = _DATA_CONFIG_PATH
elif Path('/data').is_dir():
    # 容器内：/data 已挂载（entrypoint 会 mkdir -p /data/config）但配置文件缺失，
    # 仍以 /data/config/config.toml 为目标——缺文件时走纯默认值，再由 ensure_runtime_secrets() 自举写入。
    # 不回退到仓库内 config.toml，避免容器误读开发者本地配置。
    logger.warning("No config.toml at /data/config/config.toml; will bootstrap defaults and write secrets there.")
    SETTINGS_TOML_PATH = _DATA_CONFIG_PATH
else:
    # 本地开发：无 /data 目录，回退到仓库内 config.toml。
    logger.warning("No /data directory found, using repository config.toml path.")
    SETTINGS_TOML_PATH = pathlib.Path(__file__).parent / "config.toml"


class Settings(BaseSettings):
    database: Database = Field(default_factory=Database)
    auth: Auth = Field(default_factory=Auth)
    media: Media = Field(default_factory=Media)
    metadata: Metadata = Field(default_factory=Metadata)
    plugins: Plugins = Field(default_factory=Plugins)
    scheduler: Scheduler = Field(default_factory=Scheduler)
    downloads: Downloads = Field(default_factory=Downloads)
    logging: Logging = Field(default_factory=Logging)
    image_search: ImageSearch = Field(default_factory=ImageSearch)
    qdrant: Qdrant = Field(default_factory=Qdrant)
    enable_docs: bool = False

    model_config = SettingsConfigDict(
        toml_file=SETTINGS_TOML_PATH,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            TomlConfigSettingsSource(settings_cls),
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )


settings = Settings()
_SETTINGS_WRITE_LOCK = RLock()
_SETTINGS_RELOAD_HOOKS: list[Callable[[], None]] = []


def register_settings_reload_hook(hook: Callable[[], None]) -> None:
    """注册运行时配置刷新后的缓存清理钩子，避免配置层反向依赖上层服务。"""
    if hook not in _SETTINGS_RELOAD_HOOKS:
        _SETTINGS_RELOAD_HOOKS.append(hook)


@contextmanager
def settings_write_lock() -> Iterator[None]:
    """串行化进程内的配置读改写，避免局部 PATCH 相互覆盖。"""
    with _SETTINGS_WRITE_LOCK:
        yield


def load_persisted_settings() -> Settings:
    """从当前 TOML 创建配置快照；读改写调用方须持有 settings_write_lock。"""
    return Settings()


def refresh_runtime_settings(new_settings: Settings) -> None:
    for field_name in Settings.model_fields:
        setattr(settings, field_name, getattr(new_settings, field_name))
    for hook in tuple(_SETTINGS_RELOAD_HOOKS):
        hook()


def _build_persistable_settings(settings_to_persist: Settings) -> dict[str, Any]:
    # file_signature_secret 现在是首启自举的持久化字段，正常写盘，不再排除。
    return json.loads(settings_to_persist.model_dump_json())


def _atomic_write_toml(settings_path: Path, payload: dict[str, Any]) -> None:
    """同目录临时文件落盘 + fsync + replace，避免进程重启时读到半截 TOML。"""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(settings_path.stat().st_mode) if settings_path.exists() else None
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=settings_path.parent,
            prefix=f".{settings_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            file.write(toml.dumps(payload))
            file.flush()
            os.fsync(file.fileno())
        if mode is not None:
            temporary_path.chmod(mode)
        os.replace(temporary_path, settings_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def persist_settings(new_settings: Settings) -> bool:
    """原子写入配置文件，不改变当前进程的 settings 快照。"""
    with settings_write_lock():
        serializable_settings = _build_persistable_settings(new_settings)
        settings_path = Path(Settings.model_config["toml_file"])
        _atomic_write_toml(settings_path, serializable_settings)
    return True


def update_settings(new_settings: Settings) -> bool:
    """兼容插件管理器：只更新 plugins 段，并同步当前进程的插件配置。"""
    with settings_write_lock():
        # 插件管理器持有的 settings 可能早于普通配置 PATCH；以磁盘为底只覆盖 plugins，
        # 防止安装/配置插件时把尚未重启的普通配置写回旧值。
        persisted_settings = load_persisted_settings()
        persisted_settings.plugins = new_settings.plugins.model_copy(deep=True)
        persist_settings(persisted_settings)

        # 保持普通配置的运行时旧快照，仅让插件配置沿用原有即时可见行为。
        settings.plugins = new_settings.plugins.model_copy(deep=True)
        for hook in tuple(_SETTINGS_RELOAD_HOOKS):
            hook()
    return True


def update_job_schedule(
    *,
    task_key: str,
    cron_setting: str | None = None,
    plugin_id: str | None = None,
    cron_expr: str | None = None,
    schedule_enabled: bool | None = None,
) -> None:
    """只更新单个任务的 cron 与自动调度开关；落盘成功后再更新内存，避免提前激活未重启的 config 改动。"""
    with settings_write_lock():
        persisted = load_persisted_settings()
        if cron_expr is not None:
            if plugin_id is not None:
                persisted.plugins.job_crons = {
                    **persisted.plugins.job_crons,
                    plugin_id: {
                        **persisted.plugins.job_crons.get(plugin_id, {}),
                        task_key: cron_expr,
                    },
                }
            elif cron_setting is not None:
                setattr(persisted.scheduler, cron_setting, cron_expr)
            else:
                raise ValueError(f"任务缺少 cron 配置目标 task_key={task_key}")

        if schedule_enabled is not None:
            if schedule_enabled:
                persisted.scheduler.disabled_jobs = [
                    item for item in persisted.scheduler.disabled_jobs if item != task_key
                ]
            elif task_key not in persisted.scheduler.disabled_jobs:
                persisted.scheduler.disabled_jobs = [
                    *persisted.scheduler.disabled_jobs,
                    task_key,
                ]

        persist_settings(persisted)

        if cron_expr is not None:
            if plugin_id is not None:
                settings.plugins.job_crons = {
                    **settings.plugins.job_crons,
                    plugin_id: {
                        **settings.plugins.job_crons.get(plugin_id, {}),
                        task_key: cron_expr,
                    },
                }
            elif cron_setting is not None:
                setattr(settings.scheduler, cron_setting, cron_expr)
        if schedule_enabled is not None:
            settings.scheduler.disabled_jobs = list(persisted.scheduler.disabled_jobs)


# 视为“未初始化/不安全”的 secret_key 值：空、示例占位、历史硬编码默认值，命中即重新生成。
_INSECURE_SECRET_KEYS = {"", "replace-with-a-random-secret-key", "98765432178965437"}


def _ensure_auth_secrets() -> dict[str, str]:
    """把缺失/不安全的鉴权密钥生成随机值并写回内存全局 settings，返回本次生成的字段。"""
    updates: dict[str, str] = {}
    if settings.auth.secret_key in _INSECURE_SECRET_KEYS:
        updates["secret_key"] = secrets.token_urlsafe(48)
    if not settings.auth.file_signature_secret:
        updates["file_signature_secret"] = secrets.token_urlsafe(32)
    for field_name, value in updates.items():
        setattr(settings.auth, field_name, value)
    return updates


def disable_persisted_plugin(plugin_id: str) -> bool:
    """从持久化 config.toml 的 plugins.enabled 中移除指定插件并同步运行时快照。"""
    with settings_write_lock():
        path = Path(Settings.model_config["toml_file"])
        if not path.is_file():
            return False
        values = toml.load(path)
        plugins_section = values.get("plugins")
        if not isinstance(plugins_section, dict):
            return False
        enabled = plugins_section.get("enabled")
        if not isinstance(enabled, list) or plugin_id not in enabled:
            return False
        plugins_section["enabled"] = [item for item in enabled if item != plugin_id]
        _atomic_write_toml(path, values)
        if plugin_id in settings.plugins.enabled:
            settings.plugins.enabled = [
                item for item in settings.plugins.enabled if item != plugin_id
            ]
        return True


def initialize_optional_services(*, existing_deployment: bool) -> None:
    """为旧配置补写可选服务开关，只补缺失键，重复执行保留用户选择。"""
    with settings_write_lock():
        path = Path(Settings.model_config["toml_file"])
        values = toml.load(path) if path.exists() else {}
        if not values and not existing_deployment:
            return
        changed = False
        for section in ("qdrant", "image_search"):
            config = values.setdefault(section, {})
            if "enabled" not in config:
                config["enabled"] = existing_deployment
                changed = True
        if not changed:
            return
        _atomic_write_toml(path, values)
        for section in ("qdrant", "image_search"):
            getattr(settings, section).enabled = values[section]["enabled"]


def ensure_runtime_config(*, existing_deployment: bool = False) -> bool:
    """首次启动自举运行配置，幂等返回是否发生写盘。"""
    with settings_write_lock():
        secret_updates = _ensure_auth_secrets()
        settings_path = Path(Settings.model_config["toml_file"])
        file_missing_or_empty = (
            not settings_path.exists()
            or not settings_path.read_text(encoding="utf-8").strip()
        )

        if file_missing_or_empty:
            default_settings = Settings()
            default_settings.auth.secret_key = settings.auth.secret_key
            default_settings.auth.file_signature_secret = settings.auth.file_signature_secret
            if existing_deployment:
                default_settings.qdrant.enabled = True
                default_settings.image_search.enabled = True
            _atomic_write_toml(settings_path, _build_persistable_settings(default_settings))
            logger.info("Bootstrapped full default config with generated secrets at {}", settings_path)
            return True

        existing_config: dict[str, Any] = toml.load(settings_path)
        if not secret_updates:
            return False

        existing_config.setdefault("auth", {}).update(secret_updates)
        _atomic_write_toml(settings_path, existing_config)
        logger.info("Persisted generated auth secrets: {}", ", ".join(sorted(secret_updates)))
        return True
