"""GFriends Filetree 演员头像与候选目录索引。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from src.common.han_variants import han_script_variants
from src.common.utils import backoff_delay
from src.metadata.errors import MetadataRequestError

_INDEX_SCHEMA_VERSION = "1"
_INDEX_BUILD_BATCH_SIZE = 2_000


@dataclass(frozen=True)
class GfriendsActorCandidate:
    candidate_id: str
    name: str
    alias_names: tuple[str, ...]
    relative_path: str
    avatar_url: str


class GfriendsActorImageResolver:
    """GFriends Filetree 的本地头像与演员候选索引。"""

    IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
    FILETREE_REQUEST_TIMEOUT = 60.0
    MAX_RETRIES = 3
    RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
    _DISK_RECHECK_INTERVAL_SECONDS = 60.0

    def __init__(
        self,
        filetree_url: str,
        cdn_base_url: str,
        cache_path: str,
        cache_ttl_hours: int,
        bundled_filetree_path: str | Path | None = None,
    ):
        self.filetree_url = filetree_url
        self.cdn_base_url = cdn_base_url.rstrip("/")
        self.cache_path = Path(cache_path).expanduser().resolve()
        self.bundled_filetree_path = (
            Path(bundled_filetree_path).expanduser().resolve()
            if bundled_filetree_path is not None
            else None
        )
        self.cache_ttl_seconds = max(cache_ttl_hours, 1) * 3600
        self.index_path = self.cache_path.with_suffix(".sqlite")
        self._index_usable = False
        self._next_disk_check = 0.0
        self._failed_source_sigs: set[str] = set()
        self._lock = threading.Lock()

    def request_json(self, method: str, url: str) -> Any:
        """按需创建短生命周期 HTTP 客户端拉取 JSON，避免常驻连接池泄漏。"""
        last_exception: Exception | None = None
        with httpx.Client(timeout=self.FILETREE_REQUEST_TIMEOUT) as client:
            for attempt in range(self.MAX_RETRIES + 1):
                start_at = time.time()
                try:
                    response = client.request(method, url)
                    response.raise_for_status()
                    logger.info(
                        "GFriends request success method={} url={} status={} elapsed_ms={}",
                        method.upper(),
                        url,
                        response.status_code,
                        int((time.time() - start_at) * 1000),
                    )
                    return response.json()
                except httpx.HTTPStatusError as exc:
                    last_exception = exc
                    logger.warning(
                        "GFriends request http error method={} url={} status={} detail={}",
                        method.upper(),
                        url,
                        exc.response.status_code,
                        exc,
                    )
                    if exc.response.status_code not in self.RETRYABLE_STATUS_CODES:
                        raise MetadataRequestError(
                            method, url, str(exc), status_code=exc.response.status_code
                        ) from exc
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ) as exc:
                    last_exception = exc
                    logger.warning(
                        "GFriends request transient error method={} url={} detail={}",
                        method.upper(),
                        url,
                        exc,
                    )
                if attempt >= self.MAX_RETRIES:
                    break
                time.sleep(backoff_delay(attempt + 1, step=0.5, cap=2.0))
        raise MetadataRequestError(method, url, str(last_exception)) from last_exception

    def resolve(self, candidate_names: list[str]) -> str | None:
        """按候选名/别名返回头像 URL；只读本地 SQLite 索引。"""
        if not self._ensure_index_ready():
            return None
        try:
            with closing(self._open_read_connection()) as connection:
                for candidate_name in candidate_names:
                    normalized_name = self._normalize_name(candidate_name)
                    if not normalized_name:
                        continue
                    relative_path = self._first_form_path(
                        connection, normalized_name, exact_only=True
                    )
                    if relative_path is not None:
                        return self._avatar_url(relative_path)

                seen_variants: set[str] = set()
                for candidate_name in candidate_names:
                    for variant in self._normalize_name_variants(candidate_name):
                        if variant in seen_variants:
                            continue
                        seen_variants.add(variant)
                        relative_path = self._first_form_path(
                            connection, variant, exact_only=False
                        )
                        if relative_path is not None:
                            return self._avatar_url(relative_path)
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to query GFriends index path={} detail={}",
                str(self.index_path),
                exc,
            )
            self._invalidate_corrupted_index()
        return None

    def search(self, query: str, *, limit: int = 20) -> list[GfriendsActorCandidate]:
        """按姓名/别名搜索候选，按头像路径去重并保留 exact→prefix→contains 顺序。"""
        query_variants = self._normalize_name_variants(query)
        if not query_variants or limit <= 0 or not self._ensure_index_ready():
            return []

        sql, params = self._build_search_query(query_variants, limit)
        try:
            with closing(self._open_read_connection()) as connection:
                rows = connection.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to search GFriends index path={} detail={}",
                str(self.index_path),
                exc,
            )
            self._invalidate_corrupted_index()
            return []

        return [
            self._candidate_from_row(cid, name, aliases_json, relative_path)
            for cid, name, aliases_json, relative_path in rows
        ]

    def candidate(self, candidate_id: str) -> GfriendsActorCandidate | None:
        if not self._ensure_index_ready():
            return None
        try:
            with closing(self._open_read_connection()) as connection:
                row = connection.execute(
                    "SELECT name, aliases_json, rel_path FROM entries WHERE cid = ?",
                    (candidate_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to read GFriends candidate path={} detail={}",
                str(self.index_path),
                exc,
            )
            self._invalidate_corrupted_index()
            return None
        if row is None:
            return None
        name, aliases_json, relative_path = row
        return self._candidate_from_row(candidate_id, name, aliases_json, relative_path)

    def find_related_names(
        self,
        candidate_names: Sequence[str],
        *,
        limit: int = 20,
    ) -> list[str]:
        """按候选名/别名精确检索本地索引中关联条目的全部主名与别名（不发网络请求）。"""
        variants = list(
            dict.fromkeys(
                variant
                for name in candidate_names
                if name and name.strip()
                for variant in self._normalize_name_variants(name)
            )
        )
        if not variants or limit <= 0 or not self._ensure_index_ready():
            return []

        placeholders = ", ".join("?" for _ in variants)
        sql = (
            "SELECT e.name, e.aliases_json "
            "FROM ("
            "    SELECT f.cid, MIN(f.is_alias) AS min_alias "
            "    FROM forms AS f "
            f"    WHERE f.form IN ({placeholders}) "
            "    GROUP BY f.cid"
            ") AS matched "
            "JOIN entries AS e ON e.cid = matched.cid "
            "ORDER BY matched.min_alias, length(e.name), e.rel_path "
            "LIMIT ?"
        )
        try:
            with closing(self._open_read_connection()) as connection:
                rows = connection.execute(sql, [*variants, limit]).fetchall()
        except sqlite3.Error as exc:
            logger.warning(
                "Failed to query related GFriends names path={} detail={}",
                str(self.index_path),
                exc,
            )
            self._invalidate_corrupted_index()
            return []

        related: list[str] = []
        seen: set[str] = set()
        for entry_name, aliases_json in rows:
            for value in (entry_name, *json.loads(aliases_json)):
                cleaned = (value or "").strip()
                if not cleaned or cleaned in seen:
                    continue
                seen.add(cleaned)
                related.append(cleaned)
        return related

    def _invalidate_corrupted_index(self) -> None:
        """查询遭遇 SQLite 损坏时删除旧索引文件并重置缓存状态，让下次查询自动重建。"""
        with self._lock:
            self.index_path.unlink(missing_ok=True)
            self._index_usable = False
            self._next_disk_check = 0.0

    def refresh(self, *, force: bool = False) -> dict[str, Any]:
        """拉取 Filetree、写 disk cache 并重建本地 SQLite 索引。"""
        with self._lock:
            if not force and self._is_cache_fresh():
                self._ensure_index_ready_locked()
                self._next_disk_check = (
                    time.time() + self._DISK_RECHECK_INTERVAL_SECONDS
                )
                return {
                    "entries": self._read_entry_count(),
                    "source": "cache_fresh",
                    "bytes_written": 0,
                    "force": force,
                }

            logger.info("GFriends filetree refresh started force={}", force)
            try:
                payload = self.request_json("GET", self.filetree_url)
                # 先校验上游响应能解析出有效条目，再写盘覆盖现有缓存，避免坏数据冲掉本地有效文件。
                entries = self._extract_file_entries(payload)
                if not entries:
                    raise ValueError("GFriends filetree payload contains no valid entries")
            except Exception as exc:
                self._ensure_index_ready_locked()
                entry_count = self._read_entry_count()
                if entry_count:
                    logger.warning(
                        "GFriends filetree refresh failed, staying on local entries={} detail={}",
                        entry_count,
                        exc,
                    )
                    return {
                        "entries": entry_count,
                        "source": "stale_cache",
                        "bytes_written": 0,
                        "force": force,
                    }
                raise

            bytes_written = self._write_cache_payload(payload)
            del payload
            self._failed_source_sigs.clear()
            source_sig = self._source_signature("cache", self.cache_path)
            if source_sig is None:
                self._index_usable = False
                raise RuntimeError("Failed to stat newly written GFriends cache file")
            try:
                entry_count = self._write_index(entries, source_sig)
            except Exception:
                self._index_usable = False
                raise
            self._index_usable = entry_count > 0
            self._next_disk_check = time.time() + self._DISK_RECHECK_INTERVAL_SECONDS
            return {
                "entries": entry_count,
                "source": "network",
                "bytes_written": bytes_written,
                "force": force,
            }

    @staticmethod
    def _build_search_query(
        query_variants: tuple[str, ...], limit: int
    ) -> tuple[str, list[Any]]:
        # score 范围 0..5，variant_index 范围 0..3，按 score * 10 + variant_index
        # 压缩为单一整数字段，以便在 SQLite 覆盖索引内完成分组排序再回表取前 limit 条。
        exact_cases: list[str] = []
        exact_params: list[Any] = []
        prefix_cases: list[str] = []
        prefix_params: list[Any] = []
        contains_cases: list[str] = []
        contains_params: list[Any] = []
        where_clauses: list[str] = []
        where_params: list[Any] = []

        for variant_index, variant in enumerate(query_variants):
            exact_cases.append(f"WHEN f.form = ? THEN f.is_alias * 10 + {variant_index}")
            exact_params.append(variant)
            prefix_cases.append(
                f"WHEN instr(f.form, ?) = 1 THEN (2 + f.is_alias) * 10 + {variant_index}"
            )
            prefix_params.append(variant)
            contains_cases.append(
                f"WHEN instr(f.form, ?) > 0 THEN (4 + f.is_alias) * 10 + {variant_index}"
            )
            contains_params.append(variant)
            where_clauses.append("instr(f.form, ?) > 0")
            where_params.append(variant)

        case_sql = " ".join([*exact_cases, *prefix_cases, *contains_cases])
        where_sql = " OR ".join(where_clauses)
        sql = f"""
            SELECT e.cid, e.name, e.aliases_json, e.rel_path
            FROM (
                SELECT f.cid, MIN(CASE {case_sql} END) AS rank_key
                FROM forms AS f
                WHERE {where_sql}
                GROUP BY f.cid
            ) AS matched
            JOIN entries AS e ON e.cid = matched.cid
            ORDER BY matched.rank_key, length(e.name), e.rel_path
            LIMIT ?
        """
        params = [*exact_params, *prefix_params, *contains_params, *where_params, limit]
        return sql, params

    def _ensure_index_ready(self) -> bool:
        if (
            self._index_usable
            and time.time() < self._next_disk_check
            and self.index_path.is_file()
        ):
            return True

        with self._lock:
            now_ts = time.time()
            if (
                self._index_usable
                and now_ts < self._next_disk_check
                and self.index_path.is_file()
            ):
                return True
            self._next_disk_check = now_ts + self._DISK_RECHECK_INTERVAL_SECONDS
            return self._ensure_index_ready_locked()

    def _ensure_index_ready_locked(self) -> bool:
        sources = self._available_sources()
        current_sigs = {sig for _kind, sig in sources}
        self._failed_source_sigs.intersection_update(current_sigs)
        usable_sources = [
            (kind, sig) for kind, sig in sources if sig not in self._failed_source_sigs
        ]
        if not usable_sources:
            self._index_usable = False
            return False
        if self._index_matches(usable_sources[0][1]):
            self._index_usable = True
            return True

        for source_kind, source_sig in usable_sources:
            payload = (
                self._read_cache_payload()
                if source_kind == "cache"
                else self._read_bundled_payload()
            )
            if payload is None:
                self._failed_source_sigs.add(source_sig)
                continue
            entries = self._extract_file_entries(payload)
            del payload
            if not entries:
                self._failed_source_sigs.add(source_sig)
                continue
            try:
                built_count = self._write_index(entries, source_sig)
            except Exception as exc:
                logger.warning(
                    "Failed to rebuild GFriends index path={} detail={}",
                    str(self.index_path),
                    exc,
                )
                self._failed_source_sigs.add(source_sig)
                continue
            if built_count > 0:
                self._index_usable = True
                return True
            self._failed_source_sigs.add(source_sig)
        self._index_usable = False
        return False

    def _write_index(
        self,
        entries: list[tuple[str, str]],
        source_sig: str,
    ) -> int:
        grouped: dict[str, list[str]] = {}
        for display_name, relative_path in entries:
            grouped.setdefault(relative_path, []).append(Path(display_name).stem)
        if not grouped:
            return 0

        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.index_path.with_name(
            f"{self.index_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        temp_path.unlink(missing_ok=True)
        connection: sqlite3.Connection | None = None
        replaced = False
        try:
            connection = sqlite3.connect(str(temp_path))
            connection.executescript(
                """
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                PRAGMA temp_store=MEMORY;
                CREATE TABLE meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE entries (
                    cid TEXT PRIMARY KEY,
                    rel_path TEXT NOT NULL,
                    name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL
                );
                CREATE TABLE forms (
                    form TEXT NOT NULL,
                    cid TEXT NOT NULL,
                    is_alias INTEGER NOT NULL,
                    is_exact INTEGER NOT NULL
                );
                """
            )
            self._insert_index_entries(connection, grouped)
            # 全量写入后再建索引，避免逐批维护 B-tree。
            connection.execute(
                "CREATE INDEX idx_forms_form ON forms(form, cid, is_alias, is_exact)"
            )
            connection.execute(
                "INSERT INTO meta(key, value) VALUES ('source_sig', ?)",
                (source_sig,),
            )
            connection.commit()
            connection.close()
            connection = None
            with open(temp_path, "rb") as handle:
                os.fsync(handle.fileno())
            os.replace(temp_path, self.index_path)
            replaced = True
            return len(grouped)
        finally:
            if connection is not None:
                connection.close()
            if not replaced:
                temp_path.unlink(missing_ok=True)

    def _insert_index_entries(
        self,
        connection: sqlite3.Connection,
        grouped: dict[str, list[str]],
    ) -> None:
        variant_cache: dict[str, tuple[str, ...]] = {}

        def variants_for(value: str) -> tuple[str, ...]:
            variants = variant_cache.get(value)
            if variants is None:
                variants = self._normalize_name_variants(value)
                variant_cache[value] = variants
            return variants

        entry_rows: list[tuple[str, str, str, str]] = []
        form_rows: list[tuple[str, str, int, int]] = []
        for relative_path, names in grouped.items():
            canonical_name = self._display_name_from_path(relative_path)
            aliases: list[str] = []
            seen_aliases: set[str] = set()
            normalized_canonical = self._normalize_name(canonical_name)
            for name in [Path(relative_path).stem, *names]:
                cleaned = self._display_name_from_path(name)
                key = self._normalize_name(cleaned)
                if not key or key in seen_aliases or key == normalized_canonical:
                    continue
                seen_aliases.add(key)
                aliases.append(cleaned)

            cid = self._candidate_id(relative_path)
            entry_rows.append(
                (
                    cid,
                    relative_path,
                    canonical_name,
                    json.dumps(aliases, ensure_ascii=False),
                )
            )

            forms: dict[tuple[str, int], int] = {}
            for is_alias, values in ((0, (canonical_name,)), (1, aliases)):
                for value in values:
                    normalized_name = self._normalize_name(value)
                    for form in variants_for(value):
                        key = (form, is_alias)
                        is_exact = 1 if form == normalized_name else 0
                        if is_exact > forms.get(key, -1):
                            forms[key] = is_exact
            form_rows.extend(
                (form, cid, is_alias, is_exact)
                for (form, is_alias), is_exact in forms.items()
            )

            if len(entry_rows) >= _INDEX_BUILD_BATCH_SIZE:
                connection.executemany(
                    "INSERT INTO entries(cid, rel_path, name, aliases_json) VALUES (?, ?, ?, ?)",
                    entry_rows,
                )
                connection.executemany(
                    "INSERT INTO forms(form, cid, is_alias, is_exact) VALUES (?, ?, ?, ?)",
                    form_rows,
                )
                entry_rows.clear()
                form_rows.clear()

        if entry_rows:
            connection.executemany(
                "INSERT INTO entries(cid, rel_path, name, aliases_json) VALUES (?, ?, ?, ?)",
                entry_rows,
            )
            connection.executemany(
                "INSERT INTO forms(form, cid, is_alias, is_exact) VALUES (?, ?, ?, ?)",
                form_rows,
            )

    def _available_sources(self) -> list[tuple[str, str]]:
        sources: list[tuple[str, str]] = []
        for source_kind, source_path in (
            ("cache", self.cache_path),
            ("bundled", self.bundled_filetree_path),
        ):
            if source_path is None:
                continue
            sig = self._source_signature(source_kind, source_path)
            if sig is not None:
                sources.append((source_kind, sig))
        return sources

    @staticmethod
    def _source_signature(source_kind: str, source_path: Path) -> str | None:
        try:
            if not source_path.is_file():
                return None
            file_stat = source_path.stat()
        except OSError:
            return None
        return json.dumps(
            [
                _INDEX_SCHEMA_VERSION,
                source_kind,
                str(source_path),
                file_stat.st_mtime_ns,
                file_stat.st_size,
            ]
        )

    def _index_matches(self, expected_sig: str) -> bool:
        if not self.index_path.is_file():
            return False
        try:
            with closing(self._open_read_connection()) as connection:
                row = connection.execute(
                    "SELECT value FROM meta WHERE key = 'source_sig'"
                ).fetchone()
        except (OSError, sqlite3.Error):
            return False
        return row is not None and row[0] == expected_sig

    def _open_read_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{self.index_path.as_uri()}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        connection.execute("PRAGMA cache_size = -512")
        return connection

    @staticmethod
    def _first_form_path(
        connection: sqlite3.Connection,
        form: str,
        *,
        exact_only: bool,
    ) -> str | None:
        exact_clause = " AND f.is_exact = 1" if exact_only else ""
        row = connection.execute(
            "SELECT e.rel_path FROM forms AS f "
            "JOIN entries AS e ON e.cid = f.cid "
            f"WHERE f.form = ?{exact_clause} "
            "ORDER BY f.rowid LIMIT 1",
            (form,),
        ).fetchone()
        return str(row[0]) if row is not None else None

    def _read_entry_count(self) -> int:
        if not self.index_path.is_file():
            return 0
        try:
            with closing(self._open_read_connection()) as connection:
                return int(connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
        except sqlite3.Error:
            return 0

    def _candidate_from_row(
        self,
        cid: str,
        name: str,
        aliases_json: str,
        relative_path: str,
    ) -> GfriendsActorCandidate:
        return GfriendsActorCandidate(
            candidate_id=cid,
            name=name,
            alias_names=tuple(json.loads(aliases_json)),
            relative_path=relative_path,
            avatar_url=self._avatar_url(relative_path),
        )

    @staticmethod
    def _candidate_id(relative_path: str) -> str:
        return hashlib.sha256(relative_path.encode("utf-8")).hexdigest()[:16]

    def _avatar_url(self, relative_path: str) -> str:
        return f"{self.cdn_base_url}/{relative_path}"

    @staticmethod
    def _display_name_from_path(value: str) -> str:
        return re.sub(r"^AI-Fix-", "", Path(value).stem)

    def _extract_file_entries(self, payload: Any) -> list[tuple[str, str]]:
        if isinstance(payload, dict) and isinstance(payload.get("Content"), dict):
            return self._extract_content_mapping_entries(payload["Content"], ["Content"])
        return []

    def _extract_content_mapping_entries(
        self, node: Any, path_parts: list[str]
    ) -> list[tuple[str, str]]:
        entries: list[tuple[str, str]] = []
        if not isinstance(node, dict):
            return entries
        for key, value in node.items():
            if isinstance(value, str):
                relative_path = "/".join(path_parts + [value.lstrip("/")])
                if Path(key).suffix.lower() in self.IMAGE_EXTENSIONS:
                    entries.append((key, relative_path))
                continue
            entries.extend(
                self._extract_content_mapping_entries(value, path_parts + [key])
            )
        return entries

    def _is_cache_fresh(self) -> bool:
        mtime = self._cache_mtime()
        return mtime is not None and (time.time() - mtime) <= self.cache_ttl_seconds

    def _cache_mtime(self) -> float | None:
        try:
            return self.cache_path.stat().st_mtime
        except OSError:
            return None

    def _read_cache_payload(self) -> Any | None:
        if not self.cache_path.exists():
            return None
        try:
            with self.cache_path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except Exception as exc:
            logger.warning(
                "Failed to read GFriends cache path={} detail={}",
                str(self.cache_path),
                exc,
            )
            return None

    def _read_bundled_payload(self) -> Any | None:
        path = self.bundled_filetree_path
        if path is None or not path.is_file():
            return None
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                return json.load(handle)
        except Exception as exc:
            logger.warning(
                "Failed to read bundled GFriends filetree path={} detail={}",
                str(path),
                exc,
            )
            return None

    def _write_cache_payload(self, payload: Any) -> int:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(self.cache_path.parent),
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                json.dump(payload, temp_file, ensure_ascii=False, indent=2)
            bytes_written = temp_path.stat().st_size
            temp_path.replace(self.cache_path)
            temp_path = None
            return bytes_written
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    @staticmethod
    def _normalize_name(value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value or "").strip().lower()
        return re.sub(r"\s+", "", normalized)

    @classmethod
    def _normalize_name_variants(cls, value: str) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                normalized
                for variant in han_script_variants(value)
                if (normalized := cls._normalize_name(variant))
            )
        )


_DIRECTORY: GfriendsActorImageResolver | None = None
_DIRECTORY_KEY: tuple[Any, ...] | None = None
_DIRECTORY_LOCK = threading.Lock()


def get_gfriends_directory() -> GfriendsActorImageResolver:
    from src.config.config import settings

    global _DIRECTORY, _DIRECTORY_KEY
    key = (
        settings.metadata.gfriends_filetree_url,
        settings.metadata.gfriends_cdn_base_url,
        settings.metadata.gfriends_filetree_cache_path,
        settings.metadata.gfriends_bundled_filetree_path,
        settings.metadata.gfriends_filetree_cache_ttl_hours,
    )
    with _DIRECTORY_LOCK:
        if _DIRECTORY is None or _DIRECTORY_KEY != key:
            _DIRECTORY = GfriendsActorImageResolver(
                filetree_url=key[0],
                cdn_base_url=key[1],
                cache_path=key[2],
                bundled_filetree_path=key[3],
                cache_ttl_hours=key[4],
            )
            _DIRECTORY_KEY = key
        return _DIRECTORY


def refresh_gfriends_filetree(*, force: bool = False) -> dict[str, Any]:
    return get_gfriends_directory().refresh(force=force)
