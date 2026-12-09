"""基于 Qdrant 稀疏向量的影片相似度索引与查询。"""

from __future__ import annotations

import hashlib
import math
import time
from collections import defaultdict
from collections.abc import Iterator, Sequence

from loguru import logger
from peewee import fn
from pydantic import BaseModel, ConfigDict

from src.common.errors import ApiError
from src.config.optional_services import movie_similarity_enabled
from src.model import Movie, MovieActor, MovieTag
from src.service.catalog.movie_query_service import load_movie_cards_by_ids
from src.service.discovery.qdrant_movie_similarity_store import (
    MovieSimilarityIndexError,
    MovieSimilarityIndexNotReadyError,
    MovieSimilaritySearchHit,
    MovieSimilarityUnavailableError,
    QdrantMovieSimilarityStore,
    get_qdrant_movie_similarity_store,
)
from src.service.helpers import (
    emit_progress,
    find_movie_by_number,
)

SIM_WEIGHT_ACTOR = 0.6
SIM_WEIGHT_TAG = 0.4
SIM_TOP_N = 50
INDEX_BATCH_SIZE = 1000
# 每轮取多少部影片的特征；分段读取避免全量结果集常驻内存，也不需要长事务。
FEATURE_PAGE_SIZE = 2000


class MovieSimilarityRecomputeParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force: bool = False


def _load_feature_document_frequencies(link_model, feature_field) -> dict[int, int]:
    rows = (
        link_model.select(feature_field, fn.COUNT(link_model.movie))
        .join(Movie, on=(link_model.movie == Movie.id))
        .where(Movie.is_collection == False)
        .group_by(feature_field)
        .tuples()
    )
    return {int(feature_id): int(count) for feature_id, count in rows}


def _load_feature_groups(
    link_model,
    feature_field,
    movie_ids: Sequence[int],
) -> dict[int, list[int]]:
    """取出指定影片分段内的全部特征，按影片聚合。"""
    groups: dict[int, list[int]] = defaultdict(list)
    rows = (
        link_model.select(link_model.movie, feature_field)
        .where(link_model.movie.in_(list(movie_ids)))
        .tuples()
    )
    for movie_id, feature_id in rows:
        groups[int(movie_id)].append(int(feature_id))
    return groups


def _iter_movie_features() -> Iterator[tuple[int, list[int], list[int]]]:
    """按影片 id 分段读取特征；段内一次取全，无需长事务与服务端游标。"""
    last_movie_id = 0
    while True:
        movie_ids = [
            int(movie_id)
            for (movie_id,) in Movie.select(Movie.id)
            .where(
                Movie.is_collection == False,
                Movie.id > last_movie_id,
            )
            .order_by(Movie.id)
            .limit(FEATURE_PAGE_SIZE)
            .tuples()
        ]
        if not movie_ids:
            return
        last_movie_id = movie_ids[-1]

        actor_groups = _load_feature_groups(MovieActor, MovieActor.actor, movie_ids)
        tag_groups = _load_feature_groups(MovieTag, MovieTag.tag, movie_ids)
        for movie_id in movie_ids:
            actor_ids = actor_groups.get(movie_id, [])
            tag_ids = tag_groups.get(movie_id, [])
            # 没有任何演员/标签的影片构造不出向量，直接跳过不入索引。
            if not actor_ids and not tag_ids:
                continue
            yield movie_id, actor_ids, tag_ids

        # 不满一页说明已经读到末尾，省掉一次必然为空的探测查询。
        if len(movie_ids) < FEATURE_PAGE_SIZE:
            return


def _build_sparse_vector(
    actor_ids: Sequence[int],
    tag_ids: Sequence[int],
    *,
    actor_df: dict[int, int],
    tag_df: dict[int, int],
    total_movies: int,
) -> tuple[list[int], list[float]]:
    # 文档频次先于特征扫描加载，重建期间新入库的演员/标签取 DF=0（IDF 拉满）。
    actor_idfs = [
        math.log((total_movies + 1) / (actor_df.get(actor_id, 0) + 1)) + 1.0
        for actor_id in actor_ids
    ]
    tag_idfs = [
        math.log((total_movies + 1) / (tag_df.get(tag_id, 0) + 1)) + 1.0
        for tag_id in tag_ids
    ]
    actor_norm = math.sqrt(sum(value * value for value in actor_idfs))
    tag_norm = math.sqrt(sum(value * value for value in tag_idfs))
    weighted_features = []
    if actor_norm > 0:
        actor_scale = math.sqrt(SIM_WEIGHT_ACTOR) / actor_norm
        weighted_features.extend(
            (actor_id * 2, idf * actor_scale)
            for actor_id, idf in zip(actor_ids, actor_idfs)
        )
    if tag_norm > 0:
        tag_scale = math.sqrt(SIM_WEIGHT_TAG) / tag_norm
        weighted_features.extend(
            (tag_id * 2 + 1, idf * tag_scale)
            for tag_id, idf in zip(tag_ids, tag_idfs)
        )
    weighted_features.sort(key=lambda item: item[0])
    return (
        [index for index, _ in weighted_features],
        [float(value) for _, value in weighted_features],
    )


def _purge_orphan_collections(store: QdrantMovieSimilarityStore) -> int:
    """清理历史遗留集合：alias 切换失败或进程中断都会留下未被引用的集合。"""
    active_collection = store.get_alias_target()
    purged_count = 0
    for collection_name in store.list_index_collections():
        if collection_name == active_collection:
            continue
        try:
            store.delete_collection(collection_name)
            purged_count += 1
        except MovieSimilarityIndexError as exc:
            logger.warning(
                "清理遗留影片相似度索引集合失败 collection={} detail={}",
                collection_name,
                exc,
            )
    if purged_count:
        logger.warning(
            "清理遗留影片相似度索引集合 purged_collections={}", purged_count
        )
    return purged_count


def _compute_catalog_feature_signature() -> tuple[int, str]:
    """计算非合集影片与演员/标签关系的轻量聚合签名，用于判定是否可跳过全量重建。"""
    movie_row = (
        Movie.select(
            fn.COUNT(Movie.id),
            fn.COALESCE(fn.MAX(Movie.id), 0),
            fn.COALESCE(fn.SUM(Movie.id), 0),
        )
        .where(Movie.is_collection == False)
        .tuples()
        .first()
        or (0, 0, 0)
    )
    actor_row = (
        MovieActor.select(
            fn.COUNT(MovieActor.id),
            fn.COALESCE(fn.MAX(MovieActor.id), 0),
            fn.COALESCE(fn.SUM(MovieActor.id), 0),
            fn.COALESCE(fn.SUM(MovieActor.actor), 0),
        )
        .join(Movie, on=(MovieActor.movie == Movie.id))
        .where(Movie.is_collection == False)
        .tuples()
        .first()
        or (0, 0, 0, 0)
    )
    tag_row = (
        MovieTag.select(
            fn.COUNT(MovieTag.id),
            fn.COALESCE(fn.MAX(MovieTag.id), 0),
            fn.COALESCE(fn.SUM(MovieTag.id), 0),
            fn.COALESCE(fn.SUM(MovieTag.tag), 0),
        )
        .join(Movie, on=(MovieTag.movie == Movie.id))
        .where(Movie.is_collection == False)
        .tuples()
        .first()
        or (0, 0, 0, 0)
    )
    payload = (
        f"m:{int(movie_row[0])}:{int(movie_row[1])}:{int(movie_row[2])}|"
        f"a:{int(actor_row[0])}:{int(actor_row[1])}:{int(actor_row[2])}:{int(actor_row[3])}|"
        f"t:{int(tag_row[0])}:{int(tag_row[1])}:{int(tag_row[2])}:{int(tag_row[3])}"
    )
    signature = hashlib.sha1(payload.encode("ascii")).hexdigest()[:12]
    return int(movie_row[0] or 0), signature


def _extract_collection_signature(
    collection_name: str | None, prefix: str
) -> str | None:
    if not collection_name or not collection_name.startswith(prefix):
        return None
    suffix = collection_name[len(prefix) :]
    signature, sep, tail = suffix.partition("_")
    if not sep or len(signature) != 12 or not tail.isdigit():
        return None
    return signature


def recompute_all(
    *,
    progress_callback=None,
    store: QdrantMovieSimilarityStore | None = None,
    force: bool = False,
) -> dict[str, int | str]:
    """流式重建完整索引，成功后原子切换查询 alias；片库特征未变化时默认跳过。"""
    resolved_store = store or get_qdrant_movie_similarity_store()
    total_movies, catalog_signature = _compute_catalog_feature_signature()
    active_collection = resolved_store.get_alias_target()
    if (
        not force
        and _extract_collection_signature(
            active_collection, resolved_store.COLLECTION_PREFIX
        )
        == catalog_signature
    ):
        logger.info(
            "Movie similarity recompute skipped: catalog unchanged total_movies={} signature={}",
            total_movies,
            catalog_signature,
        )
        skipped_stats: dict[str, int | str] = {
            "status": "skipped",
            "reason": "catalog_unchanged",
            "total_movies": total_movies,
            "indexed_movies": 0,
            "actor_features": 0,
            "tag_features": 0,
        }
        emit_progress(
            progress_callback,
            current=total_movies,
            total=total_movies,
            text_key="tasks.movie_similarity_recompute.progress.skipped",
            summary_patch=skipped_stats,
            force=True,
        )
        return skipped_stats

    logger.info("Movie similarity recompute started total_movies={}", total_movies)
    actor_df = _load_feature_document_frequencies(MovieActor, MovieActor.actor)
    tag_df = _load_feature_document_frequencies(MovieTag, MovieTag.tag)
    stats = {
        "total_movies": total_movies,
        "indexed_movies": 0,
        "actor_features": sum(actor_df.values()),
        "tag_features": sum(tag_df.values()),
    }
    emit_progress(
        progress_callback,
        current=0,
        total=total_movies,
        text_key="tasks.movie_similarity_recompute.progress.starting",
        summary_patch=stats,
    )

    _purge_orphan_collections(resolved_store)
    collection_name = (
        f"{resolved_store.COLLECTION_PREFIX}{catalog_signature}_{time.time_ns()}"
    )
    resolved_store.create_collection(collection_name)
    batch: list[tuple[int, list[int], list[float]]] = []

    def _flush_batch() -> None:
        """写入整批后再累加计数并上报，保证 stats 与索引内实际点数同步推进。"""
        if not batch:
            return
        resolved_store.upsert_sparse_points(collection_name, batch)
        stats["indexed_movies"] += len(batch)
        batch.clear()
        if (stats["indexed_movies"] // INDEX_BATCH_SIZE) % 10 == 0:
            logger.info(
                "Movie similarity recompute progress indexed={}/{}",
                stats["indexed_movies"],
                total_movies,
            )
        emit_progress(
            progress_callback,
            current=stats["indexed_movies"],
            total=total_movies,
            text_key="tasks.movie_similarity_recompute.progress.indexed",
            text_params={
                "indexed": stats["indexed_movies"],
                "total": total_movies,
            },
            summary_patch=stats,
        )

    try:
        for movie_id, actor_ids, tag_ids in _iter_movie_features():
            indices, values = _build_sparse_vector(
                actor_ids,
                tag_ids,
                actor_df=actor_df,
                tag_df=tag_df,
                total_movies=total_movies,
            )
            batch.append((movie_id, indices, values))
            if len(batch) >= INDEX_BATCH_SIZE:
                _flush_batch()
        _flush_batch()

        stored_count = resolved_store.count(collection_name)
        if stored_count != stats["indexed_movies"]:
            raise RuntimeError(
                "影片相似度索引点数校验失败 "
                f"expected={stats['indexed_movies']} actual={stored_count}"
            )
    except Exception:
        try:
            resolved_store.delete_collection(collection_name)
        except MovieSimilarityIndexError as cleanup_exc:
            logger.warning(
                "清理失败的影片相似度索引集合失败 collection={} detail={}",
                collection_name,
                cleanup_exc,
            )
        raise

    # alias 切换结果存在网络层歧义，切换报错时不能删除可能已激活的新集合。
    old_collection = resolved_store.activate_collection(collection_name)
    if old_collection and old_collection != collection_name:
        try:
            resolved_store.delete_collection(old_collection)
        except MovieSimilarityIndexError as exc:
            logger.warning(
                "清理旧影片相似度索引集合失败 collection={} detail={}",
                old_collection,
                exc,
            )

    emit_progress(
        progress_callback,
        current=total_movies,
        total=total_movies,
        text_key="tasks.movie_similarity_recompute.progress.completed",
        summary_patch=stats,
    )
    logger.info(
        "movie similarity index rebuilt total_movies={} indexed_movies={} "
        "actor_features={} tag_features={}",
        stats["total_movies"],
        stats["indexed_movies"],
        stats["actor_features"],
        stats["tag_features"],
    )
    return stats


def search_similar_movies(
    source_movie_ids: Sequence[int],
    *,
    limit: int = SIM_TOP_N,
    store: QdrantMovieSimilarityStore | None = None,
) -> dict[int, list[MovieSimilaritySearchHit]]:
    if not movie_similarity_enabled():
        return {movie_id: [] for movie_id in source_movie_ids}
    resolved_store = store or get_qdrant_movie_similarity_store()
    return resolved_store.search_many(source_movie_ids, limit=limit)


def list_similar_resources(
    movie_number: str,
    limit: int = 20,
    *,
    store: QdrantMovieSimilarityStore | None = None,
):
    from src.schema.catalog.movies import SimilarMovieListItemResource

    source_movie = find_movie_by_number(movie_number)
    if source_movie is None:
        raise ApiError(
            404,
            "movie_not_found",
            "影片不存在",
            {"movie_number": movie_number},
        )

    safe_limit = max(int(limit), 0)
    if safe_limit == 0:
        return []
    try:
        hits = search_similar_movies(
            [source_movie.id],
            limit=safe_limit,
            store=store,
        )[source_movie.id]
    except MovieSimilarityIndexNotReadyError as exc:
        raise ApiError(
            503,
            "movie_similarity_index_not_ready",
            "影片相似度索引尚未完成首次构建",
        ) from exc
    except MovieSimilarityUnavailableError as exc:
        # 与每日/瞬时推荐保持一致：Qdrant 故障只降级相似度信号，不让详情页整体报错。
        logger.warning(
            "相似影片查询跳过：影片相似度服务不可用 movie_number={} detail={}",
            movie_number,
            exc,
        )
        return []
    if not hits:
        return []

    target_ids = [hit.movie_id for hit in hits]
    score_by_target_id = {hit.movie_id: hit.score for hit in hits}
    cards_by_id = load_movie_cards_by_ids(target_ids, exclude_blacklisted=True)
    return [
        SimilarMovieListItemResource(
            **cards_by_id[target_id].model_dump(),
            similarity_score=score_by_target_id[target_id],
        )
        for target_id in target_ids
        if target_id in cards_by_id
    ]
