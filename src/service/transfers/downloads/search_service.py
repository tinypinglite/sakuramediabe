"""Torznab 客户端与下载候选检索过滤服务。"""

from __future__ import annotations

import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

import httpx
import xmltodict
from loguru import logger

from src.common.constants import IndexerKind
from src.common.errors import ApiError
from src.common.movie_numbers import (
    normalize_movie_number,
    parse_movie_number_from_text,
)
from src.common.runtime_time import to_db_utc_naive
from src.config.config import settings
from src.model import DownloadClient, Indexer, IndexerDownloadClient
from src.schema.transfers.downloads import (
    DownloadCandidateClientResource,
    DownloadCandidateResource,
)
from src.service.transfers.downloads.common import (
    resolve_preferred_client,
    validate_non_empty,
)


def _describe_search_error(exc: Exception) -> str:
    """把请求异常压成不含 URL/apikey 凭据的短描述。"""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        request = getattr(exc, "request", None)
        url = getattr(request, "url", None)
        if url is not None:
            return f"{type(exc).__name__} url={str(url).split('?', 1)[0]}"
    return str(exc)


class TorznabClientError(Exception):
    pass


class _CandidateTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs) -> None:
        del tag, attrs
        self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        del tag
        self.parts.append(" ")


def _clean_candidate_text(value: object) -> str:
    parser = _CandidateTextParser()
    parser.feed(TorznabClient._coerce_text(value))
    parser.close()
    return " ".join("".join(parser.parts).split())


class TorznabClient:
    FC2_QUERY_PATTERN = re.compile(r"^FC2-?(\d+)$", re.IGNORECASE)

    def __init__(self, *, client: httpx.Client | None = None):
        self._injected_client = client
        self._owned_client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        if self._owned_client is None:
            self._owned_client = httpx.Client(
                timeout=settings.downloads.torznab_timeout_seconds,
                trust_env=False,
            )
        return self._owned_client

    def close(self) -> None:
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    def _request_client(self):
        """未注入外部 client 时按次建短生命周期连接池并在结束时自动关闭，避免连接泄漏。"""
        if self._injected_client is not None:
            return nullcontext(self._injected_client)
        if self._owned_client is not None:
            return nullcontext(self._owned_client)
        return httpx.Client(
            timeout=settings.downloads.torznab_timeout_seconds,
            trust_env=False,
        )

    def search(
        self,
        movie_number: str,
        indexer_kind: str | None = None,
        *,
        download_client_id: int | None = None,
        continue_on_error: bool = False,
    ) -> list[DownloadCandidateResource]:
        candidates: list[DownloadCandidateResource] = []
        normalized_kind = (indexer_kind or "").strip().lower() or None
        search_query = self._build_search_query(movie_number)
        clients_by_indexer = self._load_clients_by_indexer()
        searched_indexer_count = 0
        successful_indexer_count = 0
        last_failure: tuple[str, Exception] | None = None

        with self._request_client() as http_client:
            for indexer in Indexer.select().order_by(Indexer.id.asc()):
                if normalized_kind and indexer.kind != normalized_kind:
                    continue
                download_clients = clients_by_indexer.get(indexer.id, [])
                if download_client_id is not None:
                    download_clients = [
                        client
                        for client in download_clients
                        if client.id == download_client_id
                    ]
                if not download_clients:
                    if download_client_id is None:
                        logger.warning(
                            "Skip indexer without bound download clients name={}",
                            indexer.name,
                        )
                    continue
                resolved_client = resolve_preferred_client(download_clients)
                searched_indexer_count += 1
                try:
                    params = {"t": "search", "q": search_query, "cat": 6000}
                    if indexer.api_key:
                        params["apikey"] = indexer.api_key
                    response = http_client.get(indexer.url, params=params)
                    response.raise_for_status()
                    payload = xmltodict.parse(response.text)
                except Exception as exc:
                    detail = _describe_search_error(exc)
                    logger.warning(
                        "Torznab search failed movie_number={} indexer={} detail={}",
                        movie_number,
                        indexer.name,
                        detail,
                    )
                    if continue_on_error:
                        last_failure = (detail, exc)
                        continue
                    raise TorznabClientError(detail) from exc

                successful_indexer_count += 1
                channel = self._coerce_mapping((payload.get("rss") or {}).get("channel"))
                channel_title = self._coerce_text(channel.get("title"))
                for item in self._coerce_items(channel.get("item")):
                    candidates.append(
                        self._build_candidate(
                            movie_number,
                            indexer,
                            item,
                            channel_title=channel_title,
                            resolved_client=resolved_client,
                            download_clients=download_clients,
                        )
                    )

        if continue_on_error and searched_indexer_count and successful_indexer_count == 0:
            detail, cause = last_failure
            raise TorznabClientError(detail) from cause

        candidates.sort(key=lambda item: (item.seeders, item.size_bytes), reverse=True)
        return candidates

    @staticmethod
    def _load_clients_by_indexer() -> dict[int, list[DownloadClient]]:
        clients_by_indexer: dict[int, list[DownloadClient]] = {}
        for link in (
            IndexerDownloadClient.select(IndexerDownloadClient, DownloadClient)
            .join(DownloadClient)
            .order_by(IndexerDownloadClient.id.asc())
        ):
            clients_by_indexer.setdefault(link.indexer_id, []).append(
                link.download_client
            )
        return clients_by_indexer

    @classmethod
    def _build_search_query(cls, movie_number: str) -> str:
        normalized = normalize_movie_number(movie_number)
        if normalized.startswith("FC2"):
            matched = cls.FC2_QUERY_PATTERN.match(normalized)
            if matched:
                return matched.group(1)
        return movie_number

    def _build_candidate(
        self,
        movie_number: str,
        indexer: Indexer,
        item: dict,
        *,
        channel_title: str = "",
        resolved_client: DownloadClient,
        download_clients: list[DownloadClient],
    ) -> DownloadCandidateResource:
        attr_map = self._coerce_attr_map(item.get("torznab:attr"))
        remote_indexer = self._extract_indexer_metadata(item, channel_title)
        title = _clean_candidate_text(item.get("title"))
        description = _clean_candidate_text(item.get("description"))
        full_title = " ".join(part for part in (title, description) if part)
        source_uri = self._resolve_source_uri(
            attr_map.get("magneturl"), item.get("link"), item.get("guid")
        )
        return DownloadCandidateResource(
            source_uri=source_uri,
            indexer_name=indexer.name or remote_indexer["id"] or remote_indexer["name"],
            indexer_kind=indexer.kind,
            resolved_client_id=resolved_client.id,
            resolved_client_name=resolved_client.name,
            download_clients=[
                DownloadCandidateClientResource(id=client.id, name=client.name)
                for client in download_clients
            ],
            movie_number=movie_number.strip(),
            title=full_title or title,
            release_title=title,
            description=description,
            published_at=self._parse_published_at(item.get("pubDate")),
            size_bytes=self._coerce_int(item.get("size")),
            seeders=self._coerce_int(attr_map.get("seeders")),
        )

    @classmethod
    def _parse_published_at(cls, value) -> datetime | None:
        raw = cls._coerce_text(value)
        if not raw:
            return None
        try:
            return to_db_utc_naive(parsedate_to_datetime(raw))
        except (TypeError, ValueError, OverflowError):
            return None

    @classmethod
    def _resolve_source_uri(cls, *raw_links) -> str:
        magnet_url = ""
        for raw in raw_links:
            link = cls._coerce_text(raw)
            if not link:
                continue
            if link.lower().startswith("magnet:"):
                magnet_url = magnet_url or link
            else:
                return link
        return magnet_url

    @staticmethod
    def _coerce_mapping(value) -> dict:
        return value if isinstance(value, dict) else {}

    @classmethod
    def _coerce_items(cls, value) -> list[dict]:
        if value is None:
            return []
        items = [value] if isinstance(value, dict) else value
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    @classmethod
    def _coerce_attr_map(cls, value) -> dict[str, str]:
        return {
            name: cls._coerce_text(attr.get("@value"))
            for attr in cls._coerce_items(value)
            if (name := cls._coerce_text(attr.get("@name")))
        }

    @classmethod
    def _extract_indexer_metadata(cls, item: dict, channel_title: str) -> dict[str, str]:
        jackett_indexer = cls._coerce_mapping(item.get("jackettindexer"))
        plain_indexer = cls._coerce_mapping(item.get("indexer"))
        return {
            "id": cls._coerce_text(
                jackett_indexer.get("@id") or plain_indexer.get("@id")
            ),
            "name": (
                cls._coerce_text(jackett_indexer.get("#text"))
                or cls._coerce_text(plain_indexer.get("#text"))
                or cls._coerce_text(item.get("jackettindexer"))
                or cls._coerce_text(item.get("indexer"))
                or channel_title
            ),
        }

    @staticmethod
    def _coerce_text(value) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, dict):
            text_value = value.get("#text")
            return text_value.strip() if isinstance(text_value, str) else ""
        return str(value).strip()

    @staticmethod
    def _coerce_int(value) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0


@dataclass(frozen=True)
class DownloadCandidateSearchResult:
    candidates: list[DownloadCandidateResource]
    raw_candidate_count: int
    system_candidate_count: int


class DownloadSearchService:
    def __init__(self, torznab_client: TorznabClient | None = None):
        self.torznab_client = torznab_client or TorznabClient()

    def search_candidates(
        self,
        *,
        movie_number: str,
        indexer_kind: str | None = None,
        download_client_id: int | None = None,
    ) -> list[DownloadCandidateResource]:
        return self.search_candidates_with_stats(
            movie_number=movie_number,
            indexer_kind=indexer_kind,
            download_client_id=download_client_id,
        ).candidates

    def search_candidates_with_stats(
        self,
        *,
        movie_number: str,
        indexer_kind: str | None = None,
        download_client_id: int | None = None,
    ) -> DownloadCandidateSearchResult:
        normalized_movie_number = validate_non_empty(
            movie_number,
            "invalid_download_candidate_movie_number",
            "movie_number cannot be empty",
        ).upper()
        normalized_kind = self._validate_indexer_kind(indexer_kind)
        try:
            candidates = self.torznab_client.search(
                normalized_movie_number,
                normalized_kind,
                download_client_id=download_client_id,
                continue_on_error=True,
            )
        except TorznabClientError as exc:
            raise ApiError(
                502,
                "download_candidate_search_failed",
                "Torznab search failed",
                {"detail": str(exc)},
            ) from exc
        raw_candidate_count = len(candidates)
        candidates = [
            candidate
            for candidate in candidates
            if (candidate.source_uri or "").strip() and (candidate.title or "").strip()
        ]
        candidates = self._filter_title_mismatched_candidates(
            candidates, normalized_movie_number
        )
        return DownloadCandidateSearchResult(
            candidates=candidates,
            raw_candidate_count=raw_candidate_count,
            system_candidate_count=len(candidates),
        )

    @staticmethod
    def _filter_title_mismatched_candidates(
        candidates: list[DownloadCandidateResource],
        movie_number: str,
    ) -> list[DownloadCandidateResource]:
        requested = (movie_number or "").strip().upper()
        filtered: list[DownloadCandidateResource] = []
        dropped_count = 0
        for candidate in candidates:
            parsed = parse_movie_number_from_text(candidate.title or "")
            if parsed and parsed.upper() != requested:
                dropped_count += 1
                logger.info(
                    "Torznab candidate filtered by title mismatch movie_number={} title={} parsed={}",
                    movie_number,
                    candidate.title,
                    parsed,
                )
                continue
            filtered.append(candidate)
        if dropped_count:
            logger.info(
                "Torznab title filter finished movie_number={} total={} dropped={}",
                movie_number,
                len(candidates),
                dropped_count,
            )
        return filtered

    @staticmethod
    def _validate_indexer_kind(indexer_kind: str | None) -> str | None:
        if indexer_kind is None:
            return None
        normalized = indexer_kind.strip().lower()
        if not normalized:
            return None
        try:
            return IndexerKind(normalized).value
        except ValueError as exc:
            raise ApiError(
                422,
                "invalid_download_candidate_indexer_kind",
                "Unsupported indexer kind",
                {"indexer_kind": indexer_kind},
            ) from exc
