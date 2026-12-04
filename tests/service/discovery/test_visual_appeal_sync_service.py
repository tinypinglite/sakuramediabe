"""视觉吸引力增量同步服务测试（仅 mock 外部 Qdrant 向量存储边界）。"""

from __future__ import annotations

from datetime import datetime

import numpy as np

from src.model import (
    Image,
    ImageSearchIndexState,
    Movie,
    MoviePlotImage,
)
from src.service.discovery.visual_appeal_scorer import (
    EXPECTED_EMBEDDING_SPACE_ID,
    VECTOR_DIM,
    score_cover_appeal,
)
from src.service.discovery.visual_appeal_sync_service import sync_visual_appeal_scores


class _StubVectorStore:
    def __init__(self, vectors: dict[int, list[float]]) -> None:
        self._vectors = vectors
        self.requested_ids: list[int] = []

    def retrieve_vectors(self, record_ids) -> dict[int, list[float]]:
        self.requested_ids.extend(int(i) for i in record_ids)
        return {
            int(i): self._vectors[int(i)]
            for i in record_ids
            if int(i) in self._vectors
        }


def _make_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(0.0, 1.0, size=(VECTOR_DIM,)).astype(np.float32)
    vec /= np.linalg.norm(vec) + 1e-8
    return vec.tolist()


def test_sync_skips_when_embedding_space_mismatches(test_db):
    ImageSearchIndexState.create(id=1, indexed_space_id="other-model-v9")
    result = sync_visual_appeal_scores(
        cover_store=_StubVectorStore({}),
        plot_store=_StubVectorStore({}),
    )
    assert result["status"] == "skipped"
    assert result["reason"] == "embedding_space_mismatch"


def test_sync_scores_commercial_and_fc2_from_qdrant_and_respects_cover_index_state(
    test_db,
):
    ImageSearchIndexState.create(id=1, indexed_space_id=EXPECTED_EMBEDDING_SPACE_ID)

    cov_comm = Image.create(origin="movies/aa/SSIS-100/cover.jpg")
    cov_fc2 = Image.create(origin="movies/bb/FC2-PPV-999/cover.jpg")
    cov_pending = Image.create(origin="movies/cc/SSIS-200/cover.jpg")
    cov_failed = Image.create(origin="movies/dd/SSIS-300/cover.jpg")
    plot_img_1 = Image.create(origin="movies/aa/SSIS-100/p1.jpg")
    plot_img_2 = Image.create(origin="movies/bb/FC2-PPV-999/p1.jpg")
    plot_img_3 = Image.create(origin="movies/cc/SSIS-200/p1.jpg")
    plot_img_4 = Image.create(origin="movies/dd/SSIS-300/p1.jpg")

    m_comm = Movie.create(
        movie_number="SSIS-100",
        title="comm",
        cover_image=cov_comm,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    m_fc2 = Movie.create(
        movie_number="FC2-PPV-999",
        title="fc2",
        cover_image=cov_fc2,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    # 封面待索引影片即使已有剧照也应等待封面入库，不提前走无封面降级分支。
    m_pending = Movie.create(
        movie_number="SSIS-200",
        title="pending-cover",
        cover_image=cov_pending,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
    )
    # 封面索引失败但有已索引剧照时，应走剧照降级分支完成打分。
    m_failed_cover = Movie.create(
        movie_number="SSIS-300",
        title="failed-cover",
        cover_image=cov_failed,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED,
    )

    p1 = MoviePlotImage.create(
        movie=m_comm,
        image=plot_img_1,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    p2 = MoviePlotImage.create(
        movie=m_fc2,
        image=plot_img_2,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    p3 = MoviePlotImage.create(
        movie=m_pending,
        image=plot_img_3,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    p4 = MoviePlotImage.create(
        movie=m_failed_cover,
        image=plot_img_4,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )

    cover_store = _StubVectorStore({m_comm.id: _make_vec(100), m_fc2.id: _make_vec(101)})
    plot_store = _StubVectorStore(
        {p1.id: _make_vec(1), p2.id: _make_vec(2), p3.id: _make_vec(3), p4.id: _make_vec(4)}
    )
    progress_events: list[dict] = []

    first = sync_visual_appeal_scores(
        progress_callback=progress_events.append,
        cover_store=cover_store,
        plot_store=plot_store,
    )
    assert first["status"] == "completed"
    assert first["cover_scored"] == 3  # m_comm, m_fc2, m_failed_cover（跳过 m_pending）
    assert [e["stage"] for e in progress_events] == [
        "scoring_covers",
        "completed",
    ]
    assert set(cover_store.requested_ids) == {m_comm.id, m_fc2.id}

    reloaded_comm = Movie.get_by_id(m_comm.id)
    reloaded_fc2 = Movie.get_by_id(m_fc2.id)
    reloaded_pending = Movie.get_by_id(m_pending.id)
    reloaded_failed_cover = Movie.get_by_id(m_failed_cover.id)
    assert reloaded_comm.cover_appeal_version == "commercial_cover_v1"
    assert reloaded_fc2.cover_appeal_version == "fc2_cover_v1"
    assert reloaded_pending.cover_appeal_score is None
    assert reloaded_pending.cover_appeal_version is None
    assert reloaded_failed_cover.cover_appeal_version == "commercial_cover_v1"
    assert 0.0 <= reloaded_comm.cover_appeal_score <= 100.0
    assert 0.0 <= reloaded_fc2.cover_appeal_score <= 100.0
    assert 0.0 <= reloaded_failed_cover.cover_appeal_score <= 100.0

    # 二次增量运行版本已对齐，应 0 重复计算。
    second = sync_visual_appeal_scores(
        cover_store=cover_store,
        plot_store=plot_store,
    )
    assert second["cover_candidates"] == 0

    # force=True 应强制重算全部就绪影片。
    forced = sync_visual_appeal_scores(
        force=True,
        cover_store=cover_store,
        plot_store=plot_store,
    )
    assert forced["cover_scored"] == 3


def test_sync_passes_movie_release_date_for_era_cover_scoring(test_db):
    ImageSearchIndexState.create(id=1, indexed_space_id=EXPECTED_EMBEDDING_SPACE_ID)

    cov_old = Image.create(origin="movies/old/EBOD-318/cover.jpg")
    cov_new = Image.create(origin="movies/new/SONE-888/cover.jpg")
    plot_old = Image.create(origin="movies/old/EBOD-318/p1.jpg")
    plot_new = Image.create(origin="movies/new/SONE-888/p1.jpg")

    old_date = datetime(2013, 11, 13)
    new_date = datetime(2024, 6, 1)
    m_old = Movie.create(
        movie_number="EBOD-318",
        title="old",
        release_date=old_date,
        cover_image=cov_old,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    m_new = Movie.create(
        movie_number="SONE-888",
        title="new",
        release_date=new_date,
        cover_image=cov_new,
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    p_old = MoviePlotImage.create(
        movie=m_old,
        image=plot_old,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    p_new = MoviePlotImage.create(
        movie=m_new,
        image=plot_new,
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )

    shared_cov = _make_vec(2024)
    shared_plot = _make_vec(2025)
    result = sync_visual_appeal_scores(
        cover_store=_StubVectorStore({m_old.id: shared_cov, m_new.id: shared_cov}),
        plot_store=_StubVectorStore({p_old.id: shared_plot, p_new.id: shared_plot}),
    )
    assert result["cover_scored"] == 2

    reloaded_old = Movie.get_by_id(m_old.id)
    reloaded_new = Movie.get_by_id(m_new.id)
    expected_old, _ = score_cover_appeal(
        "EBOD-318",
        cover_vector=shared_cov,
        plot_vectors=[shared_plot],
        release_date=old_date,
    )
    expected_new, _ = score_cover_appeal(
        "SONE-888",
        cover_vector=shared_cov,
        plot_vectors=[shared_plot],
        release_date=new_date,
    )
    assert reloaded_old.cover_appeal_score == expected_old
    assert reloaded_new.cover_appeal_score == expected_new
    assert reloaded_old.cover_appeal_version == "commercial_cover_v1"
    assert reloaded_new.cover_appeal_version == "commercial_cover_v1"
