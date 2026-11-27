"""Qdrant 向量存储公共基类：延迟导入依赖、客户端生命周期、写重试与稠密集合通用操作。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Generic, TypeVar

from loguru import logger

from src.config.config import settings
from src.config.optional_services import image_search_enabled

QdrantClient: Any = None
models: Any = None
ResponseHandlingException: Any = ()

HitT = TypeVar("HitT")


def load_qdrant_module() -> None:
    """延迟导入 qdrant-client：仅实际访问向量库时才需要，避免 API 进程启动即常驻约 30MB。"""
    global QdrantClient, models, ResponseHandlingException
    if QdrantClient is not None:
        return
    try:
        from qdrant_client import QdrantClient as client_class
        from qdrant_client import models as qdrant_models
        from qdrant_client.http.exceptions import (
            ResponseHandlingException as response_handling_exception,
        )
    except ImportError:  # pragma: no cover - 依赖缺失时由运行期错误明确暴露。
        return
    QdrantClient = client_class
    models = qdrant_models
    ResponseHandlingException = response_handling_exception


def qdrant_models() -> Any:
    """返回延迟导入后的 qdrant_client.models。"""
    load_qdrant_module()
    return models


class QdrantStoreBase:
    """共享 Qdrant 客户端连接管理与 transient 断连重试。"""

    CLIENT_TIMEOUT_SECONDS = 30
    UPSERT_RETRY_DELAYS_SECONDS = (3, 10, 20, 60, 60)
    _dependency_error_cls: type[Exception] = RuntimeError

    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        load_qdrant_module()
        self.url = (url or settings.qdrant.url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.qdrant.api_key
        self._client = client
        self._client_was_injected = client is not None

    def _ensure_enabled(self) -> None:
        return None

    @classmethod
    def _ensure_dependency(cls) -> None:
        if QdrantClient is None or models is None:
            raise cls._dependency_error_cls(
                "qdrant-client is not installed. Please run `uv sync` first."
            )

    def _create_client(self, timeout_seconds: int):
        self._ensure_enabled()
        self._ensure_dependency()
        return QdrantClient(
            url=self.url,
            api_key=(self.api_key or None),
            timeout=timeout_seconds,
            trust_env=False,
        )

    def _get_client(self):
        if self._client is None:
            self._client = self._create_client(self.CLIENT_TIMEOUT_SECONDS)
        return self._client

    def _discard_client(self) -> None:
        if self._client_was_injected:
            return
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def _upsert_points(
        self,
        points: Sequence[Any],
        *,
        collection_name: str,
    ) -> None:
        for retry_index in range(len(self.UPSERT_RETRY_DELAYS_SECONDS) + 1):
            try:
                self._get_client().upsert(
                    collection_name=collection_name,
                    points=points,
                    wait=True,
                )
                return
            except ResponseHandlingException as exc:
                self._discard_client()
                if retry_index == len(self.UPSERT_RETRY_DELAYS_SECONDS):
                    raise
                delay_seconds = self.UPSERT_RETRY_DELAYS_SECONDS[retry_index]
                logger.warning(
                    "Retrying Qdrant upsert after connection failure collection={} retry={}/{} delay_seconds={} detail={}",
                    collection_name,
                    retry_index + 1,
                    len(self.UPSERT_RETRY_DELAYS_SECONDS),
                    delay_seconds,
                    exc,
                )
                time.sleep(delay_seconds)

    def _collection_exists(
        self,
        collection_name: str,
        client: Any | None = None,
    ) -> bool:
        client = client if client is not None else self._get_client()
        collection_exists = getattr(client, "collection_exists", None)
        if callable(collection_exists):
            return bool(collection_exists(collection_name))
        try:
            client.get_collection(collection_name)
            return True
        except Exception:
            return False

    @staticmethod
    def _enum_value(value: Any) -> str | None:
        if value is None:
            return None
        return str(getattr(value, "value", value))


class QdrantDenseVectorStoreBase(QdrantStoreBase, Generic[HitT]):
    """图搜稠密向量集合基类（缩略图 / 剧情图共享建表、配置升级、索引与检索）。"""

    COLLECTION_NAME: str = ""
    PAYLOAD_INDEX_FIELDS: tuple[str, ...] = ()
    CLEAR_TIMEOUT_SECONDS = 300
    HNSW_M = 16
    HNSW_EF_CONSTRUCT = 128
    HNSW_EF_SEARCH = 128
    # 后台 HNSW rebuild 默认会用满所有 CPU 核，这里显式限死并发，避免索引任务把宿主机拖垮。
    MAX_OPTIMIZATION_THREADS = 1
    HNSW_MAX_INDEXING_THREADS = 2
    # 提高触发阈值降低 rebuild 频率，代价是“未索引区”变大、部分搜索走暴力扫描。
    INDEXING_THRESHOLD = 50000

    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str | None = None,
        client: Any | None = None,
    ) -> None:
        super().__init__(url=url, api_key=api_key, client=client)
        self.collection_name = self.COLLECTION_NAME

    def _ensure_enabled(self) -> None:
        if not image_search_enabled():
            raise RuntimeError("图片与文字搜图未启用")

    def _has_collection(self, client: Any | None = None) -> bool:
        return self._collection_exists(self.collection_name, client=client)

    def ensure_table(self, vector_size: int) -> None:
        if vector_size <= 0:
            raise ValueError("vector_size must be positive")
        self._ensure_dependency()
        client = self._get_client()
        if self._has_collection():
            self._validate_collection(vector_size)
            # 历史部署可能没设线程/阈值参数，走升级路径把配置对齐到当前期望值。
            self._apply_runtime_config()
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
            ),
            # 非索引 payload 落盘，避免普通元数据常驻内存。
            on_disk_payload=True,
        )

    def _validate_collection(self, expected_size: int) -> None:
        info = self._get_client().get_collection(self.collection_name)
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

    def _apply_runtime_config(self) -> None:
        """把现有集合的 optimizer / hnsw 关键参数对齐到当前期望值（仅影响未来 rebuild）。"""
        client = self._get_client()
        try:
            info = client.get_collection(self.collection_name)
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

        hnsw_patch: dict[str, Any] = {}
        if (
            hnsw_cfg is not None
            and getattr(hnsw_cfg, "max_indexing_threads", None) != self.HNSW_MAX_INDEXING_THREADS
        ):
            hnsw_patch["max_indexing_threads"] = self.HNSW_MAX_INDEXING_THREADS

        if not optimizers_patch and not hnsw_patch:
            return

        logger.info(
            "Upgrading qdrant collection config collection={} optimizers_patch={} hnsw_patch={}",
            self.collection_name,
            optimizers_patch,
            hnsw_patch,
        )
        kwargs: dict[str, Any] = {"collection_name": self.collection_name}
        if optimizers_patch:
            kwargs["optimizers_config"] = models.OptimizersConfigDiff(**optimizers_patch)
        if hnsw_patch:
            kwargs["hnsw_config"] = models.HnswConfigDiff(**hnsw_patch)
        try:
            client.update_collection(**kwargs)
        except Exception as exc:
            logger.warning(
                "Qdrant collection config upgrade failed collection={} detail={}",
                self.collection_name,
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
        client = self._get_client()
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
            info = self._get_client().get_collection(self.collection_name)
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
                        self._enum_value(getattr(vector_params, "datatype", None))
                        if vector_params
                        else None
                    ),
                    "collection_status": self._enum_value(getattr(info, "status", None)),
                }
            )
            return status
        except Exception as exc:
            status["healthy"] = False
            status["error"] = str(exc)
            return status

    @staticmethod
    def _prepare_vector(vector: Sequence[float]) -> list[float]:
        return [float(item) for item in vector]

    @staticmethod
    def _normalize_cosine_score(raw_score: Any) -> float:
        return max(0.0, min(1.0, (float(raw_score or 0.0) + 1.0) / 2.0))

    def delete_by_ids(self, record_ids: Sequence[int]) -> None:
        if not record_ids or not self._has_collection():
            return
        unique_ids = [int(item) for item in dict.fromkeys(record_ids)]
        self._get_client().delete(
            collection_name=self.collection_name,
            points_selector=models.PointIdsList(points=unique_ids),
            wait=True,
        )

    def clear(self) -> None:
        if self._client_was_injected:
            client = self._get_client()
            if self._has_collection(client):
                client.delete_collection(collection_name=self.collection_name)
            return

        client = self._create_client(self.CLEAR_TIMEOUT_SECONDS)
        try:
            if self._has_collection(client):
                client.delete_collection(
                    collection_name=self.collection_name,
                    timeout=self.CLEAR_TIMEOUT_SECONDS,
                )
        finally:
            client.close()

    @staticmethod
    def _build_filter(
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
    ) -> Any | None:
        must = []
        must_not = []
        if movie_ids:
            include_ids = [int(item) for item in dict.fromkeys(movie_ids)]
            must.append(models.FieldCondition(key="movie_id", match=models.MatchAny(any=include_ids)))
        if exclude_movie_ids:
            excluded_ids = [int(item) for item in dict.fromkeys(exclude_movie_ids)]
            must_not.append(
                models.FieldCondition(key="movie_id", match=models.MatchAny(any=excluded_ids))
            )
        if not must and not must_not:
            return None
        return models.Filter(must=must or None, must_not=must_not or None)

    def _parse_hit(self, point: Any) -> HitT:
        raise NotImplementedError

    def search(
        self,
        query_vector: Sequence[float],
        limit: int = 20,
        offset: int = 0,
        movie_ids: Sequence[int] | None = None,
        exclude_movie_ids: Sequence[int] | None = None,
    ) -> list[HitT]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        try:
            if not self._has_collection():
                return []
            result = self._get_client().query_points(
                collection_name=self.collection_name,
                query=self._prepare_vector(query_vector),
                limit=int(limit),
                offset=int(offset),
                query_filter=self._build_filter(
                    movie_ids=movie_ids, exclude_movie_ids=exclude_movie_ids
                ),
                search_params=models.SearchParams(hnsw_ef=self.HNSW_EF_SEARCH),
                with_payload=True,
                with_vectors=False,
            )
        except Exception as exc:
            logger.warning(
                "Qdrant dense vector search failed collection={} detail={}",
                self.collection_name,
                exc,
            )
            return []
        return [self._parse_hit(point) for point in result.points]
