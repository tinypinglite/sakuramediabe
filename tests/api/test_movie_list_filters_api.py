"""影片列表筛选组合回归：年份、热度、分辨率与媒体标签。"""

from datetime import datetime

import pytest

from src.model import (
    Media,
    MediaMediaTag,
    MediaTag,
    Movie,
    MovieTag,
    Tag,
)


def _numbers(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["movie_number"] for item in response.json()["items"]]


def test_movie_year_and_tag_movies_csv_filter(client, auth_headers):
    tag = Tag.create(name="year-filter")
    m2024a = Movie.create(movie_number="YEAR-2024A", title="2024A", release_date=datetime(2024, 12, 31))
    Movie.create(movie_number="YEAR-2024B", title="2024B", release_date=datetime(2024, 1, 1))
    m2023 = Movie.create(movie_number="YEAR-2023", title="2023", release_date=datetime(2023, 1, 1))
    Movie.create(movie_number="YEAR-2022", title="2022", release_date=datetime(2022, 6, 1))
    MovieTag.create(movie=m2024a, tag=tag)
    MovieTag.create(movie=m2023, tag=tag)

    assert set(_numbers(client.get("/movies", headers=auth_headers, params={"year": "2024"}))) == {
        "YEAR-2024A",
        "YEAR-2024B",
    }
    assert set(_numbers(client.get("/movies", headers=auth_headers, params={"year": "2023,2024"}))) == {
        "YEAR-2024A",
        "YEAR-2024B",
        "YEAR-2023",
    }
    assert client.get("/movies", headers=auth_headers).json()["total"] == 4

    tag_resp = client.get(f"/tags/{tag.id}/movies", headers=auth_headers, params={"year": "2023,2024"})
    assert set(_numbers(tag_resp)) == {"YEAR-2024A", "YEAR-2023"}


def test_movie_heat_filter_sort_tag_scope_and_options(client, auth_headers):
    tag = Tag.create(name="heat-filter")
    high = Movie.create(movie_number="INT-HIGH", title="high", heat=8000)
    Movie.create(movie_number="INT-MIDDLE", title="middle", heat=3000)
    low = Movie.create(movie_number="INT-LOW", title="low", heat=500)
    Movie.create(movie_number="INT-BL", title="bl", heat=99999, is_blacklisted=True)
    MovieTag.create(movie=high, tag=tag)
    MovieTag.create(movie=low, tag=tag)

    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"heat_min": 3000, "sort": "heat:desc"})
    ) == ["INT-HIGH", "INT-MIDDLE"]
    assert _numbers(
        client.get("/movies", headers=auth_headers, params={"heat_max": 500, "sort": "heat:asc"})
    ) == ["INT-LOW"]
    assert _numbers(
        client.get(
            f"/tags/{tag.id}/movies",
            headers=auth_headers,
            params={"heat_min": 1000, "sort": "heat:desc"},
        )
    ) == ["INT-HIGH"]

    options = client.get("/movies/interaction-filter-options", headers=auth_headers)
    assert options.status_code == 200
    body = options.json()
    assert body["movie_count"] == 3
    assert body["heat"]["p999"] == 8000 and body["heat"]["max"] == 8000

    Movie.create(movie_number="INT-TOP", title="top", heat=9000)
    refreshed = client.get("/movies/interaction-filter-options", headers=auth_headers).json()
    assert refreshed["movie_count"] == 4 and refreshed["heat"]["max"] == 9000


def test_movie_resolution_filter_uses_highest_media_resolution(
    client, auth_headers, make_library
):
    library = make_library("Resolution", provider_key="not-installed")
    movie = Movie.create(movie_number="RES-001", title="Resolution")
    Media.create(movie=movie, library=library, file_name="4k.mp4", resolution="3840x2160")
    Media.create(movie=movie, library=library, file_name="1080.mp4", resolution="1920x1080")

    for resolution, expected_total in (("4K", 1), ("1080P", 0), ("8K", 0)):
        response = client.get("/movies", headers=auth_headers, params={"resolution": resolution})
        assert response.status_code == 200
        assert response.json()["total"] == expected_total


def test_movie_media_tag_filter_or_and_and_combined_with_metadata_tags(
    client, auth_headers, make_library
):
    library = make_library("movie-tag-filter", provider_key="test")
    tag_a = MediaTag.create(name="A", include_terms=["a"], exclude_terms=[])
    tag_b = MediaTag.create(name="B", include_terms=["b"], exclude_terms=[])
    metadata_tag = Tag.create(name="metadata-filter")

    first = Movie.create(movie_number="MTAG-001", title="MTAG-001")
    second = Movie.create(movie_number="MTAG-002", title="MTAG-002")
    split = Movie.create(movie_number="MTAG-003", title="MTAG-003")
    invalid = Movie.create(movie_number="MTAG-004", title="MTAG-004")

    media_first = Media.create(
        movie=first,
        library=library,
        file_name="MTAG-001.mp4",
        release_title="MTAG-001 1080p",
        release_description="source description",
        source_indexer="indexer-a",
        info_hash="0123456789abcdef0123456789abcdef01234567",
        download_task_id=42,
    )
    media_second = Media.create(movie=second, library=library, file_name="MTAG-002.mp4")
    split_a = Media.create(movie=split, library=library, file_name="MTAG-003-a.mp4")
    split_b = Media.create(movie=split, library=library, file_name="MTAG-003-b.mp4")
    invalid_media = Media.create(movie=invalid, library=library, file_name="MTAG-004.mp4", valid=False)
    for media, tag in (
        (media_first, tag_a),
        (media_second, tag_a),
        (media_second, tag_b),
        (split_a, tag_a),
        (split_b, tag_b),
        (invalid_media, tag_a),
    ):
        MediaMediaTag.create(media=media, tag=tag)
    MovieTag.create(movie=first, tag=metadata_tag)

    or_resp = client.get(
        "/movies", headers=auth_headers, params={"media_tag_ids": f"{tag_a.id},{tag_b.id}"}
    )
    assert set(_numbers(or_resp)) == {"MTAG-001", "MTAG-002", "MTAG-003"}
    assert or_resp.json()["total"] == 3

    and_resp = client.get(
        "/movies",
        headers=auth_headers,
        params={"media_tag_ids": f"{tag_a.id},{tag_b.id}", "media_tag_match": "and"},
    )
    assert set(_numbers(and_resp)) == {"MTAG-002", "MTAG-003"}
    assert and_resp.json()["total"] == 2

    combined = client.get(
        "/movies",
        headers=auth_headers,
        params={"tag_ids": str(metadata_tag.id), "media_tag_ids": str(tag_a.id)},
    )
    assert _numbers(combined) == ["MTAG-001"]
    media_item = combined.json()["items"][0]["media_items"][0]
    assert media_item["tags"] == [{"id": tag_a.id, "name": "A"}]
    assert {
        "release_title",
        "release_description",
        "source_indexer",
        "info_hash",
        "download_task_id",
    }.isdisjoint(media_item)


@pytest.mark.parametrize(
    "params",
    [
        {"year": "2023,abc"},
        {"year": "0"},
        {"year": "2023,"},
        {"year": "9999"},
        {"heat_min": 10, "heat_max": 5},
        {"sort": "favorite_count:desc"},
        {"resolution": "invalid"},
        {"media_tag_ids": "1,invalid"},
    ],
)
def test_movie_list_rejects_invalid_filters(client, auth_headers, params):
    response = client.get("/movies", headers=auth_headers, params=params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_movie_filter"
