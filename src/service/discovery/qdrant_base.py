"""Qdrant 向量存储公共组件：延迟导入依赖、连接生命周期、写重试与稠密集合操作。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from typing import Any

from loguru import logger

from src.config.config import settings
from src.config.optional_services import image_search_enabled

QdrantClient: Any = None
models: Any = None
ResponseHandlingException: Any = ()
UnexpectedResponse: Any = ()

CLIENT_TIMEOUT_SECONDS = 30
CLEAR_TIMEOUT_SECONDS = 300
UPSERT_RETRY_DELAYS_SECONDS = (3, 10, 20, 60, 60)


class QdrantStoreError(RuntimeError):
    """Qdrant 读写失败（排除集合缺失 404）。"""


def load_qdrant_module() -> None:
    """延迟导入 qdrant-client：仅实际访问向量库时才需要，避免 API 进程启动即常驻约 30MB。"""
    global QdrantClient, models, ResponseHandlingException, UnexpectedResponse
    if QdrantClient is not None and models is not None:
        return
    try:
        from qdrant_client import QdrantClient as client_class
        from qdrant_client import models as qdrant_models
        from qdrant_client.http.exceptions import (
            ResponseHandlingException as response_handling_exception,
        )
        from qdrant_client.http.exceptions import (
            UnexpectedResponse as unexpected_response,
        )
    except ImportError:  # pragma: no cover - 依赖缺失时由运行期错误明确暴露。
        return
    QdrantClient = client_class
    models = qdrant_models
    ResponseHandlingException = response_handling_exception
    UnexpectedResponse = unexpected_response


def qdrant_models() -> Any:
    """返回延迟导入后的 qdrant_client.models。"""
    load_qdrant_module()
    return models


class QdrantConnection:
    """管理 Qdrant 客户端连接生命周期与瞬时断连重试。"""

    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str | None = None,
        client: Any | None = None,
        dependency_error_cls: type[Exception] = RuntimeError,
        enabled_check: Callable[[], None] | None = None,
    ) -> None:
        load_qdrant_module()
        self.url = (url or settings.qdrant.url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.qdrant.api_key
        self._client = client
        self._client_was_injected = client is not None
        self._dependency_error_cls = dependency_error_cls
        self._enabled_check = enabled_check
        self._lock = threading.Lock()
        self._in_flight: dict[int, int] = {}
        self._retired_clients: dict[int, Any] = {}

    @property
    def client_was_injected(self) -> bool:
        return self._client_was_injected

    def ensure_dependency(self) -> None:
        if QdrantClient is None or models is None:
            raise self._dependency_error_cls(
                "qdrant-client is not installed. Please run `uv sync` first."
            )

    def create_client(self, timeout_seconds: int):
        if self._enabled_check is not None:
            self._enabled_check()
        self.ensure_dependency()
        return QdrantClient(
            url=self.url,
            api_key=(self.api_key or None),
            timeout=timeout_seconds,
            trust_env=False,
            # 新版 SDK 需同时兼容未升级的 Qdrant v1.12.x 服务端，关闭跨次版本告警。
            check_compatibility=False,
        )

    def get_client(self):
        with self._lock:
            if self._client is None:
                self._client = self.create_client(CLIENT_TIMEOUT_SECONDS)
            return self._client

    @contextmanager
    def borrow_client(self):
        """借用共享客户端并做在途引用计数，避免后台写重试 close 打断并发读请求。"""
        with self._lock:
            if self._client is None:
                self._client = self.create_client(CLIENT_TIMEOUT_SECONDS)
            client = self._client
            key = id(client)
            self._in_flight[key] = self._in_flight.get(key, 0) + 1
        try:
            yield client
        finally:
            to_close = None
            with self._lock:
                remaining = self._in_flight.get(key, 1) - 1
                if remaining <= 0:
                    self._in_flight.pop(key, None)
                    to_close = self._retired_clients.pop(key, None)
                else:
                    self._in_flight[key] = remaining
            if to_close is not None:
                to_close.close()

    def discard_client(self, failed_client: Any | None = None) -> None:
        if self._client_was_injected:
            return
        to_close = None
        with self._lock:
            if self._client is None:
                return
            if failed_client is not None and self._client is not failed_client:
                return
            client, self._client = self._client, None
            key = id(client)
            if self._in_flight.get(key, 0) > 0:
                self._retired_clients[key] = client
            else:
                to_close = client
        if to_close is not None:
            to_close.close()

    def upsert_points(
        self,
        points: Sequence[Any],
        *,
        collection_name: str,
    ) -> None:
        for retry_index in range(len(UPSERT_RETRY_DELAYS_SECONDS) + 1):
            client = None
            try:
                with self.borrow_client() as client:
                    client.upsert(
                        collection_name=collection_name,
                        points=points,
                        wait=True,
                    )
                return
            except ResponseHandlingException as exc:
                self.discard_client(client)
                if retry_index == len(UPSERT_RETRY_DELAYS_SECONDS):
                    raise
                delay_seconds = UPSERT_RETRY_DELAYS_SECONDS[retry_index]
                logger.warning(
                    "Retrying Qdrant upsert after connection failure collection={} retry={}/{} delay_seconds={} detail={}",
                    collection_name,
                    retry_index + 1,
                    len(UPSERT_RETRY_DELAYS_SECONDS),
                    delay_seconds,
                    exc,
                )
                time.sleep(delay_seconds)

    def collection_exists(
        self,
        collection_name: str,
        client: Any | None = None,
    ) -> bool:
        target = client if client is not None else self.get_client()
        return bool(target.collection_exists(collection_name))


def _ensure_image_search_enabled() -> None:
    if not image_search_enabled():
        raise RuntimeError("图片与文字搜图未启用")


def prepare_vector(vector: Sequence[float]) -> list[float]:
    return [float(item) for item in vector]


def normalize_cosine_score(raw_score: Any) -> float:
    return max(0.0, min(1.0, (float(raw_score or 0.0) + 1.0) / 2.0))


def _enum_value(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


class QdrantDenseVectorStore:
    """图搜稠密向量集合基类（缩略图 / 剧情图共享建表、配置升级、索引与检索）。"""

    COLLECTION_NAME: str = ""
    PAYLOAD_INDEX_FIELDS: tuple[str, ...] = ()
    HNSW_M = 16
    HNSW_EF_CONSTRUCT = 128
    HNSW_EF_SEARCH = 128
    # 后台 HNSW rebuild 默认会用满所有 CPU 核，这里显式限死并发，避免索引任务把宿主机拖垮。
    MAX_OPTIMIZATION_THREADS = 1
    HNSW_MAX_INDEXING_THREADS = 2
    # 单位为 KB（200 MB）：避免小批量增量频繁触发大段合并重写，同时控制未索引暴力扫描上限。
    INDEXING_THRESHOLD = 200000
    # 限制单个段体积（KB，500 MB），避免增量合并把数 GB 老段整块拖出重写 HNSW。
    MAX_SEGMENT_SIZE = 500000

    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        self._conn = QdrantConnection(
            url=url,
            api_key=api_key,
            client=client,
            enabled_check=_ensure_image_search_enabled,
        )
        self.url = self._conn.url
        self.api_key = self._conn.api_key
        self.collection_name = self.COLLECTION_NAME

    def _has_collection(self, client: Any | None = None) -> bool:
        return self._conn.collection_exists(self.collection_name, client=client)

    def ensure_table(self, vector_size: int) -> None:
        if vector_size <= 0:
            raise ValueError("vector_size must be positive")
        self._conn.ensure_dependency()
        with self._conn.borrow_client() as client:
            if self._has_collection(client=client):
                self._validate_collection(vector_size, client=client)
                # 历史部署可能未设线程/阈值上限，对齐到当前配置避免 HNSW rebuild 打满 CPU。
                self._apply_runtime_config(client=client)
                return
            client.create_collection(
                collection_name=self.collection_name,
                vectors_config=models.VectorParams(
                    size=int(vector_size),
                    distance=models.Distance.COSINE,
                    datatype=models.Datatype.FLOAT16,
                    on_disk=True,
                ),
                hnsw_config=models.HnswConfigDiff(
                    m=self.HNSW_M,
                    ef_construct=self.HNSW_EF_CONSTRUCT,
                    max_indexing_threads=self.HNSW_MAX_INDEXING_THREADS,
                    on_disk=True,
                ),
                optimizers_config=models.OptimizersConfigDiff(
                    max_optimization_threads=self.MAX_OPTIMIZATION_THREADS,
                    indexing_threshold=self.INDEXING_THRESHOLD,
                    max_segment_size=self.MAX_SEGMENT_SIZE,
                ),
                # 非索引 payload 落盘，避免普通元数据常驻内存。
                on_disk_payload=True,
            )

    def _validate_collection(self, expected_size: int, *, client: Any | None = None) -> None:
        target = client if client is not None else self._conn.get_client()
        info = target.get_collection(self.collection_name)
        vector_params = self._get_vector_params(info)
        if vector_params is None:
            return
        actual_size = getattr(vector_params, "size", None)
        if actual_size is not None and int(actual_size) != int(expected_size):
            raise ValueError(
                f"Qdrant collection `{self.collection_name}` vector size mismatch: "
                f"expected={expected_size}, actual={actual_size}"
            )
        actual_distance = getattr(vector_params, "distance", None)
        if actual_distance is not None and actual_distance != models.Distance.COSINE:
            raise ValueError(
                f"Qdrant collection `{self.collection_name}` distance mismatch: "
                f"expected=cosine, actual={actual_distance}"
            )
        actual_dtype = getattr(vector_params, "datatype", None)
        if actual_dtype is not None and actual_dtype != models.Datatype.FLOAT16:
            raise ValueError(
                f"Qdrant collection `{self.collection_name}` vector dtype mismatch: "
                f"expected=float16, actual={actual_dtype}"
            )

    def _apply_runtime_config(self, *, client: Any | None = None) -> None:
        target = client if client is not None else self._conn.get_client()
        try:
            info = target.get_collection(self.collection_name)
        except Exception as exc:
            logger.warning(
                "Skip qdrant runtime config diff collection={} detail={}",
                self.collection_name,
                exc,
            )
            return

        config = getattr(info, "config", None)
        optimizer_cfg = getattr(config, "optimizer_config", None)
        hnsw_cfg = getattr(config, "hnsw_config", None)
        optimizers_patch: dict[str, Any] = {}
        if optimizer_cfg is not None:
            if getattr(optimizer_cfg, "max_optimization_threads", None) != self.MAX_OPTIMIZATION_THREADS:
                optimizers_patch["max_optimization_threads"] = self.MAX_OPTIMIZATION_THREADS
            if getattr(optimizer_cfg, "indexing_threshold", None) != self.INDEXING_THRESHOLD:
                optimizers_patch["indexing_threshold"] = self.INDEXING_THRESHOLD
            if getattr(optimizer_cfg, "max_segment_size", None) != self.MAX_SEGMENT_SIZE:
                optimizers_patch["max_segment_size"] = self.MAX_SEGMENT_SIZE

        hnsw_patch: dict[str, Any] = {}
        if (
            hnsw_cfg is not None
            and getattr(hnsw_cfg, "max_indexing_threads", None) != self.HNSW_MAX_INDEXING_THREADS
        ):
            hnsw_patch["max_indexing_threads"] = self.HNSW_MAX_INDEXING_THREADS
        if not optimizers_patch and not hnsw_patch:
            return

        kwargs: dict[str, Any] = {"collection_name": self.collection_name}
        if optimizers_patch:
            kwargs["optimizers_config"] = models.OptimizersConfigDiff(**optimizers_patch)
        if hnsw_patch:
            kwargs["hnsw_config"] = models.HnswConfigDiff(**hnsw_patch)
        try:
            target.update_collection(**kwargs)
        except Exception as exc:
            logger.warning(
                "Qdrant collection config upgrade failed collection={} detail={}",
                self.collection_name,
                exc,
            )

    def restore_runtime_config(self) -> None:
        """若集合存在且运行参数偏离目标值（如异常中断遗留 indexing_threshold=0），自动修正回默认配置。"""
        try:
            with self._conn.borrow_client() as client:
                if not self._has_collection(client=client):
                    return
                self._apply_runtime_config(client=client)
        except Exception as exc:
            logger.warning(
                "Qdrant runtime config restore failed collection={} detail={}",
                self.collection_name,
                exc,
            )

    def set_bulk_indexing_mode(self, enabled: bool) -> None:
        """大批量建库/重建期临时关闭后台建图（indexing_threshold=0），结束后恢复以削减合并写放大。"""
        if not self._has_collection():
            return
        threshold = 0 if enabled else self.INDEXING_THRESHOLD
        max_attempts = 1 if enabled else 2
        for attempt in range(1, max_attempts + 1):
            try:
                with self._conn.borrow_client() as client:
                    client.update_collection(
                        collection_name=self.collection_name,
                        optimizers_config=models.OptimizersConfigDiff(
                            indexing_threshold=threshold
                        ),
                    )
                return
            except Exception as exc:
                if attempt < max_attempts:
                    continue
                logger.warning(
                    "Qdrant bulk indexing mode toggle failed collection={} enabled={} detail={}",
                    self.collection_name,
                    enabled,
                    exc,
                )

    @staticmethod
    def _get_vector_params(collection_info: Any) -> Any | None:
        params = getattr(getattr(collection_info, "config", None), "params", None)
        vectors = getattr(params, "vectors", None)
        if isinstance(vectors, dict):
            return vectors.get("") or next(iter(vectors.values()), None)
        return vectors

    @staticmethod
    def _is_existing_index_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return "index" in message and ("exist" in message or "already" in message)

    def ensure_scalar_indices(self) -> None:
        if not self._has_collection():
            return
        client = self._conn.get_client()
        for field_name in self.PAYLOAD_INDEX_FIELDS:
            try:
                client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=field_name,
                    field_schema=models.IntegerIndexParams(
                        type=models.IntegerIndexType.INTEGER,
                        lookup=True,
                        range=False,
                        on_disk=True,
                    ),
                    wait=True,
                )
            except Exception as exc:
                if self._is_existing_index_error(exc):
                    continue
                raise

    def inspect_status(self) -> dict[str, Any]:
        status: dict[str, Any] = {
            "healthy": True,
            "url": self.url,
            "collection_name": self.collection_name,
            "exists": False,
            "points_count": None,
            "vector_size": None,
            "vector_dtype": None,
            "collection_status": None,
            "error": None,
        }
        try:
            if not self._has_collection():
                return status
            info = self._conn.get_client().get_collection(self.collection_name)
            vector_params = self._get_vector_params(info)
            status.update(
                {
                    "exists": True,
                    "points_count": int(getattr(info, "points_count", 0) or 0),
                    "vector_size": (
                        int(vector_params.size)
                        if vector_params is not None and getattr(vector_params, "size", None) is not None
                        else None
                    ),
                    "vector_dtype": (
                        _enum_value(getattr(vector_params, "datatype", None))
                        if vector_params
                        else None
                    ),
                    "collection_status": _enum_value(getattr(info, "status", None)),
                }
            )
            return status
        except Exception as exc:
            status["healthy"] = False
            status["error"] = str(exc)
            return status

    def delete_by_ids(self, record_ids: Sequence[int]) -> None:
        if not record_ids or not self._has_collection():
            return
        unique_ids = [int(item) for item in dict.fromkeys(record_ids)]
        self._conn.get_client().delete(
            collection_name=self.collection_name,
            points_selector=models.PointIdsList(points=unique_ids),
            wait=True,
        )

    def clear(self) -> None:
        if self._conn.client_was_injected:
            client = self._conn.get_client()
            if self._has_collection(client):
                client.delete_collection(collection_name=self.collection_name)
            return

        client = self._conn.create_client(CLEAR_TIMEOUT_SECONDS)
        try:
            if self._has_collection(client):
                client.delete_collection(
                    collection_name=self.collection_name,
                    timeout=CLEAR_TIMEOUT_SECONDS,
                )
        finally:
            client.close()

    @staticmethod
    def _build_filter(
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
        extra_must: Sequence[Any] | None = None,
    ) -> Any | None:
        must = []
        must_not = []
        if movie_ids:
            include_ids = [int(item) for item in dict.fromkeys(movie_ids)]
            must.append(models.FieldCondition(key="movie_id", match=models.MatchAny(any=include_ids)))
        if extra_must:
            must.extend(extra_must)
        if exclude_movie_ids:
            excluded_ids = [int(item) for item in dict.fromkeys(exclude_movie_ids)]
            must_not.append(
                models.FieldCondition(key="movie_id", match=models.MatchAny(any=excluded_ids))
            )
        if not must and not must_not:
            return None
        return models.Filter(must=must or None, must_not=must_not or None)

    def _parse_hit(self, point: Any):
        raise NotImplementedError

    def retrieve_vectors(
        self, record_ids: Sequence[int], *, raise_on_error: bool = False
    ) -> dict[int, list[float]]:
        """批量取出已索引点的稠密向量；404 集合缺失返回空映射，其余错误按 raise_on_error 处理。"""
        unique_ids = [int(item) for item in dict.fromkeys(record_ids)]
        if not unique_ids:
            return {}
        try:
            with self._conn.borrow_client() as client:
                points = client.retrieve(
                    collection_name=self.collection_name,
                    ids=unique_ids,
                    with_payload=False,
                    with_vectors=True,
                )
        except Exception as exc:
            if isinstance(exc, UnexpectedResponse) and exc.status_code == 404:
                return {}
            logger.warning("Qdrant dense vector retrieve failed collection={} detail={}", self.collection_name, exc)
            if raise_on_error:
                raise QdrantStoreError(str(exc)) from exc
            return {}

        vectors: dict[int, list[float]] = {}
        for point in points:
            vector = getattr(point, "vector", None)
            if isinstance(vector, dict):
                vector = vector.get("") or next(iter(vector.values()), None)
            if isinstance(vector, Sequence) and not isinstance(vector, (str, bytes)):
                vectors[int(point.id)] = [float(item) for item in vector]
        return vectors

    def search(
        self,
        query_vector: Sequence[float],
        limit: int = 20,
        offset: int = 0,
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
        *,
        extra_must: Sequence[Any] | None = None,
        raise_on_error: bool = False,
    ) -> list:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        try:
            with self._conn.borrow_client() as client:
                result = client.query_points(
                    collection_name=self.collection_name,
                    query=prepare_vector(query_vector),
                    limit=int(limit),
                    offset=int(offset),
                    query_filter=self._build_filter(
                        movie_ids=movie_ids, exclude_movie_ids=exclude_movie_ids, extra_must=extra_must
                    ),
                    search_params=models.SearchParams(hnsw_ef=self.HNSW_EF_SEARCH),
                    with_payload=True,
                    with_vectors=False,
                )
        except Exception as exc:
            if isinstance(exc, UnexpectedResponse) and exc.status_code == 404:
                return []
            logger.warning("Qdrant dense vector search failed collection={} detail={}", self.collection_name, exc)
            if raise_on_error:
                raise QdrantStoreError(str(exc)) from exc
            return []
        return [self._parse_hit(point) for point in result.points]
