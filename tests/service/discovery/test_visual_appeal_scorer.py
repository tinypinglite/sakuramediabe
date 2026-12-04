"""纯 NumPy 视觉吸引力打分引擎测试（真实加载内置 4 套 FP16 权重）。"""

from __future__ import annotations

import numpy as np
import pytest

from src.service.discovery.visual_appeal_scorer import (
    EXPECTED_EMBEDDING_SPACE_ID,
    VECTOR_DIM,
    VisualAppealModelError,
    load_model_bundle,
    movie_appeal_domain,
    score_cover_appeal,
    score_media_appeal,
)


def _unit_vectors(rng: np.random.Generator, count: int) -> np.ndarray:
    arr = rng.normal(0.0, 1.0, size=(count, VECTOR_DIM)).astype(np.float32)
    arr /= np.linalg.norm(arr, axis=-1, keepdims=True) + 1e-8
    return arr


def test_all_four_bundled_models_load_with_expected_metadata():
    for domain in ("commercial", "fc2"):
        for kind in ("cover", "media"):
            bundle = load_model_bundle(domain, kind)
            assert bundle.embedding_space_id == EXPECTED_EMBEDDING_SPACE_ID
            assert bundle.calibration_knots.shape == (101,)
            assert np.all(np.diff(bundle.calibration_knots) >= -1e-6)
            assert bundle.model_version == f"{domain}_{kind}_v1"


def test_movie_appeal_domain_routes_fc2_case_insensitively():
    assert movie_appeal_domain("FC2-PPV-1234567") == "fc2"
    assert movie_appeal_domain("fc2-1234567") == "fc2"
    assert movie_appeal_domain("SSIS-001") == "commercial"
    assert movie_appeal_domain("072625_001") == "commercial"


@pytest.mark.parametrize("movie_number", ["SSIS-001", "FC2-PPV-3456789"])
def test_cover_and_media_scoring_return_calibrated_scores_and_versions(movie_number):
    rng = np.random.default_rng(42)
    cover = _unit_vectors(rng, 1)[0]
    plots = _unit_vectors(rng, 12)
    thumbs = _unit_vectors(rng, 80)

    cover_score, cover_version = score_cover_appeal(
        movie_number, cover_vector=cover, plot_vectors=plots
    )
    media_score, media_version = score_media_appeal(
        movie_number, thumbnail_vectors=thumbs
    )

    assert 0.0 <= cover_score <= 100.0
    assert 0.0 <= media_score <= 100.0
    expected_prefix = "fc2" if movie_number.startswith("FC2") else "commercial"
    assert cover_version == f"{expected_prefix}_cover_v1"
    assert media_version == f"{expected_prefix}_media_v1"

    # 仅给封面（无剧照）与仅给剧照（无封面）均应稳定产出合法分数，且确定性可复现。
    cover_only_score, _ = score_cover_appeal(movie_number, cover_vector=cover, plot_vectors=())
    plot_only_score, _ = score_cover_appeal(movie_number, cover_vector=None, plot_vectors=plots)
    assert 0.0 <= cover_only_score <= 100.0
    assert 0.0 <= plot_only_score <= 100.0
    assert score_cover_appeal(movie_number, cover_vector=cover, plot_vectors=plots)[0] == cover_score


def test_scoring_rejects_empty_or_wrong_dimension_vectors():
    with pytest.raises(VisualAppealModelError):
        score_cover_appeal("SSIS-001", cover_vector=None, plot_vectors=())
    with pytest.raises(VisualAppealModelError):
        score_media_appeal("SSIS-001", thumbnail_vectors=())
    with pytest.raises(VisualAppealModelError):
        score_cover_appeal("SSIS-001", cover_vector=[0.1, 0.2], plot_vectors=())
