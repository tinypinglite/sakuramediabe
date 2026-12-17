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
    movie_number_search_queries,
    normalize_movie_number,
    parse_movie_number_from_text,
    text_matches_movie_number,
)
from src.common.runtime_time import to_db_utc_naive
from src.config.config import settings
from src.model import DownloadClient, Indexer, IndexerDownloadClient, MediaLibrary
from src.schema.transfers.downloads import (
    DownloadCandidateClientResource,
    DownloadCandidateResource,
)
from src.service.transfers.downloads.common import (
    resolve_compatible_clients,
    validate_non_empty,
)
from src.service.transfers.downloads.source_resolver import (
    extract_ed2k_size_bytes,
    infer_candidate_source_kind,
)

_FC2_QUERY_PATTERN = re.compile(r"^FC2-?(\d+)$", re.IGNORECASE)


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


def _coerce_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        text_value = value.get("#text")
        return text_value.strip() if isinstance(text_value, str) else ""
    return str(value).strip()


def _coerce_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _coerce_mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _coerce_items(value) -> list[dict]:
    if value is None:
        return []
    items = [value] if isinstance(value, dict) else value
    return (
        [item for item in items if isinstance(item, dict)]
        if isinstance(items, list)
        else []
    )


def _coerce_attr_map(value) -> dict[str, str]:
    return {
        name: _coerce_text(attr.get("@value"))
        for attr in _coerce_items(value)
        if (name := _coerce_text(attr.get("@name")))
    }


def _clean_candidate_text(value: object) -> str:
    parser = _CandidateTextParser()
    parser.feed(_coerce_text(value))
    parser.close()
    return " ".join("".join(parser.parts).split())


def _parse_published_at(value) -> datetime | None:
    raw = _coerce_text(value)
    if not raw:
        return None
    try:
        return to_db_utc_naive(parsedate_to_datetime(raw))
    except (TypeError, ValueError, OverflowError):
        return None


def _resolve_source_uri(*raw_links) -> str:
    magnet_url = ""
    fallback_uri = ""
    for raw in raw_links:
        link = _coerce_text(raw)
        if not link:
            continue
        kind = infer_candidate_source_kind(link)
        if kind == "magnet":
            magnet_url = magnet_url or link
        elif kind is not None:
            return link
        elif "://" in link and not fallback_uri:
            fallback_uri = link
    return magnet_url or fallback_uri


def _load_clients_by_indexer() -> dict[int, list[DownloadClient]]:
    clients_by_indexer: dict[int, list[DownloadClient]] = {}
    for link in (
        IndexerDownloadClient.select(
            IndexerDownloadClient, DownloadClient, MediaLibrary
        )
        .join(DownloadClient)
        .join(MediaLibrary)
        .order_by(IndexerDownloadClient.id.asc())
    ):
        clients_by_indexer.setdefault(link.indexer_id, []).append(
            link.download_client
        )
    return clients_by_indexer


def _build_search_queries(movie_number: str) -> tuple[str, ...]:
    normalized = normalize_movie_number(movie_number)
    if normalized.startswith("FC2"):
        matched = _FC2_QUERY_PATTERN.match(normalized)
        if matched:
            return (matched.group(1),)
    return movie_number_search_queries(movie_number) or (movie_number,)


def _candidate_dedup_key(
    indexer_id: int, candidate: DownloadCandidateResource
) -> tuple[int, str, str]:
    uri = candidate.source_uri.strip().lower()
    if uri:
        return (indexer_id, "uri", uri)
    return (indexer_id, "title", f"{candidate.release_title.strip().lower()}|{candidate.size_bytes}")


def _build_candidate(
    movie_number: str,
    indexer: Indexer,
    item: dict,
    *,
    download_clients: list[DownloadClient],
) -> DownloadCandidateResource:
    attr_map = _coerce_attr_map(item.get("torznab:attr"))
    title = _clean_candidate_text(item.get("title"))
    description = _clean_candidate_text(item.get("description"))
    full_title = " ".join(part for part in (title, description) if part)
    source_uri = _resolve_source_uri(
        attr_map.get("magneturl"), item.get("link"), item.get("guid")
    )
    source_kind = infer_candidate_source_kind(source_uri)
    has_compatible_client, resolved_client, exposed_clients = (
        resolve_compatible_clients(download_clients, source_kind)
    )
    size_bytes = _coerce_int(item.get("size"))
    if size_bytes <= 0 and source_kind == "ed2k":
        ed2k_size = extract_ed2k_size_bytes(source_uri)
        if ed2k_size is not None:
            size_bytes = ed2k_size
    return DownloadCandidateResource(
        source_uri=source_uri,
        source_kind=source_kind,
        has_compatible_client=has_compatible_client,
        indexer_name=indexer.name,
        indexer_kind=indexer.kind,
        resolved_client_id=resolved_client.id,
        resolved_client_name=resolved_client.name,
        download_clients=[
            DownloadCandidateClientResource(id=client.id, name=client.name)
            for client in exposed_clients
        ],
        movie_number=movie_number.strip(),
        title=full_title or title,
        release_title=title,
        description=description,
        published_at=_parse_published_at(item.get("pubDate")),
        size_bytes=size_bytes,
        seeders=_coerce_int(attr_map.get("seeders")),
    )


class TorznabClient:
    def __init__(self, *, client: httpx.Client | None = None):
        self._injected_client = client

    def _request_client(self):
        """未注入外部 client 时按次建短生命周期连接池并在结束时自动关闭，避免连接泄漏。"""
        if self._injected_client is not None:
            return nullcontext(self._injected_client)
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
        seen_candidate_keys: set[tuple[int, str, str]] = set()
        normalized_kind = (indexer_kind or "").strip().lower() or None
        search_queries = _build_search_queries(movie_number)
        clients_by_indexer = _load_clients_by_indexer()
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
                searched_indexer_count += 1
                indexer_succeeded = False
                for search_query in search_queries:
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
                            "Torznab search failed movie_number={} query={} indexer={} detail={}",
                            movie_number,
                            search_query,
                            indexer.name,
                            detail,
                        )
                        if continue_on_error:
                            last_failure = (detail, exc)
                            continue
                        raise TorznabClientError(detail) from exc

                    indexer_succeeded = True
                    channel = _coerce_mapping((payload.get("rss") or {}).get("channel"))
                    for item in _coerce_items(channel.get("item")):
                        candidate = _build_candidate(
                            movie_number,
                            indexer,
                            item,
                            download_clients=download_clients,
                        )
                        dedup_key = _candidate_dedup_key(indexer.id, candidate)
                        if dedup_key in seen_candidate_keys:
                            continue
                        seen_candidate_keys.add(dedup_key)
                        candidates.append(candidate)
                if indexer_succeeded:
                    successful_indexer_count += 1

        if continue_on_error and searched_indexer_count and successful_indexer_count == 0:
            detail, cause = last_failure
            raise TorznabClientError(detail) from cause

        candidates.sort(key=lambda item: (item.seeders, item.size_bytes), reverse=True)
        return candidates


@dataclass(frozen=True)
class DownloadCandidateSearchResult:
    candidates: list[DownloadCandidateResource]
    raw_candidate_count: int
    system_candidate_count: int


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


def _filter_title_mismatched_candidates(
    candidates: list[DownloadCandidateResource],
    movie_number: str,
) -> list[DownloadCandidateResource]:
    filtered: list[DownloadCandidateResource] = []
    dropped_count = 0
    for candidate in candidates:
        parsed_release = (
            parse_movie_number_from_text(candidate.release_title)
            if candidate.release_title
            else ""
        )
        # 主标题已命中目标番号时直接放行，避免 description 中的噪声番号覆盖主标题；
        # 否则再检查完整 title（含 description），避免主标题里的 [HD1080]/HEVC10 误杀描述中带真番号的候选。
        if parsed_release and text_matches_movie_number(
            parsed_release, movie_number, allow_unparsed=False
        ):
            filtered.append(candidate)
            continue
        parsed_full = (
            parsed_release
            if candidate.title == candidate.release_title
            else parse_movie_number_from_text(candidate.title)
        )
        if not parsed_full or text_matches_movie_number(
            parsed_full, movie_number, allow_unparsed=False
        ):
            filtered.append(candidate)
            continue
        dropped_count += 1
        logger.info(
            "Torznab candidate filtered by title mismatch movie_number={} title={} parsed={}",
            movie_number,
            candidate.title,
            parsed_full,
        )
    if dropped_count:
        logger.info(
            "Torznab title filter finished movie_number={} total={} dropped={}",
            movie_number,
            len(candidates),
            dropped_count,
        )
    return filtered


def search_candidates_with_stats(
    *,
    movie_number: str,
    indexer_kind: str | None = None,
    download_client_id: int | None = None,
    torznab_client: TorznabClient | None = None,
) -> DownloadCandidateSearchResult:
    normalized_movie_number = validate_non_empty(
        movie_number,
        "invalid_download_candidate_movie_number",
        "movie_number cannot be empty",
    ).upper()
    normalized_kind = _validate_indexer_kind(indexer_kind)
    client = torznab_client or TorznabClient()
    try:
        candidates = client.search(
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
        if candidate.source_uri.strip() and candidate.title.strip()
    ]
    candidates = _filter_title_mismatched_candidates(
        candidates, normalized_movie_number
    )
    return DownloadCandidateSearchResult(
        candidates=candidates,
        raw_candidate_count=raw_candidate_count,
        system_candidate_count=len(candidates),
    )


def search_candidates(
    *,
    movie_number: str,
    indexer_kind: str | None = None,
    download_client_id: int | None = None,
    torznab_client: TorznabClient | None = None,
) -> list[DownloadCandidateResource]:
    return search_candidates_with_stats(
        movie_number=movie_number,
        indexer_kind=indexer_kind,
        download_client_id=download_client_id,
        torznab_client=torznab_client,
    ).candidates
