"""影片视觉吸引力增量打分任务：纯消费 Qdrant 已索引向量同步计算正片与封面剧照分。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from loguru import logger
from peewee import fn

from src.config.optional_services import image_search_enabled
from src.model import (
    ImageSearchIndexState,
    Media,
    MediaThumbnail,
    Movie,
    MoviePlotImage,
)
from src.model.base import get_database
from src.service.discovery.qdrant_cover_image_store import get_qdrant_cover_image_store
from src.service.discovery.qdrant_plot_image_store import get_qdrant_plot_image_store
from src.service.discovery.qdrant_thumbnail_store import get_qdrant_thumbnail_store
from src.service.discovery.visual_appeal_scorer import (
    MAX_PLOT_FRAMES,
    expected_embedding_space_id,
    score_cover_appeal,
    score_media_appeal,
    target_model_version,
)
from src.service.helpers import emit_progress

MOVIE_VISUAL_APPEAL_SYNC_TASK_KEY = "movie_visual_appeal_sync"

COVER_BATCH_SIZE = 64
MEDIA_BATCH_SIZE = 32
QDRANT_RETRIEVE_BATCH_SIZE = 512
TRIM_EDGE_SECONDS = 180
SHORT_MEDIA_THRESHOLD_SECONDS = 600


def select_middle_thumbnail_ids(
    items: Sequence[tuple[int, int]],
    duration_seconds: int,
) -> list[int]:
    """按训练期一致规则剔除片头片尾各 3 分钟（短片按前后 10% 兜底），保留全部中间帧。"""
    if not items:
        return []
    max_offset = max(int(duration_seconds or 0), items[-1][1])
    if max_offset >= SHORT_MEDIA_THRESHOLD_SECONDS:
        kept = [
            thumb_id
            for thumb_id, offset in items
            if TRIM_EDGE_SECONDS <= offset <= max_offset - TRIM_EDGE_SECONDS
        ]
    else:
        low = int(max_offset * 0.10)
        high = int(max_offset * 0.90)
        kept = [thumb_id for thumb_id, offset in items if low <= offset <= high]
    return kept if kept else [thumb_id for thumb_id, _ in items]


def _retrieve_vectors_chunked(store, record_ids: Sequence[int]) -> dict[int, list[float]]:
    unique_ids = list(dict.fromkeys(int(item) for item in record_ids))
    if not unique_ids:
        return {}
    vectors: dict[int, list[float]] = {}
    for start in range(0, len(unique_ids), QDRANT_RETRIEVE_BATCH_SIZE):
        chunk = unique_ids[start : start + QDRANT_RETRIEVE_BATCH_SIZE]
        vectors.update(store.retrieve_vectors(chunk))
    return vectors


def _sample_uniform_ids(ids: Sequence[int], limit: int) -> list[int]:
    if len(ids) <= limit:
        return list(ids)
    step = (len(ids) - 1) / (limit - 1)
    return [ids[round(i * step)] for i in range(limit)]


def _version_mismatch_condition(version_field, commercial_version: str, fc2_version: str):
    is_fc2 = fn.UPPER(Movie.movie_number).startswith("FC2")
    return (
        version_field.is_null(True)
        | (is_fc2 & (version_field != fc2_version))
        | (~is_fc2 & (version_field != commercial_version))
    )


def _cover_candidate_query(*, force: bool, commercial_version: str, fc2_version: str):
    indexed_plot_exists = fn.EXISTS(
        MoviePlotImage.select(MoviePlotImage.id).where(
            MoviePlotImage.movie_id == Movie.id,
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
    )
    cover_indexed = Movie.cover_image.is_null(False) & (
        Movie.cover_image_search_index_status
        == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    )
    # 封面待索引时先等待封面入库，避免误用无封面降级分支打出偏差分；
    # 仅在影片无封面或封面索引失败时，才用已索引剧照降级打分。
    plot_fallback_ready = (
        Movie.cover_image.is_null(True)
        | (
            Movie.cover_image_search_index_status
            == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED
        )
    ) & indexed_plot_exists
    query = Movie.select(
        Movie.id,
        Movie.movie_number,
        Movie.cover_image,
        Movie.cover_image_search_index_status,
    ).where(cover_indexed | plot_fallback_ready)
    if not force:
        query = query.where(
            _version_mismatch_condition(
                Movie.cover_appeal_version,
                commercial_version,
                fc2_version,
            )
        )
    return query.order_by(Movie.id.asc())


def _media_candidate_query(*, force: bool, commercial_version: str, fc2_version: str):
    indexed_thumb_exists = fn.EXISTS(
        Media.select(Media.id)
        .join(MediaThumbnail, on=(MediaThumbnail.media == Media.id))
        .where(
            Media.movie == Movie.movie_number,
            Media.valid == True,
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
    )
    query = Movie.select(Movie.id, Movie.movie_number).where(indexed_thumb_exists)
    if not force:
        query = query.where(
            _version_mismatch_condition(
                Movie.media_appeal_version,
                commercial_version,
                fc2_version,
            )
        )
    return query.order_by(Movie.id.asc())


def _score_cover_batch(
    batch_rows: Sequence[dict[str, Any]],
    *,
    cover_store,
    plot_store,
) -> tuple[int, int, int]:
    movie_ids = [int(row["id"]) for row in batch_rows]

    # 1. 批量拉取本批影片已入 Qdrant 的封面向量。
    indexed_cover_movie_ids = [
        int(row["id"])
        for row in batch_rows
        if row.get("cover_image") is not None
        and int(row["cover_image_search_index_status"])
        == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    ]
    cover_vectors = _retrieve_vectors_chunked(cover_store, indexed_cover_movie_ids)

    # 2. 批量拉取本批影片已入 Qdrant 的剧照向量。
    plot_ids_by_movie: dict[int, list[int]] = {}
    for movie_id, plot_id in (
        MoviePlotImage.select(MoviePlotImage.movie_id, MoviePlotImage.id)
        .where(
            MoviePlotImage.movie_id.in_(movie_ids),
            MoviePlotImage.image_search_index_status
            == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        .order_by(MoviePlotImage.movie_id.asc(), MoviePlotImage.id.asc())
        .tuples()
    ):
        plot_ids_by_movie.setdefault(int(movie_id), []).append(int(plot_id))

    sampled_plot_ids_by_movie = {
        movie_id: _sample_uniform_ids(plot_ids, MAX_PLOT_FRAMES)
        for movie_id, plot_ids in plot_ids_by_movie.items()
    }
    all_plot_ids = [
        pid for pids in sampled_plot_ids_by_movie.values() for pid in pids
    ]
    plot_vectors_by_id = _retrieve_vectors_chunked(plot_store, all_plot_ids)

    # 3. 纯 NumPy 推理并按批写库。
    updates: list[tuple[int, float, str]] = []
    skipped = 0
    failed = 0
    for row in batch_rows:
        movie_id = int(row["id"])
        movie_number = str(row["movie_number"])
        cov_vec = cover_vectors.get(movie_id)
        p_vecs = [
            plot_vectors_by_id[pid]
            for pid in sampled_plot_ids_by_movie.get(movie_id, ())
            if pid in plot_vectors_by_id
        ]
        if cov_vec is None and not p_vecs:
            skipped += 1
            continue
        try:
            score, version = score_cover_appeal(
                movie_number,
                cover_vector=cov_vec,
                plot_vectors=p_vecs,
            )
        except Exception as exc:
            logger.warning(
                "Visual appeal cover scoring failed movie_id={} movie_number={} detail={}",
                movie_id,
                movie_number,
                exc,
            )
            failed += 1
            continue
        updates.append((movie_id, score, version))

    if updates:
        with get_database().atomic():
            for movie_id, score, version in updates:
                Movie.update(
                    cover_appeal_score=score,
                    cover_appeal_version=version,
                ).where(Movie.id == movie_id).execute()

    return len(updates), skipped, failed


def _select_primary_media_by_movie(
    movie_numbers: Sequence[str],
) -> dict[str, tuple[int, int]]:
    """每部影片选择有效媒体中已索引缩略图最多（同数取最新 media_id）的一条作为打分主媒体。"""
    if not movie_numbers:
        return {}
    rows = (
        Media.select(
            Media.movie,
            Media.id,
            Media.duration_seconds,
            fn.COUNT(MediaThumbnail.id),
        )
        .join(MediaThumbnail, on=(MediaThumbnail.media == Media.id))
        .where(
            Media.movie.in_(list(movie_numbers)),
            Media.valid == True,
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        .group_by(Media.movie, Media.id, Media.duration_seconds)
        .order_by(
            Media.movie.asc(),
            fn.COUNT(MediaThumbnail.id).desc(),
            Media.id.desc(),
        )
        .tuples()
    )
    selected: dict[str, tuple[int, int]] = {}
    for movie_number_raw, media_id, duration_seconds, _thumb_count in rows:
        movie_number = str(movie_number_raw)
        if movie_number not in selected:
            selected[movie_number] = (
                int(media_id),
                int(duration_seconds or 0),
            )
    return selected


def _score_media_batch(
    batch_rows: Sequence[dict[str, Any]],
    *,
    thumbnail_store,
) -> tuple[int, int, int]:
    movie_numbers = [str(row["movie_number"]) for row in batch_rows]
    primary_media = _select_primary_media_by_movie(movie_numbers)
    media_ids = [media_id for media_id, _ in primary_media.values()]
    if not media_ids:
        return 0, len(batch_rows), 0

    thumbs_by_media: dict[int, list[tuple[int, int]]] = {}
    for media_id, thumb_id, offset in (
        MediaThumbnail.select(
            MediaThumbnail.media_id,
            MediaThumbnail.id,
            MediaThumbnail.offset,
        )
        .where(
            MediaThumbnail.media_id.in_(media_ids),
            MediaThumbnail.image_search_index_status
            == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        .order_by(
            MediaThumbnail.media_id.asc(),
            MediaThumbnail.offset.asc(),
            MediaThumbnail.id.asc(),
        )
        .tuples()
    ):
        thumbs_by_media.setdefault(int(media_id), []).append((int(thumb_id), int(offset)))

    kept_ids_by_movie: dict[int, list[int]] = {}
    all_thumb_ids: list[int] = []
    for row in batch_rows:
        movie_id = int(row["id"])
        movie_number = str(row["movie_number"])
        media_info = primary_media.get(movie_number)
        if media_info is None:
            continue
        media_id, duration_seconds = media_info
        kept_ids = select_middle_thumbnail_ids(
            thumbs_by_media.get(media_id, ()),
            duration_seconds,
        )
        if kept_ids:
            kept_ids_by_movie[movie_id] = kept_ids
            all_thumb_ids.extend(kept_ids)

    thumb_vectors_by_id = _retrieve_vectors_chunked(thumbnail_store, all_thumb_ids)

    updates: list[tuple[int, float, str]] = []
    skipped = 0
    failed = 0
    for row in batch_rows:
        movie_id = int(row["id"])
        movie_number = str(row["movie_number"])
        t_vecs = [
            thumb_vectors_by_id[tid]
            for tid in kept_ids_by_movie.get(movie_id, ())
            if tid in thumb_vectors_by_id
        ]
        if not t_vecs:
            skipped += 1
            continue
        try:
            score, version = score_media_appeal(
                movie_number,
                thumbnail_vectors=t_vecs,
            )
        except Exception as exc:
            logger.warning(
                "Visual appeal media scoring failed movie_id={} movie_number={} detail={}",
                movie_id,
                movie_number,
                exc,
            )
            failed += 1
            continue
        updates.append((movie_id, score, version))

    if updates:
        with get_database().atomic():
            for movie_id, score, version in updates:
                Movie.update(
                    media_appeal_score=score,
                    media_appeal_version=version,
                ).where(Movie.id == movie_id).execute()

    return len(updates), skipped, failed


def sync_visual_appeal_scores(
    progress_callback=None,
    *,
    force: bool = False,
    cover_store=None,
    plot_store=None,
    thumbnail_store=None,
) -> dict[str, Any]:
    """增量同步全库影片的正片画面分与封面剧照分（纯 Qdrant 向量消费，零磁盘读图/GPU 推理）。"""
    injected = (
        cover_store is not None
        or plot_store is not None
        or thumbnail_store is not None
    )
    if not injected and not image_search_enabled():
        return {
            "status": "skipped",
            "reason": "image_search_disabled",
            "cover_scored": 0,
            "media_scored": 0,
        }

    expected_space = expected_embedding_space_id()
    index_state = ImageSearchIndexState.get_or_none(ImageSearchIndexState.id == 1)
    indexed_space_id = (
        (index_state.indexed_space_id or "").strip() if index_state is not None else ""
    )
    if indexed_space_id != expected_space:
        logger.warning(
            "Visual appeal sync skipped due to embedding space mismatch expected={} actual={}",
            expected_space,
            indexed_space_id or None,
        )
        return {
            "status": "skipped",
            "reason": "embedding_space_mismatch",
            "expected_space_id": expected_space,
            "actual_space_id": indexed_space_id or None,
            "cover_scored": 0,
            "media_scored": 0,
        }

    resolved_cover_store = cover_store or get_qdrant_cover_image_store()
    resolved_plot_store = plot_store or get_qdrant_plot_image_store()
    resolved_thumbnail_store = thumbnail_store or get_qdrant_thumbnail_store()

    comm_cover_ver = target_model_version("commercial", "cover")
    fc2_cover_ver = target_model_version("fc2", "cover")
    comm_media_ver = target_model_version("commercial", "media")
    fc2_media_ver = target_model_version("fc2", "media")

    media_total = _media_candidate_query(
        force=force,
        commercial_version=comm_media_ver,
        fc2_version=fc2_media_ver,
    ).count()
    cover_total = _cover_candidate_query(
        force=force,
        commercial_version=comm_cover_ver,
        fc2_version=fc2_cover_ver,
    ).count()

    stats: dict[str, Any] = {
        "status": "completed",
        "cover_candidates": int(cover_total),
        "cover_processed": 0,
        "cover_scored": 0,
        "cover_skipped": 0,
        "cover_failed": 0,
        "media_candidates": int(media_total),
        "media_processed": 0,
        "media_scored": 0,
        "media_skipped": 0,
        "media_failed": 0,
    }

    if media_total == 0 and cover_total == 0:
        emit_progress(
            progress_callback,
            stage="completed",
            stage_index=2,
            stage_count=2,
            current=0,
            total=0,
            text_key="tasks.movie_visual_appeal_sync.progress.completed",
            text_params={"cover_scored": 0, "media_scored": 0},
            summary_patch=stats,
        )
        return stats

    # 阶段 1/2：优先计算正片画面分（体量小、立即可见结果）。
    next_progress_at = 0.0
    last_media_id = 0
    while True:
        batch_rows = list(
            _media_candidate_query(
                force=force,
                commercial_version=comm_media_ver,
                fc2_version=fc2_media_ver,
            )
            .where(Movie.id > last_media_id)
            .limit(MEDIA_BATCH_SIZE)
            .dicts()
        )
        if not batch_rows:
            break
        last_media_id = int(batch_rows[-1]["id"])
        scored, skipped, failed = _score_media_batch(
            batch_rows,
            thumbnail_store=resolved_thumbnail_store,
        )
        stats["media_processed"] += len(batch_rows)
        stats["media_scored"] += scored
        stats["media_skipped"] += skipped
        stats["media_failed"] += failed

        if progress_callback is not None and time.monotonic() >= next_progress_at:
            emit_progress(
                progress_callback,
                stage="scoring_media",
                stage_index=1,
                stage_count=2,
                current=stats["media_processed"],
                total=media_total,
                text_key="tasks.movie_visual_appeal_sync.progress.media",
                text_params={
                    "current": stats["media_processed"],
                    "total": media_total,
                    "scored": stats["media_scored"],
                },
                summary_patch=stats,
            )
            next_progress_at = time.monotonic() + 2.0

    # 阶段 2/2：消费 Qdrant 已索引的封面与剧照向量计算封面剧照分。
    next_progress_at = 0.0
    last_cover_id = 0
    while True:
        batch_rows = list(
            _cover_candidate_query(
                force=force,
                commercial_version=comm_cover_ver,
                fc2_version=fc2_cover_ver,
            )
            .where(Movie.id > last_cover_id)
            .limit(COVER_BATCH_SIZE)
            .dicts()
        )
        if not batch_rows:
            break
        last_cover_id = int(batch_rows[-1]["id"])
        scored, skipped, failed = _score_cover_batch(
            batch_rows,
            cover_store=resolved_cover_store,
            plot_store=resolved_plot_store,
        )
        stats["cover_processed"] += len(batch_rows)
        stats["cover_scored"] += scored
        stats["cover_skipped"] += skipped
        stats["cover_failed"] += failed

        if progress_callback is not None and time.monotonic() >= next_progress_at:
            emit_progress(
                progress_callback,
                stage="scoring_covers",
                stage_index=2,
                stage_count=2,
                current=stats["cover_processed"],
                total=cover_total,
                text_key="tasks.movie_visual_appeal_sync.progress.covers",
                text_params={
                    "current": stats["cover_processed"],
                    "total": cover_total,
                    "scored": stats["cover_scored"],
                },
                summary_patch=stats,
            )
            next_progress_at = time.monotonic() + 2.0

    emit_progress(
        progress_callback,
        stage="completed",
        stage_index=2,
        stage_count=2,
        current=cover_total,
        total=cover_total,
        text_key="tasks.movie_visual_appeal_sync.progress.completed",
        text_params={
            "cover_scored": stats["cover_scored"],
            "media_scored": stats["media_scored"],
        },
        summary_patch=stats,
    )
    logger.info(
        "Finished visual appeal sync cover_scored={} cover_skipped={} cover_failed={} "
        "media_scored={} media_skipped={} media_failed={}",
        stats["cover_scored"],
        stats["cover_skipped"],
        stats["cover_failed"],
        stats["media_scored"],
        stats["media_skipped"],
        stats["media_failed"],
    )
    return stats
