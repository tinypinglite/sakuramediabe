"""基于纯 NumPy 的影片视觉吸引力打分引擎（零 PyTorch/ONNX 依赖）。

负责加载内置 FP16 `.npz` 打分头权重，对 SigLIP2（`siglip2-base-patch16-224-v3`）向量
执行与训练期严格一致的 Gated Attention MIL 前向推理，并通过全局分位表校准为 0.0~100.0 分。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import numpy as np

AppealDomain = Literal["commercial", "fc2"]
AppealKind = Literal["cover", "media"]

EXPECTED_EMBEDDING_SPACE_ID = "siglip2-base-patch16-224-v3"
VECTOR_DIM = 768
MAX_PLOT_FRAMES = 32

_DATA_DIR = Path(__file__).with_name("data")
_CALIBRATION_GRID = np.linspace(0.0, 100.0, 101, dtype=np.float32)
_BUNDLE_FILENAMES: dict[tuple[AppealDomain, AppealKind], str] = {
    ("commercial", "cover"): "commercial_cover_appeal_v1.npz",
    ("commercial", "media"): "commercial_media_appeal_v1.npz",
    ("fc2", "cover"): "fc2_cover_appeal_v1.npz",
    ("fc2", "media"): "fc2_media_appeal_v1.npz",
}


class VisualAppealModelError(RuntimeError):
    """视觉打分模型加载或输入契约错误。"""


@dataclass(frozen=True, slots=True)
class VisualAppealModelBundle:
    domain: AppealDomain
    kind: AppealKind
    arch: str
    pool_mode: str
    topk_ratio: float
    topk_min_k: int
    num_heads: int
    embedding_space_id: str
    model_version: str
    calibration_knots: np.ndarray
    weights: dict[str, np.ndarray]


def is_fc2_movie_number(movie_number: str) -> bool:
    return (movie_number or "").strip().upper().startswith("FC2")


def movie_appeal_domain(movie_number: str) -> AppealDomain:
    return "fc2" if is_fc2_movie_number(movie_number) else "commercial"


def _layer_norm(x: np.ndarray, weight: np.ndarray, bias: np.ndarray, eps: float = 1e-5) -> np.ndarray:
    mean = x.mean(axis=-1, keepdims=True)
    var = ((x - mean) ** 2).mean(axis=-1, keepdims=True)
    return (x - mean) / np.sqrt(var + eps) * weight + bias


def _gelu(x: np.ndarray) -> np.ndarray:
    # Abramowitz & Stegun 7.1.26 erf 近似（最大误差 < 1.5e-7），避免引入 scipy 依赖。
    ax = np.abs(x * np.float32(0.7071067811865475))
    t = 1.0 / (1.0 + 0.3275911 * ax)
    poly = (
        ((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t
        + 0.254829592
    ) * t
    erf_val = np.copysign(1.0 - poly * np.exp(-ax * ax), x)
    return 0.5 * x * (1.0 + erf_val)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40.0, 40.0)))


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    shifted = x - np.max(x, axis=axis, keepdims=True)
    ex = np.exp(shifted)
    return ex / np.sum(ex, axis=axis, keepdims=True)


def _calibrate_to_100(raw_score: float, knots: np.ndarray) -> float:
    calibrated = float(np.interp(raw_score, knots, _CALIBRATION_GRID))
    return round(min(100.0, max(0.0, calibrated)), 1)


def _as_vector_matrix(vectors: Sequence[Sequence[float]] | np.ndarray) -> np.ndarray:
    if isinstance(vectors, np.ndarray):
        arr = vectors.astype(np.float32, copy=False)
    else:
        if not vectors:
            return np.zeros((0, VECTOR_DIM), dtype=np.float32)
        arr = np.asarray(vectors, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[1] != VECTOR_DIM:
        raise VisualAppealModelError(f"向量矩阵形状非法: expected=(N, {VECTOR_DIM}), got={arr.shape}")
    return arr


def _as_single_vector(vector: Sequence[float] | np.ndarray) -> np.ndarray:
    arr = np.asarray(vector, dtype=np.float32)
    if arr.shape != (VECTOR_DIM,):
        raise VisualAppealModelError(f"单向量维度非法: expected=({VECTOR_DIM},), got={arr.shape}")
    return arr


@lru_cache(maxsize=4)
def load_model_bundle(domain: AppealDomain, kind: AppealKind) -> VisualAppealModelBundle:
    """加载并缓存单套视觉吸引力打分权重；矩阵加载期即转为 float32 避免每次推理重复转换。"""
    path = _DATA_DIR / _BUNDLE_FILENAMES[(domain, kind)]
    if not path.is_file():
        raise VisualAppealModelError(f"视觉打分模型文件缺失: {path}")

    with np.load(path, allow_pickle=False) as archive:
        weights: dict[str, np.ndarray] = {}
        for key in archive.files:
            if key.startswith("meta_") or key == "calibration_knots":
                continue
            weights[key] = archive[key].astype(np.float32)
        embedding_space_id = str(archive["meta_embedding_space_id"].item())
        model_version = str(archive["meta_model_version"].item())
        arch = str(archive["meta_arch"].item())
        pool_mode = str(archive["meta_pool_mode"].item())
        topk_ratio = float(archive["meta_topk_ratio"].item())
        topk_min_k = int(archive["meta_topk_min_k"].item()) if "meta_topk_min_k" in archive.files else 4
        num_heads = int(archive["meta_num_heads"].item())
        calibration_knots = archive["calibration_knots"].astype(np.float32)

    if calibration_knots.shape != (101,):
        raise VisualAppealModelError(
            f"校准分位表长度非法 path={path} shape={calibration_knots.shape}"
        )
    return VisualAppealModelBundle(
        domain=domain,
        kind=kind,
        arch=arch,
        pool_mode=pool_mode,
        topk_ratio=topk_ratio,
        topk_min_k=topk_min_k,
        num_heads=num_heads,
        embedding_space_id=embedding_space_id,
        model_version=model_version,
        calibration_knots=calibration_knots,
        weights=weights,
    )


def target_model_version(domain: AppealDomain, kind: AppealKind) -> str:
    return load_model_bundle(domain, kind).model_version


def expected_embedding_space_id() -> str:
    return load_model_bundle("commercial", "cover").embedding_space_id


def _encode_frames(x: np.ndarray, w: dict[str, np.ndarray]) -> np.ndarray:
    h = x @ w["encoder.0.weight"].T + w["encoder.0.bias"]
    h = _gelu(_layer_norm(h, w["encoder.1.weight"], w["encoder.1.bias"]))
    h = h @ w["encoder.4.weight"].T + w["encoder.4.bias"]
    return _gelu(_layer_norm(h, w["encoder.5.weight"], w["encoder.5.bias"]))


def _gated_attention_pool(h: np.ndarray, w: dict[str, np.ndarray]) -> np.ndarray:
    v = np.tanh(h @ w["attn_v.weight"].T + w["attn_v.bias"])
    u = _sigmoid(h @ w["attn_u.weight"].T + w["attn_u.bias"])
    logits = (v * u) @ w["attn_w.weight"].T + w["attn_w.bias"]  # (L, H)
    attn = _softmax(logits.T, axis=-1)  # (H, L)
    return (attn @ h).reshape(-1)


def _predict_head(feat: np.ndarray, w: dict[str, np.ndarray]) -> float:
    z = _layer_norm(feat, w["head.0.weight"], w["head.0.bias"])
    z = _gelu(z @ w["head.2.weight"].T + w["head.2.bias"])
    out = z @ w["head.5.weight"].T + w["head.5.bias"]
    return float(out[0])


def score_cover_appeal_raw(
    movie_number: str,
    *,
    cover_vector: Sequence[float] | np.ndarray | None,
    plot_vectors: Sequence[Sequence[float]] | np.ndarray = (),
) -> tuple[float, VisualAppealModelBundle]:
    """返回封面+剧照模型的未校准原始分及所用模型包。"""
    bundle = load_model_bundle(movie_appeal_domain(movie_number), "cover")
    w = bundle.weights
    plots = _as_vector_matrix(plot_vectors)
    if len(plots) > MAX_PLOT_FRAMES:
        pick = np.linspace(0, len(plots) - 1, num=MAX_PLOT_FRAMES, dtype=np.int64)
        plots = plots[pick]

    has_cover = cover_vector is not None
    if not has_cover and len(plots) == 0:
        raise VisualAppealModelError("封面向量与剧照向量不能同时为空")

    type_emb = w["type_emb.weight"]  # (2, 768): 0=plot, 1=cover
    if has_cover:
        cov = _as_single_vector(cover_vector)
        cov_token = (cov + type_emb[1])[None, :]
        tokens = np.concatenate([cov_token, plots + type_emb[0]], axis=0) if len(plots) > 0 else cov_token
    else:
        cov = np.zeros((VECTOR_DIM,), dtype=np.float32)
        tokens = plots + type_emb[0]

    h = _encode_frames(tokens, w)
    attn_pool = _gated_attention_pool(h, w)
    max_pool = h.max(axis=0)

    if has_cover:
        cov_h = cov @ w["cover_branch.0.weight"].T + w["cover_branch.0.bias"]
        cov_h = _gelu(_layer_norm(cov_h, w["cover_branch.1.weight"], w["cover_branch.1.bias"]))
    else:
        cov_h = np.zeros((h.shape[1],), dtype=np.float32)

    feat = np.concatenate(
        [attn_pool, max_pool, cov_h, np.array([1.0 if has_cover else 0.0], dtype=np.float32)],
        axis=0,
    )
    return _predict_head(feat, w), bundle


def score_cover_appeal(
    movie_number: str,
    *,
    cover_vector: Sequence[float] | np.ndarray | None,
    plot_vectors: Sequence[Sequence[float]] | np.ndarray = (),
) -> tuple[float, str]:
    """计算封面剧照分（0.0~100.0，1 位小数）并返回对应模型版本号。"""
    raw, bundle = score_cover_appeal_raw(
        movie_number,
        cover_vector=cover_vector,
        plot_vectors=plot_vectors,
    )
    return _calibrate_to_100(raw, bundle.calibration_knots), bundle.model_version


def score_media_appeal_raw(
    movie_number: str,
    *,
    thumbnail_vectors: Sequence[Sequence[float]] | np.ndarray,
) -> tuple[float, VisualAppealModelBundle]:
    """返回正片缩略图模型的未校准原始分及所用模型包。"""
    bundle = load_model_bundle(movie_appeal_domain(movie_number), "media")
    w = bundle.weights
    thumbs = _as_vector_matrix(thumbnail_vectors)
    if len(thumbs) == 0:
        raise VisualAppealModelError("正片缩略图向量不能为空")

    h = _encode_frames(thumbs, w)
    attn_pool = _gated_attention_pool(h, w)

    n_frames = h.shape[0]
    k = min(n_frames, max(bundle.topk_min_k, math.ceil(n_frames * bundle.topk_ratio)))
    if k >= n_frames:
        topk_pool = h.mean(axis=0)
    else:
        topk_pool = np.partition(h, n_frames - k, axis=0)[n_frames - k :].mean(axis=0)

    feat = np.concatenate([attn_pool, topk_pool], axis=0)
    return _predict_head(feat, w), bundle


def score_media_appeal(
    movie_number: str,
    *,
    thumbnail_vectors: Sequence[Sequence[float]] | np.ndarray,
) -> tuple[float, str]:
    """计算正片画面分（0.0~100.0，1 位小数）并返回对应模型版本号。"""
    raw, bundle = score_media_appeal_raw(movie_number, thumbnail_vectors=thumbnail_vectors)
    return _calibrate_to_100(raw, bundle.calibration_knots), bundle.model_version
