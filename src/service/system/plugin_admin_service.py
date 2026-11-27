"""插件管理应用服务：上传安装/升级、删除防护、单插件绑定、配置读写、测试与应用重启。"""

from __future__ import annotations

import http.client
import os
import shutil
import time
import uuid
import xmlrpc.client
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from src.common.errors import ApiError
from src.common.runtime_identity import BOOT_ID
from src.config.config import (
    Settings,
    load_persisted_settings,
    settings,
    update_settings,
)
from src.i18n import translate
from src.i18n.text import resolve_text
from src.model import DownloadClient, Media, MediaLibrary
from src.plugins.dependencies import sync_plugin_dependencies
from src.plugins.installer import MAX_ARCHIVE_BYTES
from src.plugins.loader import PluginLoadError, check_plugin_dir
from src.plugins.manager import PluginManager, PluginSettingsValidationError
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_EXTENSION_KEY,
    MEDIA_PROVIDER_REGISTRY,
)
from src.schema.system.plugins import (
    PluginBindingResource,
    PluginBindingSourceResource,
    PluginBindingUpdateResource,
    PluginDetailResource,
    PluginInstallResponse,
    PluginSettingsResource,
    PluginSettingsUpdateResource,
    PluginSummaryResource,
    PluginTestResultResource,
    StatsFieldResource,
)
from src.service.catalog.plugin_sources import (
    MovieReviewSourceService,
    MovieStatsSourceService,
)
from src.service.system.plugin_test_service import (
    PluginTestCapabilityUnsupported,
    PluginTestService,
    PluginTestUnavailable,
)

_UPLOAD_STALE_SECONDS = 24 * 3600


class PluginInUseError(ValueError):
    """媒体提供方插件仍被已有媒体库引用。"""

    def __init__(
        self,
        *,
        plugin_id: str,
        provider_keys: tuple[str, ...],
        library_ids: list[int],
        media_count: int,
        download_client_count: int,
    ) -> None:
        self.details = {
            "plugin_id": plugin_id,
            "provider_keys": list(provider_keys),
            "library_ids": library_ids,
            "media_count": media_count,
            "download_client_count": download_client_count,
        }
        super().__init__(
            f"插件仍被 {len(library_ids)} 个媒体库引用"
            f"（{media_count} 个媒体、{download_client_count} 个下载客户端），无法删除；"
            "请先迁移或删除相关媒体库。"
        )


class PluginBindingInUseError(ValueError):
    """插件仍绑定为统计或评论来源。"""

    def __init__(self, *, plugin_id: str, capabilities: tuple[str, ...]) -> None:
        self.details = {
            "plugin_id": plugin_id,
            "capabilities": list(capabilities),
        }
        super().__init__(
            f"插件仍绑定为 {', '.join(capabilities)} 来源，无法删除；请先解除绑定。"
        )


class PluginRemovalService:
    """删除插件前检查媒体库引用与统计/评论来源绑定。"""

    @classmethod
    def remove(cls, plugin_id: str) -> None:
        manager = PluginManager()
        cls._ensure_not_in_use(manager, plugin_id)
        manager.remove(plugin_id)

    @classmethod
    def _ensure_not_in_use(cls, manager: PluginManager, plugin_id: str) -> None:
        bound_capabilities = tuple(
            capability
            for capability, bound_plugin_id in (
                ("stats", settings.plugins.stats_source),
                ("review", settings.plugins.review_source),
            )
            if bound_plugin_id == plugin_id
        )
        if bound_capabilities:
            raise PluginBindingInUseError(
                plugin_id=plugin_id,
                capabilities=bound_capabilities,
            )
        provider_keys = cls._provider_keys(manager, plugin_id)
        if not provider_keys:
            return
        libraries = list(
            MediaLibrary.select(MediaLibrary.id).where(
                MediaLibrary.provider_key.in_(provider_keys)
            )
        )
        if not libraries:
            return
        library_ids = [int(library.id) for library in libraries]
        media_count = Media.select().where(Media.library.in_(library_ids)).count()
        download_client_count = (
            DownloadClient.select()
            .where(DownloadClient.library.in_(library_ids))
            .count()
        )
        raise PluginInUseError(
            plugin_id=plugin_id,
            provider_keys=provider_keys,
            library_ids=library_ids,
            media_count=media_count,
            download_client_count=download_client_count,
        )

    @staticmethod
    def _provider_keys(manager: PluginManager, plugin_id: str) -> tuple[str, ...]:
        active_keys = MEDIA_PROVIDER_REGISTRY.provider_keys_for_plugin(plugin_id)
        if active_keys:
            return active_keys
        try:
            registration = check_plugin_dir(
                plugin_dir=manager.root_dir / plugin_id,
                plugin_settings=settings.plugins,
            )
        except (OSError, PluginLoadError, ValueError):
            return ()
        return tuple(
            sorted(
                str(extension.data.provider_key)
                for extension in registration.extensions
                if extension.key == MEDIA_PROVIDER_EXTENSION_KEY
            )
        )


class PluginBindingService:
    """统计/评论单插件绑定的查询与配置写入。"""

    @staticmethod
    def _binding_source_resource(
        plugin_id: str,
        name: str,
        name_i18n: dict[str, str],
    ) -> PluginBindingSourceResource:
        return PluginBindingSourceResource(
            plugin_id=plugin_id,
            display_name=resolve_text(name, name_i18n),
        )

    @classmethod
    def describe(cls) -> PluginBindingResource:
        stats_sources = list(MovieStatsSourceService.enabled_sources())
        review_sources = list(MovieReviewSourceService.available_sources())
        stats_source = settings.plugins.stats_source
        review_source = settings.plugins.review_source

        stats_entry = next(
            (item for item in stats_sources if item[0] == stats_source),
            None,
        )
        review_entry = next(
            (item for item in review_sources if item[0] == review_source),
            None,
        )
        fields_by_key = {
            field.key: field for field in MovieStatsSourceService.legacy_fields()
        }
        if stats_entry is not None:
            fields_by_key.update({field.key: field for field in stats_entry[3].fields})

        return PluginBindingResource(
            stats_source=stats_source,
            review_source=review_source,
            stats_source_available=bool(stats_source and stats_entry),
            review_source_available=bool(review_source and review_entry),
            stats_source_display_name=(
                resolve_text(stats_entry[1], stats_entry[2]) or None
                if stats_entry is not None
                else None
            ),
            review_source_display_name=(
                resolve_text(review_entry[1], review_entry[2]) or None
                if review_entry is not None
                else None
            ),
            stats_fields=[
                StatsFieldResource(
                    key=field.key,
                    label=resolve_text(field.key, field.label_i18n),
                    value_type=field.value_type,
                    min=field.min,
                    max=field.max,
                    unit=field.unit,
                )
                for field in fields_by_key.values()
            ],
            heat_version=stats_entry[3].heat_version if stats_entry is not None else None,
            available_stats_sources=[
                cls._binding_source_resource(plugin_id, name, dict(name_i18n))
                for plugin_id, name, name_i18n, _source in stats_sources
            ],
            available_review_sources=[
                cls._binding_source_resource(plugin_id, name, dict(name_i18n))
                for plugin_id, name, name_i18n, _source in review_sources
            ],
        )

    @classmethod
    def update(
        cls,
        *,
        stats_source: str | None,
        review_source: str | None,
    ) -> PluginBindingUpdateResource:
        stats_ids = {
            plugin_id for plugin_id, _name, _i18n, _src in MovieStatsSourceService.enabled_sources()
        }
        review_ids = {
            plugin_id
            for plugin_id, _name, _i18n, _src in MovieReviewSourceService.available_sources()
        }
        if stats_source is not None and stats_source not in stats_ids:
            raise ValueError(f"互动数来源不可用: {stats_source}")
        if review_source is not None and review_source not in review_ids:
            raise ValueError(f"评论来源不可用: {review_source}")

        current = Settings.model_validate(settings.model_dump())
        if (
            current.plugins.stats_source != stats_source
            or current.plugins.review_source != review_source
        ):
            current.plugins.stats_source = stats_source
            current.plugins.review_source = review_source
            update_settings(current)

        resource = cls.describe()
        return PluginBindingUpdateResource(
            **resource.model_dump(),
            pending_restart=["api", "aps"],
        )


class PluginAdminService:
    """插件 HTTP 管理编排：上传暂存、安装升级、启停配置、测试与应用重启。"""

    @staticmethod
    def _with_test_metadata(data: dict[str, Any], resource_cls: type):
        capabilities, movie_number = PluginTestService.describe(data["plugin_id"])
        return resource_cls(
            **data,
            test_capabilities=list(capabilities),
            test_movie_number=movie_number,
        )

    @staticmethod
    def _check_upload_size(content_length: str | None) -> None:
        """上传前先按 Content-Length 拦截超限包，避免大文件先落盘再被拒。"""
        if (
            content_length
            and content_length.isdigit()
            and int(content_length) > MAX_ARCHIVE_BYTES
        ):
            raise ApiError(
                413,
                "plugin_too_large",
                f"插件包超过大小上限 {MAX_ARCHIVE_BYTES} 字节",
            )

    @staticmethod
    def _upload_temp_path(manager: PluginManager) -> Path:
        upload_dir = manager.root_dir / ".staging" / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        # 清理上次异常退出残留的临时上传，避免 .staging/uploads 无限累积。
        now = time.time()
        for entry in upload_dir.iterdir():
            try:
                if entry.is_file() and now - entry.stat().st_mtime > _UPLOAD_STALE_SECONDS:
                    entry.unlink(missing_ok=True)
            except OSError:
                continue
        return upload_dir / f"{uuid.uuid4().hex}.zip"

    @classmethod
    @contextmanager
    def _staged_zip(
        cls,
        file_obj: BinaryIO,
        manager: PluginManager,
        *,
        content_length: str | None,
    ) -> Iterator[Path]:
        cls._check_upload_size(content_length)
        temp_path = cls._upload_temp_path(manager)
        try:
            with temp_path.open("wb") as handle:
                shutil.copyfileobj(file_obj, handle)
            yield temp_path
        finally:
            temp_path.unlink(missing_ok=True)

    @staticmethod
    def _trigger_supervisor_restart() -> None:
        proxy = xmlrpc.client.ServerProxy(
            os.environ.get(
                "SAKURAMEDIA_SUPERVISOR_RPC_URL", "http://127.0.0.1:9001/RPC2"
            ),
            allow_none=True,
        )
        try:
            # 只启动一次性程序；API 的 202 响应返回后由它延迟停启 api/aps。
            proxy.supervisor.startProcess("apply-restart", False)
        except xmlrpc.client.Fault as exc:
            # supervisor Faults.ALREADY_STARTED：上一次应用的重启程序仍在运行。
            if exc.faultCode != 60:
                raise ApiError(
                    503,
                    "restart_unavailable",
                    f"无法触发服务重启: {exc.faultString}",
                ) from exc
        except (OSError, xmlrpc.client.ProtocolError, http.client.HTTPException) as exc:
            raise ApiError(
                503,
                "restart_unavailable",
                f"无法连接服务管理器: {exc}",
            ) from exc

    @classmethod
    def list_plugins(cls) -> list[PluginSummaryResource]:
        return [
            cls._with_test_metadata(item, PluginSummaryResource)
            for item in PluginManager().list_plugins()
        ]

    @classmethod
    def get_plugin(cls, plugin_id: str) -> PluginDetailResource:
        detail = PluginManager().get_plugin(plugin_id)
        if detail is None:
            raise ApiError(404, "plugin_not_found", f"未知插件 plugin_id={plugin_id}")
        return cls._with_test_metadata(detail, PluginDetailResource)

    @classmethod
    def apply_changes(cls) -> dict[str, Any]:
        """同步插件依赖并重启 api/aps，使配置与插件变更生效。"""
        persisted = load_persisted_settings()
        failures = sync_plugin_dependencies(
            persisted.plugins,
            root_dir=Path(persisted.plugins.root_dir),
        )
        if failures:
            raise ApiError(
                422,
                "plugin_dependency_sync_failed",
                "插件依赖同步失败，未触发重启",
                {"failures": failures},
            )
        cls._trigger_supervisor_restart()
        return {"status": "restarting", "processes": ["api", "aps"], "boot_id": BOOT_ID}

    @staticmethod
    def get_bindings() -> PluginBindingResource:
        return PluginBindingService.describe()

    @staticmethod
    def update_bindings(
        *,
        stats_source: str | None,
        review_source: str | None,
    ) -> PluginBindingUpdateResource:
        try:
            return PluginBindingService.update(
                stats_source=stats_source,
                review_source=review_source,
            )
        except ValueError as exc:
            raise ApiError(422, "invalid_plugin_binding", str(exc)) from exc

    @staticmethod
    def test_plugin(plugin_id: str, capability: str) -> PluginTestResultResource:
        detail = PluginManager().get_plugin(plugin_id)
        if detail is None:
            raise ApiError(404, "plugin_not_found", f"未知插件 plugin_id={plugin_id}")
        if not detail["enabled"]:
            raise ApiError(
                409,
                "plugin_test_disabled",
                translate("errors.plugin_test_disabled"),
            )
        if detail["load_status"] != "ok":
            raise ApiError(
                409,
                "plugin_test_unavailable",
                translate("errors.plugin_test_unavailable"),
            )
        try:
            return PluginTestService.run(plugin_id, capability)
        except PluginTestCapabilityUnsupported as exc:
            raise ApiError(
                422,
                "plugin_test_unsupported",
                translate("errors.plugin_test_unsupported"),
            ) from exc
        except PluginTestUnavailable as exc:
            raise ApiError(
                409,
                "plugin_test_unavailable",
                translate("errors.plugin_test_unavailable"),
            ) from exc

    @staticmethod
    def get_plugin_settings(plugin_id: str) -> PluginSettingsResource:
        manager = PluginManager()
        try:
            settings_values = manager.get_plugin_settings(plugin_id)
            definition = manager.get_plugin_settings_definition(plugin_id)
        except PluginSettingsValidationError as exc:
            raise ApiError(
                422, "invalid_plugin_settings", str(exc), {"fields": exc.errors}
            ) from exc
        except ValueError as exc:
            raise ApiError(404, "plugin_not_found", str(exc)) from exc
        return PluginSettingsResource(settings=settings_values, **definition)

    @staticmethod
    def update_plugin_settings(
        plugin_id: str,
        payload: dict[str, Any],
    ) -> PluginSettingsUpdateResource:
        manager = PluginManager()
        try:
            settings_values = manager.set_plugin_settings(plugin_id, payload)
        except PluginSettingsValidationError as exc:
            raise ApiError(
                422, "invalid_plugin_settings", str(exc), {"fields": exc.errors}
            ) from exc
        except ValueError as exc:
            raise ApiError(404, "plugin_not_found", str(exc)) from exc
        return PluginSettingsUpdateResource(
            settings=settings_values,
            pending_restart=["api", "aps"],
        )

    @classmethod
    def install_uploaded_zip(
        cls,
        file_obj: BinaryIO,
        *,
        content_length: str | None,
        sha256: str | None = None,
        enable: bool = True,
    ) -> PluginInstallResponse:
        manager = PluginManager()
        with cls._staged_zip(file_obj, manager, content_length=content_length) as temp_path:
            try:
                result = manager.install_zip(temp_path, sha256=sha256, enable=enable)
            except ApiError:
                raise
            except Exception as exc:
                raise ApiError(422, "plugin_install_failed", f"插件安装失败: {exc}") from exc
        return PluginInstallResponse(
            plugin_id=result["plugin_id"],
            version=result["version"],
            pending_restart=manager.pending_restart_for(result["plugin_id"]),
        )

    @classmethod
    def upgrade_uploaded_zip(
        cls,
        plugin_id: str,
        file_obj: BinaryIO,
        *,
        content_length: str | None,
        sha256: str | None = None,
    ) -> PluginInstallResponse:
        cls._check_upload_size(content_length)
        manager = PluginManager()
        if manager.get_plugin(plugin_id) is None:
            raise ApiError(404, "plugin_not_found", f"未知插件 plugin_id={plugin_id}")
        with cls._staged_zip(file_obj, manager, content_length=content_length) as temp_path:
            try:
                result = manager.upgrade_zip(plugin_id, temp_path, sha256=sha256)
            except ApiError:
                raise
            except Exception as exc:
                raise ApiError(422, "plugin_upgrade_failed", f"插件升级失败: {exc}") from exc
        return PluginInstallResponse(
            plugin_id=result["plugin_id"],
            version=result["version"],
            pending_restart=manager.pending_restart_for(result["plugin_id"]),
        )

    @classmethod
    def set_plugin_enabled(cls, plugin_id: str, enabled: bool) -> PluginSummaryResource:
        manager = PluginManager()
        try:
            manager.set_enabled(plugin_id, enabled)
        except ValueError as exc:
            raise ApiError(404, "plugin_not_found", str(exc)) from exc
        return cls._with_test_metadata(manager.get_plugin(plugin_id), PluginSummaryResource)

    @staticmethod
    def remove_plugin(plugin_id: str) -> PluginInstallResponse:
        detail = PluginManager().get_plugin(plugin_id)
        if detail is None:
            raise ApiError(404, "plugin_not_found", f"未知插件 plugin_id={plugin_id}")
        try:
            PluginRemovalService.remove(plugin_id)
        except (PluginInUseError, PluginBindingInUseError) as exc:
            raise ApiError(409, "plugin_in_use", str(exc), exc.details) from exc
        except ValueError as exc:
            raise ApiError(404, "plugin_not_found", str(exc)) from exc
        return PluginInstallResponse(
            plugin_id=plugin_id,
            version=detail["version"],
            pending_restart=["api", "aps"],
        )
