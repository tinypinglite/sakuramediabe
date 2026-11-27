"""Indexer 配置持久化与 Torznab 连通性检测。"""

from __future__ import annotations

import time
from urllib.parse import urlparse

from loguru import logger

from src.common.constants import IndexerKind
from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import DownloadClient, Indexer, IndexerDownloadClient
from src.schema.system.indexer_settings import (
    IndexerBoundClientResource,
    IndexerConnectionTestError,
    IndexerConnectionTestResponse,
    IndexerItemResource,
    IndexerItemUpdatePayload,
    IndexerSettingsResource,
    IndexerSettingsUpdateRequest,
)
from src.service.transfers.downloads.search_service import (
    TorznabClient,
    TorznabClientError,
)


class IndexerSettingsService:
    CONNECTION_TEST_QUERY = "SSNI-888"

    @staticmethod
    def get_settings() -> IndexerSettingsResource:
        links_by_indexer: dict[int, list[IndexerBoundClientResource]] = {}
        for link in (
            IndexerDownloadClient.select(IndexerDownloadClient, DownloadClient)
            .join(DownloadClient)
            .order_by(IndexerDownloadClient.id.asc())
        ):
            links_by_indexer.setdefault(link.indexer_id, []).append(
                IndexerBoundClientResource(
                    id=link.download_client.id,
                    name=link.download_client.name,
                )
            )
        return IndexerSettingsResource(
            indexers=[
                IndexerItemResource(
                    id=indexer.id,
                    name=indexer.name,
                    url=indexer.url,
                    kind=IndexerKind(indexer.kind),
                    api_key=indexer.api_key,
                    download_clients=links_by_indexer.get(indexer.id, []),
                )
                for indexer in Indexer.select().order_by(Indexer.id.asc())
            ],
        )

    @classmethod
    def update_settings(
        cls, payload: IndexerSettingsUpdateRequest
    ) -> IndexerSettingsResource:
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if not update_data:
            raise ApiError(
                422,
                "empty_indexer_settings_update",
                "At least one field must be provided",
            )
        legacy_keys = update_data.keys() & {"type", "api_key"}
        if legacy_keys:
            logger.warning(
                "Ignored legacy indexer settings fields: {}", sorted(legacy_keys)
            )
        if "indexers" in update_data:
            cls._replace_indexers(payload.indexers)
        return cls.get_settings()

    @classmethod
    def test_connection(cls, *, torznab_client_cls=None) -> IndexerConnectionTestResponse:
        """用固定番号真实检索一次，验证各 indexer 的 key 与地址整体可用。"""
        torznab_client_cls = torznab_client_cls or TorznabClient
        start_at = time.time()
        indexers_checked = Indexer.select().count()
        if indexers_checked == 0:
            return cls._build_connection_test_response(
                start_at=start_at,
                healthy=False,
                indexers_checked=0,
                error=IndexerConnectionTestError(
                    type="no_indexers_configured",
                    message=translate(
                        "system.indexer.no_indexers_configured",
                        default="尚未配置任何 indexer，无法测试 Torznab 连通性",
                    ),
                ),
            )
        try:
            candidates = torznab_client_cls().search(cls.CONNECTION_TEST_QUERY)
        except TorznabClientError as exc:
            return cls._build_connection_test_response(
                start_at=start_at,
                healthy=False,
                indexers_checked=indexers_checked,
                error=IndexerConnectionTestError(
                    type="torznab_request_error", message=str(exc)
                ),
            )
        return cls._build_connection_test_response(
            start_at=start_at,
            healthy=True,
            indexers_checked=indexers_checked,
            result_count=len(candidates),
        )

    @classmethod
    def _build_connection_test_response(
        cls,
        *,
        start_at: float,
        healthy: bool,
        indexers_checked: int,
        result_count: int = 0,
        error: IndexerConnectionTestError | None = None,
    ) -> IndexerConnectionTestResponse:
        return IndexerConnectionTestResponse(
            healthy=healthy,
            checked_at=utc_now_for_db(),
            query=cls.CONNECTION_TEST_QUERY,
            indexers_checked=indexers_checked,
            result_count=result_count,
            elapsed_ms=int((time.time() - start_at) * 1000),
            error=error,
        )

    @classmethod
    def _validate_indexers(
        cls, items: list[IndexerItemUpdatePayload] | None
    ) -> list[dict]:
        if items is None:
            raise ApiError(
                422, "invalid_indexer_settings_indexers", "Indexers must be a list"
            )
        normalized_names: set[str] = set()
        indexers: list[dict] = []
        existing_api_keys = {
            indexer.name: indexer.api_key
            for indexer in Indexer.select(Indexer.name, Indexer.api_key)
        }
        known_client_ids = {
            row[0] for row in DownloadClient.select(DownloadClient.id).tuples()
        }

        for item in items:
            name = item.name.strip()
            if not name:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_name",
                    "Indexer name cannot be empty",
                )
            normalized_name = name.casefold()
            if normalized_name in normalized_names:
                raise ApiError(
                    422,
                    "duplicate_indexer_settings_name",
                    "Indexer name must be unique",
                    {"name": name},
                )
            normalized_names.add(normalized_name)

            url = item.url.strip()
            if not url:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_url",
                    "Indexer URL cannot be empty",
                )
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_url",
                    "Indexer URL must use http or https",
                    {"url": item.url},
                )

            kind_value = item.kind.strip().lower()
            if not kind_value:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_kind",
                    "Indexer kind cannot be empty",
                )
            try:
                kind = IndexerKind(kind_value)
            except ValueError as exc:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_kind",
                    "Unsupported indexer kind",
                    {"kind": item.kind},
                ) from exc

            if "api_key" in item.model_fields_set:
                api_key = (item.api_key or "").strip() or None
            else:
                api_key = existing_api_keys.get(name)

            client_ids = cls._validate_download_client_ids(
                item.download_client_ids, known_client_ids
            )
            indexers.append(
                {
                    "name": name,
                    "url": url,
                    "kind": kind.value,
                    "api_key": api_key,
                    "download_client_ids": client_ids,
                }
            )
        return indexers

    @staticmethod
    def _validate_download_client_ids(
        values: list[int], known_client_ids: set[int]
    ) -> list[int]:
        seen: set[int] = set()
        for value in values:
            if value <= 0:
                raise ApiError(
                    422,
                    "invalid_indexer_settings_download_client_ids",
                    "download_client_ids must be positive integers",
                    {"download_client_id": value},
                )
            if value in seen:
                raise ApiError(
                    422,
                    "duplicate_indexer_settings_download_client_id",
                    "download_client_ids must be unique",
                    {"download_client_id": value},
                )
            seen.add(value)
            if value not in known_client_ids:
                raise ApiError(
                    404,
                    "indexer_settings_download_client_not_found",
                    "Download client not found",
                    {"download_client_id": value},
                )
        return list(values)

    @classmethod
    def _replace_indexers(cls, items: list[IndexerItemUpdatePayload] | None) -> None:
        validated_items = cls._validate_indexers(items)
        with Indexer._meta.database.atomic():
            IndexerDownloadClient.delete().execute()
            Indexer.delete().execute()
            for item in validated_items:
                client_ids = item.pop("download_client_ids")
                indexer = Indexer.create(**item)
                if client_ids:
                    IndexerDownloadClient.insert_many(
                        [
                            {"indexer": indexer.id, "download_client": client_id}
                            for client_id in client_ids
                        ]
                    ).execute()
