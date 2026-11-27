from src.model import Image, Media, MediaLibrary, MediaThumbnail, Movie
from src.service.discovery.moment_recommendation_service import (
    MomentRecommendationService,
)


def test_generate_recommendations_emits_visible_progress(test_db):
    payloads: list[dict] = []

    stats = MomentRecommendationService().generate_recommendations(
        progress_callback=payloads.append
    )

    assert stats["stored_items"] == 0
    assert payloads
    assert all(payload.get("text") for payload in payloads)
    assert all("current" in payload and "total" in payload for payload in payloads)


def test_popular_candidates_batch_loads_thumbnails_without_n_plus_1(test_db, monkeypatch):
    library = MediaLibrary.create(name="moment-lib", provider_key="local", provider_config={})
    for idx in range(5):
        movie = Movie.create(
            movie_number=f"MOMENT-{idx:03d}",
            title=f"moment {idx}",
            heat=100 - idx,
        )
        media = Media.create(
            movie=movie,
            library=library,
            file_name=f"moment-{idx}.mp4",
            duration_seconds=1000,
            valid=True,
        )
        image = Image.create(origin=f"thumbs/moment-{idx}.jpg")
        MediaThumbnail.create(media=media, image=image, offset=350)

    batch_calls: list[list[int]] = []
    original_loader = MomentRecommendationService._load_thumbnails_by_movie_ids

    def _spy(cls, movie_ids):
        batch_calls.append(list(movie_ids))
        return original_loader(movie_ids)

    monkeypatch.setattr(
        MomentRecommendationService,
        "_load_thumbnails_by_movie_ids",
        classmethod(_spy),
    )

    stats = MomentRecommendationService().generate_recommendations(limit=5)

    assert stats["popular_candidates"] == 5
    assert stats["stored_items"] == 5
    # 5 部候选影片在一次批量查询内加载缩略图，不再逐部 N+1 查询。
    assert len(batch_calls) == 1
    assert len(batch_calls[0]) == 5
