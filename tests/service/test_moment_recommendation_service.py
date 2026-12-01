from playhouse.test_utils import count_queries

from src.model import Image, Media, MediaLibrary, MediaThumbnail, Movie
from src.service.discovery import moment_recommendation_service


def test_generate_recommendations_empty_and_batched_popular_candidates(test_db):
    payloads: list[dict] = []
    empty_stats = moment_recommendation_service.generate_recommendations(
        progress_callback=payloads.append
    )
    assert empty_stats["stored_items"] == 0
    assert payloads and all(p.get("text") and "current" in p and "total" in p for p in payloads)

    library = MediaLibrary.create(
        name="moment-lib", provider_key="local", provider_config={}
    )
    for idx in range(5):
        movie = Movie.create(
            movie_number=f"MOMENT-{idx:03d}", title=f"moment {idx}", heat=100 - idx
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

    with count_queries(only_select=True) as one_item:
        moment_recommendation_service.generate_recommendations(limit=1)
    with count_queries(only_select=True) as five_items:
        stats = moment_recommendation_service.generate_recommendations(limit=5)

    assert stats["popular_candidates"] == 5
    assert stats["stored_items"] == 5
    # 批量加载缩略图，候选数从 1 增到 5 不增加查询次数。
    assert one_item.count == five_items.count
