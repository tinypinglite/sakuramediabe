"""影片批量订阅 / 取消订阅端点的部分成功语义回归测试。"""

from src.model import Media, Movie

SUBSCRIPTIONS_PATH = "/movies/subscriptions"
UNSUBSCRIPTIONS_PATH = "/movies/unsubscriptions"


def test_batch_unsubscribe_handles_clean_has_media_and_missing(
    client, auth_headers, make_library
):
    """存在 media 的影片必须进 skipped[has_media]，且顺序先 movie_not_found 再 has_media。"""
    library = make_library("test-library", provider_key="test")
    with_media = Movie.create(movie_number="ABC-001", title="with-media", is_subscribed=True)
    Media.create(movie=with_media, library=library, file_name="ABC-001.mp4", valid=True)
    clean_a = Movie.create(movie_number="ABC-002", title="clean-a", is_subscribed=True)
    clean_b = Movie.create(movie_number="ABC-003", title="clean-b", is_subscribed=True)

    response = client.post(
        UNSUBSCRIPTIONS_PATH,
        headers=auth_headers,
        json={"movie_numbers": ["ABC-001", "NOT-EXIST-999", "ABC-002", "ABC-003"]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "requested_count": 4,
        "updated_count": 2,
        "skipped_count": 2,
        "skipped": [
            {"movie_number": "NOT-EXIST-999", "reason": "movie_not_found"},
            {"movie_number": "ABC-001", "reason": "has_media"},
        ],
    }
    assert Movie.get_by_id(with_media.id).is_subscribed is True
    for movie in (clean_a, clean_b):
        fresh = Movie.get_by_id(movie.id)
        assert fresh.is_subscribed is False and fresh.subscribed_at is None


def test_batch_subscribe_updates_normal_unblacklists_and_skips_missing(
    client, auth_headers
):
    normal = Movie.create(movie_number="ABC-020", title="normal", is_subscribed=False)
    blacklisted = Movie.create(
        movie_number="ABC-021",
        title="blacklisted",
        is_subscribed=False,
        is_blacklisted=True,
    )

    response = client.post(
        SUBSCRIPTIONS_PATH,
        headers=auth_headers,
        json={"movie_numbers": ["ABC-020", "ABC-021", "NOT-EXIST-999"]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "requested_count": 3,
        "updated_count": 2,
        "skipped_count": 1,
        "skipped": [{"movie_number": "NOT-EXIST-999", "reason": "movie_not_found"}],
    }
    fresh_normal = Movie.get_by_id(normal.id)
    assert fresh_normal.is_subscribed is True and fresh_normal.subscribed_at is not None
    fresh_blacklisted = Movie.get_by_id(blacklisted.id)
    assert fresh_blacklisted.is_subscribed is True
    assert fresh_blacklisted.is_blacklisted is False
    assert fresh_blacklisted.field_owners == {"is_blacklisted": "host:manual"}
