"""Provider-owned download client configuration."""

from __future__ import annotations

import time
from copy import deepcopy
from typing import Any

from src.api.exception.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.common.service_helpers import ensure_unique_name
from src.model import DownloadClient, DownloadTask, IndexerDownloadClient
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    DownloadClientHandle,
    ProviderDiagnosticCheck,
    ProviderDiagnosticReport,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.schema.transfers.downloads import (
    DownloadClientCreateRequest,
    DownloadClientDiagnosticResource,
    DownloadClientResource,
    DownloadClientTestRequest,
    DownloadClientUpdateRequest,
)
from src.service.playback.provider_helpers import (
    library_handle_for,
    mask_secret_provider_config,
    merge_preserved_provider_config,
    provider_error,
    require_media_provider,
    validate_provider_config,
)
from src.service.transfers.downloads.common import (
    require_client,
    require_library,
)


class DownloadClientService:
    @staticmethod
    def _bundle(library):
        bundle = require_media_provider(library.provider_key)
        if bundle.downloads is None:
            raise ApiError(
                422,
                "provider_download_unsupported",
                "该媒体库未提供下载能力",
                {"provider_key": library.provider_key},
            )
        return bundle

    @classmethod
    def _resource(cls, client: DownloadClient) -> DownloadClientResource:
        data = DownloadClientResource.from_model(client)
        try:
            bundle = MEDIA_PROVIDER_REGISTRY.require(client.library.provider_key)
        except ProviderUnavailableError:
            data.provider_config = {}
            data.supported_source_kinds = []
            return data
        if bundle.downloads is None:
            data.provider_config = {}
            data.supported_source_kinds = []
            return data
        data.supported_source_kinds = sorted(
            MEDIA_PROVIDER_REGISTRY.supported_source_kinds(
                client.library.provider_key
            )
        )
        data.provider_config = mask_secret_provider_config(
            client.provider_config, bundle.downloads.config_fields
        )
        return data

    @staticmethod
    def _validate_config(
        bundle,
        submitted: object,
        *,
        allow_read_only: bool = False,
    ) -> dict[str, Any]:
        return validate_provider_config(
            submitted,
            bundle.downloads.config_fields,
            error_code="invalid_download_client_provider_config",
            allow_read_only=allow_read_only,
        )

    @staticmethod
    def _ensure_name_available(name: str, exclude_client_id: int | None = None) -> None:
        ensure_unique_name(
            DownloadClient,
            name,
            exclude_id=exclude_client_id,
            error_code="download_client_name_conflict",
            error_message="Download client name already exists",
        )

    @classmethod
    def _prepare(cls, bundle, *, library, submitted: dict[str, Any], previous: DownloadClient | None):
        merged = merge_preserved_provider_config(
            submitted,
            previous.provider_config if previous is not None else None,
            bundle.downloads.config_fields,
        )
        previous_handle = None
        if previous is not None:
            previous_handle = DownloadClientHandle(
                client_id=previous.id,
                library=library_handle_for(previous.library),
                provider_config=deepcopy(previous.provider_config or {}),
            )
        try:
            prepared = bundle.downloads.prepare_client(
                submitted_config=merged,
                library=library_handle_for(library),
                previous=previous_handle,
            )
        except ProviderOperationError as exc:
            raise provider_error(exc) from exc
        if not isinstance(prepared, dict):
            raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效下载配置")
        return dict(prepared)

    @staticmethod
    def _diagnostic_resource(
        report: ProviderDiagnosticReport,
        *,
        started_at: float,
    ) -> DownloadClientDiagnosticResource:
        return DownloadClientDiagnosticResource.model_validate(
            {
                "status": report.status,
                "checks": [
                    {
                        "key": check.key,
                        "status": check.status,
                        "code": check.code,
                        "message": check.message,
                        "details": check.details,
                    }
                    for check in report.checks
                ],
                "checked_at": utc_now_for_db(),
                "elapsed_ms": max(0, int((time.perf_counter() - started_at) * 1000)),
            }
        )

    @classmethod
    def test_client(
        cls,
        payload: DownloadClientTestRequest,
    ) -> DownloadClientDiagnosticResource:
        existing = require_client(payload.client_id) if payload.client_id is not None else None
        library = require_library(payload.library_id)
        if existing is not None and existing.library_id != library.id:
            raise ApiError(
                422,
                "download_client_test_library_mismatch",
                "下载器测试必须使用当前下载器绑定的媒体库",
                {"client_id": existing.id, "library_id": library.id},
            )
        bundle = cls._bundle(library)
        submitted = dict(payload.provider_config)
        if existing is not None and not submitted:
            submitted = dict(existing.provider_config or {})
        prepared = cls._prepare(
            bundle,
            library=library,
            submitted=cls._validate_config(bundle, submitted),
            previous=existing,
        )
        started_at = time.perf_counter()
        try:
            report = bundle.downloads.test_client(
                submitted_config=prepared,
                library=library_handle_for(library),
            )
        except ProviderOperationError as exc:
            report = ProviderDiagnosticReport(
                status="failed",
                checks=(
                    ProviderDiagnosticCheck(
                        key="provider",
                        status="failed",
                        code=exc.code,
                        message=exc.safe_message,
                    ),
                ),
            )
        except Exception:
            report = ProviderDiagnosticReport(
                status="failed",
                checks=(
                    ProviderDiagnosticCheck(
                        key="provider",
                        status="failed",
                        code="provider_test_failed",
                        message="下载器测试失败",
                    ),
                ),
            )
        if not isinstance(report, ProviderDiagnosticReport):
            raise ApiError(502, "provider_invalid_response", "媒体提供方返回了无效测试结果")
        return cls._diagnostic_resource(report, started_at=started_at)

    @classmethod
    def list_clients(cls) -> list[DownloadClientResource]:
        clients = list(
            DownloadClient.select().order_by(
                DownloadClient.created_at.desc(), DownloadClient.id.desc()
            )
        )
        return [cls._resource(client) for client in clients]

    @classmethod
    def create_client(cls, payload: DownloadClientCreateRequest) -> DownloadClientResource:
        name = (payload.name or "").strip()
        if not name:
            raise ApiError(422, "invalid_download_client_name", "Download client name cannot be empty")
        library = require_library(payload.library_id)
        bundle = cls._bundle(library)
        submitted = cls._validate_config(bundle, payload.provider_config)
        provider_config = cls._prepare(bundle, library=library, submitted=submitted, previous=None)
        cls._ensure_name_available(name)
        client = DownloadClient.create(name=name, library=library, provider_config=provider_config)
        return cls._resource(client)

    @classmethod
    def update_client(cls, client_id: int, payload: DownloadClientUpdateRequest) -> DownloadClientResource:
        client = require_client(client_id)
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            raise ApiError(422, "empty_download_client_update", "At least one field must be provided")
        if "name" in update_data and update_data["name"] is not None:
            name = str(update_data["name"]).strip()
            if not name:
                raise ApiError(422, "invalid_download_client_name", "Download client name cannot be empty")
            if name != client.name:
                cls._ensure_name_available(name, exclude_client_id=client.id)
            client.name = name
        library = client.library
        if update_data.get("library_id") is not None:
            requested_library_id = int(update_data["library_id"])
            if requested_library_id != client.library_id and DownloadTask.select().where(
                DownloadTask.client == client.id
            ).exists():
                raise ApiError(
                    409,
                    "download_client_library_change_forbidden",
                    "Download client library cannot change while tasks exist",
                    {"client_id": client.id},
                )
            library = require_library(requested_library_id)
        if "library_id" in update_data or "provider_config" in update_data:
            bundle = cls._bundle(library)
            config_submitted = update_data.get("provider_config") is not None
            if "provider_config" in update_data and not config_submitted:
                raise ApiError(
                    422,
                    "invalid_download_client_provider_config",
                    "provider_config must be an object",
                )
            submitted = (
                dict(update_data["provider_config"])
                if config_submitted and update_data["provider_config"] is not None
                else dict(client.provider_config or {})
            )
            client.provider_config = cls._prepare(
                bundle,
                library=library,
                submitted=cls._validate_config(
                    bundle,
                    submitted,
                    allow_read_only=not config_submitted,
                ),
                previous=client,
            )
            client.library = library
        client.save()
        return cls._resource(client)

    @classmethod
    def delete_client(cls, client_id: int) -> None:
        client = require_client(client_id)
        if DownloadTask.select().where(DownloadTask.client == client.id).exists():
            raise ApiError(
                409,
                "download_client_in_use",
                "Download client is still referenced by download tasks",
                {"client_id": client.id},
            )
        if IndexerDownloadClient.select().where(
            IndexerDownloadClient.download_client == client.id
        ).exists():
            raise ApiError(
                409,
                "download_client_in_use_by_indexers",
                "Download client is still referenced by indexers",
                {"client_id": client.id},
            )
        client.delete_instance()
