"""封面图以图搜图与以文搜图 API 路由回归测试。"""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace

from PIL import Image as PillowImage

from src.model import Image, ImageSearchIndexState, Movie
from src.service.discovery.image_search_service import (
    get_movie_cover_image_search_service,
)
from src.service.discovery.qdrant_cover_image_store import CoverImageVectorSearchHit


class _CoverStoreStub:
    def __init__(self, hits: list[CoverImageVectorSearchHit]) -> None:
        self._hits = hits

    def search(self, _vector, limit, offset, _movie_ids, _exclude_movie_ids):
        return self._hits[offset : offset + limit]


class _EmbedderStub:
    @staticmethod
    def describe():
        return SimpleNamespace(space_id="siglip2-current", dimension=2)

    def embed_images(self, payloads):
        return [[0.2, 0.3] for _ in payloads]

    def embed_texts(self, texts):
        return [[0.2, 0.3] for _ in texts]


def test_cover_image_search_routes_return_results_and_paginate(
    client, auth_headers, monkeypatch
):
    first_movie = Movie.create(
        movie_number="COV-001",
        title="first",
        cover_image=Image.create(origin="movies/cov-1.jpg"),
    )
    blocked_movie = Movie.create(
        movie_number="COV-BLOCKED",
        title="blocked",
        cover_image=Image.create(origin="movies/cov-blocked.jpg"),
        is_blacklisted=True,
    )
    second_movie = Movie.create(
        movie_number="COV-002",
        title="second",
        cover_image=Image.create(origin="movies/cov-2.jpg"),
    )
    ImageSearchIndexState.create(id=1, indexed_space_id="siglip2-current")
    service = get_movie_cover_image_search_service(
        store=_CoverStoreStub(
            hits=[
                CoverImageVectorSearchHit(movie_id=first_movie.id, score=0.95),
                CoverImageVectorSearchHit(movie_id=blocked_movie.id, score=0.90),
                CoverImageVectorSearchHit(movie_id=second_movie.id, score=0.85),
            ]
        ),
        embedder=_EmbedderStub(),
    )
    monkeypatch.setattr(
        "src.api.routers.discovery.image_search.get_movie_cover_image_search_service",
        lambda: service,
    )
    monkeypatch.setattr("src.config.config.settings.image_search.enabled", True)

    img_buf = BytesIO()
    PillowImage.new("RGB", (8, 8), (10, 20, 30)).save(img_buf, format="JPEG")

    first_resp = client.post(
        "/image-search/cover-sessions",
        headers=auth_headers,
        files={"file": ("query.jpg", img_buf.getvalue(), "image/jpeg")},
        data={"page_size": "1"},
    )
    assert first_resp.status_code == 200, first_resp.text
    first_payload = first_resp.json()
    assert [item["movie_number"] for item in first_payload["items"]] == ["COV-001"]
    assert first_payload["items"][0]["movie_id"] == first_movie.id
    assert first_payload["next_cursor"]

    next_resp = client.get(
        f"/image-search/cover-sessions/{first_payload['session_id']}/results",
        headers=auth_headers,
        params={"cursor": first_payload["next_cursor"]},
    )
    assert next_resp.status_code == 200, next_resp.text
    next_payload = next_resp.json()
    assert [item["movie_number"] for item in next_payload["items"]] == ["COV-002"]
    assert next_payload["next_cursor"] is None

    text_resp = client.post(
        "/image-search/cover-text-sessions",
        headers=auth_headers,
        data={"text": "outdoor beach", "page_size": "2"},
    )
    assert text_resp.status_code == 200, text_resp.text
    assert [item["movie_number"] for item in text_resp.json()["items"]] == [
        "COV-001",
        "COV-002",
    ]
