"""纯 NumPy 封面视觉吸引力打分引擎测试（真实加载内置 4 套 FP16 权重）。"""

from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pytest

from src.service.discovery.visual_appeal_scorer import (
    COMMERCIAL_COVER_ERAS,
    EXPECTED_EMBEDDING_SPACE_ID,
    VECTOR_DIM,
    VisualAppealModelError,
    load_model_bundle,
    movie_appeal_domain,
    resolve_commercial_cover_era,
    score_cover_appeal,
    score_cover_appeal_raw,
)


def _unit_vectors(rng: np.random.Generator, count: int) -> np.ndarray:
    arr = rng.normal(0.0, 1.0, size=(count, VECTOR_DIM)).astype(np.float32)
    arr /= np.linalg.norm(arr, axis=-1, keepdims=True) + 1e-8
    return arr


def test_all_bundled_models_load_with_expected_metadata():
    for era in COMMERCIAL_COVER_ERAS:
        bundle = load_model_bundle("commercial", era=era)
        assert bundle.embedding_space_id == EXPECTED_EMBEDDING_SPACE_ID
        assert bundle.calibration_knots.shape == (101,)
        assert np.all(np.diff(bundle.calibration_knots) >= -1e-6)
        assert bundle.model_version == "commercial_cover_v1"
        assert set(bundle.era_calibration_knots) == {
            "le2014",
            "2015_2017",
            "2018_2020",
            "ge2021",
        }
        for knots in bundle.era_calibration_knots.values():
            assert knots.shape == (101,)
            assert np.all(np.diff(knots) >= -1e-6)

    fc2_bundle = load_model_bundle("fc2")
    assert fc2_bundle.embedding_space_id == EXPECTED_EMBEDDING_SPACE_ID
    assert fc2_bundle.calibration_knots.shape == (101,)
    assert np.all(np.diff(fc2_bundle.calibration_knots) >= -1e-6)
    assert fc2_bundle.model_version == "fc2_cover_v1"


def test_commercial_cover_era_routing_boundaries():
    assert resolve_commercial_cover_era(None) == "ge2021"
    assert resolve_commercial_cover_era(2013) == "le2015"
    assert resolve_commercial_cover_era(date(2015, 12, 31)) == "le2015"
    assert resolve_commercial_cover_era(datetime(2016, 1, 1)) == "2016_2020"
    assert resolve_commercial_cover_era(2020) == "2016_2020"
    assert resolve_commercial_cover_era(date(2021, 1, 1)) == "ge2021"
    assert resolve_commercial_cover_era(2025) == "ge2021"


def test_commercial_cover_scoring_routes_different_era_heads_and_calibration():
    rng = np.random.default_rng(7)
    cover = _unit_vectors(rng, 1)[0]
    plots = _unit_vectors(rng, 8)

    raw_2013, b_2013 = score_cover_appeal_raw(
        "EBOD-318", cover_vector=cover, plot_vectors=plots, release_date=date(2013, 11, 13)
    )
    raw_2018, b_2018 = score_cover_appeal_raw(
        "IPX-177", cover_vector=cover, plot_vectors=plots, release_date=date(2018, 7, 13)
    )
    raw_2024, b_2024 = score_cover_appeal_raw(
        "SONE-100", cover_vector=cover, plot_vectors=plots, release_date=date(2024, 5, 1)
    )

    assert b_2013 is not b_2018
    assert b_2018 is not b_2024
    assert raw_2013 != raw_2018
    assert raw_2018 != raw_2024

    for rd in (date(2013, 11, 13), date(2018, 7, 13), date(2024, 5, 1), None):
        sc, ver = score_cover_appeal(
            "SSIS-001", cover_vector=cover, plot_vectors=plots, release_date=rd
        )
        assert 0.0 <= sc <= 100.0
        assert ver == "commercial_cover_v1"


def test_movie_appeal_domain_routes_fc2_case_insensitively():
    assert movie_appeal_domain("FC2-PPV-1234567") == "fc2"
    assert movie_appeal_domain("fc2-1234567") == "fc2"
    assert movie_appeal_domain("SSIS-001") == "commercial"
    assert movie_appeal_domain("072625_001") == "commercial"


@pytest.mark.parametrize("movie_number", ["SSIS-001", "FC2-PPV-3456789"])
def test_cover_scoring_returns_calibrated_scores_and_versions(movie_number):
    rng = np.random.default_rng(42)
    cover = _unit_vectors(rng, 1)[0]
    plots = _unit_vectors(rng, 12)

    cover_score, cover_version = score_cover_appeal(
        movie_number, cover_vector=cover, plot_vectors=plots
    )

    assert 0.0 <= cover_score <= 100.0
    expected_prefix = "fc2" if movie_number.startswith("FC2") else "commercial"
    assert cover_version == f"{expected_prefix}_cover_v1"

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
        score_cover_appeal("SSIS-001", cover_vector=[0.1, 0.2], plot_vectors=())
