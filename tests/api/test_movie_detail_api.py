from types import SimpleNamespace

import pytest

from src.model import (
    Image,
    Media,
    MediaMediaTag,
    MediaPoint,
    MediaTag,
    Movie,
    RankingItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.service.discovery import ranking_service
from src.service.discovery.ranking_service import (
    RankingBoardDefinition,
    RankingSourceDefinition,
)


@pytest.fixture()
def patch_provider(monkeypatch):
    def _patch(
        *,
        playback_deliveries=("proxy", "redirect"),
        merged_playback_format=None,
        storage=None,
    ):
        bundle = SimpleNamespace(
            playback_deliveries=playback_deliveries,
            merged_playback_format=merged_playback_format,
        )
        monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
        if storage is not None:
            monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: storage)

    return _patch


def test_movie_detail_exposes_media_metadata_deliveries_and_validity(
    client, auth_headers, make_library, patch_provider
):
    library = make_library("detail-library")
    movie = Movie.create(movie_number="DETAIL-001", title="detail")
    valid_media = Media.create(
        movie=movie,
        library=library,
        file_name="DETAIL-001.mp4",
        release_title="DETAIL-001 1080p",
        release_description="source description",
        source_indexer="indexer-a",
        info_hash="0123456789abcdef0123456789abcdef01234567",
        download_task_id=77,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_RETRY_WAIT,
    )
    invalid_media = Media.create(
        movie=movie,
        library=library,
        file_name="invalid.mp4",
        valid=False,
        thumbnail_generation_state=Media.THUMBNAIL_STATE_TERMINAL,
    )
    tag = MediaTag.create(name="detail-tag", include_terms=["detail"], exclude_terms=[])
    MediaMediaTag.create(media=valid_media, tag=tag)
    patch_provider(playback_deliveries=("proxy", "redirect"))

    response = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["media_count"] == 2 and body["can_play"] is True
    media_by_id = {item["media_id"]: item for item in body["media_items"]}

    valid_item = media_by_id[valid_media.id]
    assert valid_item["library_name"] == "detail-library"
    assert valid_item["playback_deliveries"] == ["proxy", "redirect"]
    assert valid_item["play_url"] != ""
    assert valid_item["thumbnail_generation_state"] == Media.THUMBNAIL_STATE_RETRY_WAIT
    assert valid_item["tags"] == [{"id": tag.id, "name": "detail-tag"}]
    assert valid_item["is_media_tags_manually_managed"] is False
    assert valid_item["release_title"] == "DETAIL-001 1080p"
    assert valid_item["release_description"] == "source description"
    assert valid_item["source_indexer"] == "indexer-a"
    assert valid_item["info_hash"] == "0123456789abcdef0123456789abcdef01234567"
    assert valid_item["download_task_id"] == 77
    assert media_by_id[invalid_media.id]["play_url"] == ""
    assert media_by_id[invalid_media.id]["thumbnail_generation_state"] == Media.THUMBNAIL_STATE_TERMINAL


def test_movie_detail_points_include_orphans_without_duplicate_offsets(
    client, auth_headers, make_library, patch_provider
):
    library = make_library("points-library")
    movie = Movie.create(movie_number="POINTS-001", title="points")
    media = Media.create(
        movie=movie, library=library, file_name="POINTS-001.mp4", duration_seconds=100
    )
    patch_provider()

    def create_point(offset, *, media_id, movie_number="POINTS-001"):
        return MediaPoint.create(
            media=media_id,
            image=Image.create(origin=f"points-{offset}-{media_id}.webp"),
            movie_number=movie_number,
            offset_seconds=offset,
        )

    kept = create_point(10, media_id=media.id)
    orphan = create_point(500, media_id=None)
    create_point(10, media_id=None)
    create_point(20, media_id=None, movie_number="OTHER-001")

    body = client.get(f"/movies/{movie.movie_number}", headers=auth_headers).json()

    assert [(item["point_id"], item["media_id"]) for item in body["points"]] == [
        (kept.id, media.id),
        (orphan.id, None),
    ]
    assert [item["point_id"] for item in body["media_items"][0]["points"]] == [kept.id]

    media.delete_instance()
    body = client.get(f"/movies/{movie.movie_number}", headers=auth_headers).json()
    assert body["media_items"] == []
    assert {item["offset_seconds"] for item in body["points"]} == {10, 500}


def test_movie_detail_exposes_ranking_placements(client, auth_headers, monkeypatch):
    movie = Movie.create(movie_number="RANK-001", title="rank")
    for period, rank in (("weekly", 12), ("daily", 3)):
        RankingItem.create(
            source_key="javdb",
            board_key="playback_all",
            period=period,
            rank=rank,
            movie=movie,
            movie_number=movie.movie_number,
        )
    RankingItem.create(
        source_key="retired",
        board_key="legacy",
        period="",
        rank=1,
        movie=movie,
        movie_number=movie.movie_number,
    )
    monkeypatch.setitem(
        ranking_service.RANKING_SOURCES,
        "javdb",
        RankingSourceDefinition(
            key="javdb",
            name="JavDB",
            boards=(RankingBoardDefinition(key="playback_all", name="热播"),),
        ),
    )

    response = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["rankings"] == [
        {
            "source_key": "javdb",
            "source_name": "JavDB",
            "board_key": "playback_all",
            "board_name": "热播",
            "period": "daily",
            "rank": 3,
        },
        {
            "source_key": "javdb",
            "source_name": "JavDB",
            "board_key": "playback_all",
            "board_name": "热播",
            "period": "weekly",
            "rank": 12,
        },
    ]


def test_movie_detail_handles_unavailable_provider_gracefully(
    client, auth_headers, make_library, monkeypatch
):
    library = make_library("missing-provider-library", provider_key="missing")
    movie = Movie.create(movie_number="DETAIL-MISSING-001", title="missing")
    media = Media.create(movie=movie, library=library, file_name="m1.mp4")
    Media.create(movie=movie, library=library, file_name="m2.mp4")

    def missing(_provider_key):
        raise ProviderUnavailableError("missing")

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", missing)

    response = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["merge_playback_candidates"] == []
    media_item = next(item for item in body["media_items"] if item["media_id"] == media.id)
    assert media_item["play_url"] == "" and media_item["playback_deliveries"] == []


def test_movie_detail_and_merged_playback_happy_paths(
    client, auth_headers, make_library, patch_provider
):
    library = make_library("merge-library")
    movie = Movie.create(movie_number="MERGE-001", title="merge")
    first = Media.create(movie=movie, library=library, file_name="merge-cd1.mp4")
    second = Media.create(movie=movie, library=library, file_name="merge-cd2.mp4")
    third = Media.create(movie=movie, library=library, file_name="merge-cd3.mp4")
    seen: list[list[int]] = []

    class Storage:
        @staticmethod
        def preflight_merged_playback(*, medias):
            seen.append([media.media_id for media in medias])

    patch_provider(
        playback_deliveries=("proxy",), merged_playback_format="mp4", storage=Storage()
    )

    detail = client.get(f"/movies/{movie.movie_number}", headers=auth_headers)
    assert detail.status_code == 200
    assert [item["media_id"] for item in detail.json()["media_items"]] == [
        first.id,
        second.id,
        third.id,
    ]
    assert detail.json()["merge_playback_candidates"] == [
        {
            "library_id": library.id,
            "library_name": "merge-library",
            "provider_key": "demo",
            "segment_count": 3,
        }
    ]

    default_merged = client.get(
        f"/movies/{movie.movie_number}/merged-playback?library_id={library.id}",
        headers=auth_headers,
    )
    assert default_merged.status_code == 200
    assert (
        f"/media/merged-play/stream.mp4?media_ids={first.id},{second.id},{third.id}"
        in default_merged.json()["play_url"]
    )

    selected = client.get(
        f"/movies/{movie.movie_number}/merged-playback?library_id={library.id}&media_ids={third.id},{first.id}",
        headers=auth_headers,
    )
    assert selected.status_code == 200
    assert seen[-1] == [third.id, first.id]
    assert f"/media/merged-play/stream.mp4?media_ids={third.id},{first.id}" in selected.json()["play_url"]


def test_merged_playback_validation_and_provider_errors(
    client, auth_headers, make_library, patch_provider
):
    first_lib = make_library("merge-lib-a")
    second_lib = make_library("merge-lib-b")
    movie = Movie.create(movie_number="MERGE-ERR-001", title="merge")
    valid = Media.create(movie=movie, library=first_lib, file_name="cd1.mp4")
    valid_two = Media.create(movie=movie, library=first_lib, file_name="cd2.mp4")
    invalid = Media.create(movie=movie, library=first_lib, file_name="bad.mp4", valid=False)
    other_lib_media = Media.create(movie=movie, library=second_lib, file_name="other-lib.mp4")
    foreign_movie = Movie.create(movie_number="MERGE-FOREIGN-001", title="other")
    foreign = Media.create(movie=foreign_movie, library=first_lib, file_name="foreign.mp4")

    patch_provider(playback_deliveries=("proxy",), merged_playback_format="mp4")
    base = f"/movies/{movie.movie_number}/merged-playback?library_id={first_lib.id}"
    for media_ids, expected_status, expected_code in (
        (f"{valid.id},{other_lib_media.id}", 422, "merged_playback_cross_library"),
        (f"{valid.id}", 422, "merged_playback_need_at_least_two"),
        (f"{valid.id},{valid.id}", 422, "invalid_merged_playback"),
        (f"{valid.id},{invalid.id}", 422, "merged_playback_unavailable"),
        (f"{valid.id},{foreign.id}", 404, "media_not_found"),
        (f"{valid.id},999999", 404, "media_not_found"),
    ):
        response = client.get(f"{base}&media_ids={media_ids}", headers=auth_headers)
        assert response.status_code == expected_status
        assert response.json()["error"]["code"] == expected_code

    # Provider 不支持合并播放。
    patch_provider(playback_deliveries=("proxy",), merged_playback_format=None)
    unsupported = client.get(f"{base}&media_ids={valid.id},{valid_two.id}", headers=auth_headers)
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "merged_playback_unavailable"

    # Provider 预检失败。
    class RejectStorage:
        @staticmethod
        def preflight_merged_playback(*, medias):
            raise ProviderOperationError(
                provider_key="demo",
                operation="merged_playback",
                code="unsupported",
                safe_message="分段视频规格不一致",
                retryable=False,
            )

    patch_provider(
        playback_deliveries=("proxy",), merged_playback_format="mp4", storage=RejectStorage()
    )
    preflight_failed = client.get(
        f"{base}&media_ids={valid.id},{valid_two.id}", headers=auth_headers
    )
    assert preflight_failed.status_code == 422
    assert preflight_failed.json()["error"]["code"] == "provider_unsupported"
