"""视觉吸引力增量同步服务测试（仅 mock 外部 Qdrant/嵌入/图片读取边界）。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from src.model import (
    Image,
    ImageSearchIndexState,
    Media,
    MediaLibrary,
    MediaThumbnail,
    Movie,
    MoviePlotImage,
)
from src.service.discovery import visual_appeal_sync_service
from src.service.discovery.visual_appeal_scorer import (
    EXPECTED_EMBEDDING_SPACE_ID,
    VECTOR_DIM,
)
from src.service.discovery.visual_appeal_sync_service import (
    select_middle_thumbnail_ids,
    sync_visual_appeal_scores,
)


class _StubEmbedder:
    def __init__(self, space_id: str = EXPECTED_EMBEDDING_SPACE_ID) -> None:
        self.space_id = space_id
        self.calls = 0

    def describe(self):
        return SimpleNamespace(space_id=self.space_id, dimension=VECTOR_DIM)

    def embed_images(self, payloads: list[bytes]) -> list[list[float]]:
        self.calls += 1
        out = []
        for idx, _payload in enumerate(payloads):
            rng = np.random.default_rng(1000 + self.calls * 100 + idx)
            vec = rng.normal(0.0, 1.0, size=(VECTOR_DIM,)).astype(np.float32)
            vec /= np.linalg.norm(vec) + 1e-8
            out.append(vec.tolist())
        return out


class _StubVectorStore:
    def __init__(self, vectors: dict[int, list[float]]) -> None:
        self._vectors = vectors
        self.requested_ids: list[int] = []

    def retrieve_vectors(self, record_ids) -> dict[int, list[float]]:
        self.requested_ids.extend(int(i) for i in record_ids)
        return {int(i): self._vectors[int(i)] for i in record_ids if int(i) in self._vectors}


def _make_vec(seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(0.0, 1.0, size=(VECTOR_DIM,)).astype(np.float32)
    vec /= np.linalg.norm(vec) + 1e-8
    return vec.tolist()


def test_select_middle_thumbnail_ids_trims_3min_and_handles_short_video():
    long_items = [(i, i * 60) for i in range(21)]  # 0s .. 1200s
    kept = select_middle_thumbnail_ids(long_items, duration_seconds=1200)
    assert kept == list(range(3, 18))  # 180s .. 1020s

    short_items = [(i, i * 30) for i in range(11)]  # 0s .. 300s
    kept_short = select_middle_thumbnail_ids(short_items, duration_seconds=300)
    assert kept_short == list(range(1, 10))  # 30s .. 270s (10%..90%)


def test_sync_skips_when_embedding_space_mismatches(test_db):
    ImageSearchIndexState.create(id=1, indexed_space_id="other-model-v9")
    result = sync_visual_appeal_scores(
        embedder=_StubEmbedder(),
        plot_store=_StubVectorStore({}),
        thumbnail_store=_StubVectorStore({}),
    )
    assert result["status"] == "skipped"
    assert result["reason"] == "embedding_space_mismatch"


def test_sync_scores_commercial_and_fc2_incrementally_and_picks_primary_media(
    test_db, monkeypatch
):
    ImageSearchIndexState.create(id=1, indexed_space_id=EXPECTED_EMBEDDING_SPACE_ID)
    monkeypatch.setattr(
        visual_appeal_sync_service,
        "read_image_bytes",
        lambda _origin: b"\xff\xd8\xff\xe0dummy-jpeg",
    )

    library = MediaLibrary.create(name="lib", provider_key="demo", provider_config={})
    cov_comm = Image.create(origin="movies/aa/SSIS-100/cover.jpg")
    cov_fc2 = Image.create(origin="movies/bb/FC2-PPV-999/cover.jpg")
    plot_img_1 = Image.create(origin="movies/aa/SSIS-100/p1.jpg")
    plot_img_2 = Image.create(origin="movies/bb/FC2-PPV-999/p1.jpg")
    thumb_img = Image.create(origin="movies/aa/SSIS-100/t.jpg")

    m_comm = Movie.create(movie_number="SSIS-100", title="comm", cover_image=cov_comm)
    m_fc2 = Movie.create(movie_number="FC2-PPV-999", title="fc2", cover_image=cov_fc2)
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

    # 商业片挂两条媒体：无效媒体 + 有效少帧媒体 + 有效多帧主媒体，只应选中有效多帧主媒体。
    invalid_media = Media.create(
        movie=m_comm, library=library, file_name="bad.mp4", duration_seconds=1200, valid=False
    )
    sparse_media = Media.create(
        movie=m_comm, library=library, file_name="sparse.mp4", duration_seconds=1200, valid=True
    )
    primary_media = Media.create(
        movie=m_comm, library=library, file_name="primary.mp4", duration_seconds=1200, valid=True
    )
    for off in (60, 240, 480, 720, 960, 1140):
        MediaThumbnail.create(
            media=invalid_media,
            image=thumb_img,
            offset=off,
            image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
    MediaThumbnail.create(
        media=sparse_media,
        image=thumb_img,
        offset=300,
        image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    primary_thumbs = [
        MediaThumbnail.create(
            media=primary_media,
            image=thumb_img,
            offset=off,
            image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        for off in (60, 240, 480, 720, 960, 1140)
    ]

    fc2_media = Media.create(
        movie=m_fc2, library=library, file_name="fc2.mp4", duration_seconds=900, valid=True
    )
    fc2_thumbs = [
        MediaThumbnail.create(
            media=fc2_media,
            image=thumb_img,
            offset=off,
            image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        )
        for off in (60, 240, 420, 600, 840)
    ]

    plot_store = _StubVectorStore({p1.id: _make_vec(1), p2.id: _make_vec(2)})
    thumb_vectors = {
        t.id: _make_vec(10 + idx)
        for idx, t in enumerate([*primary_thumbs, *fc2_thumbs])
    }
    thumb_store = _StubVectorStore(thumb_vectors)
    embedder = _StubEmbedder()

    first = sync_visual_appeal_scores(
        embedder=embedder,
        plot_store=plot_store,
        thumbnail_store=thumb_store,
    )
    assert first["status"] == "completed"
    assert first["cover_scored"] == 2
    assert first["media_scored"] == 2

    # 主媒体应剔除 60s 与 1140s，仅请求中间 4 帧（240/480/720/960）。
    expected_comm_kept = {primary_thumbs[1].id, primary_thumbs[2].id, primary_thumbs[3].id, primary_thumbs[4].id}
    assert expected_comm_kept <= set(thumb_store.requested_ids)
    assert primary_thumbs[0].id not in thumb_store.requested_ids
    assert primary_thumbs[-1].id not in thumb_store.requested_ids

    reloaded_comm = Movie.get_by_id(m_comm.id)
    reloaded_fc2 = Movie.get_by_id(m_fc2.id)
    assert reloaded_comm.cover_appeal_version == "commercial_cover_v1"
    assert reloaded_comm.media_appeal_version == "commercial_media_v1"
    assert reloaded_fc2.cover_appeal_version == "fc2_cover_v1"
    assert reloaded_fc2.media_appeal_version == "fc2_media_v1"
    assert 0.0 <= reloaded_comm.cover_appeal_score <= 100.0
    assert 0.0 <= reloaded_comm.media_appeal_score <= 100.0
    assert 0.0 <= reloaded_fc2.cover_appeal_score <= 100.0
    assert 0.0 <= reloaded_fc2.media_appeal_score <= 100.0

    # 二次增量运行版本已对齐，应 0 重复计算。
    second = sync_visual_appeal_scores(
        embedder=embedder,
        plot_store=plot_store,
        thumbnail_store=thumb_store,
    )
    assert second["cover_candidates"] == 0
    assert second["media_candidates"] == 0

    # force=True 应强制重算全部影片。
    forced = sync_visual_appeal_scores(
        force=True,
        embedder=embedder,
        plot_store=plot_store,
        thumbnail_store=thumb_store,
    )
    assert forced["cover_scored"] == 2
    assert forced["media_scored"] == 2
