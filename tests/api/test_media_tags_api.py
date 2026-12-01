import pytest

from src.model import (
    Media,
    MediaMediaTag,
    MediaTag,
    Movie,
    VideoItem,
)


def test_media_tag_crud_conflict_and_preview(client, auth_headers, make_library):
    created = client.post(
        "/media-tags",
        headers=auth_headers,
        json={
            "name": "高画质",
            "include_terms": ["4K", " 4k ", "2160p"],
            "exclude_terms": ["sample"],
            "enabled": True,
        },
    )
    assert created.status_code == 201, created.text
    tag = created.json()
    assert tag["name"] == "高画质"
    assert tag["include_terms"] == ["4K", "2160p"]
    assert tag["media_count"] == 0

    conflict = client.post(
        "/media-tags",
        headers=auth_headers,
        json={"name": "高画质", "include_terms": ["keep"], "exclude_terms": [], "enabled": True},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "media_tag_name_conflict"

    preview = client.post(
        "/media-tags/preview",
        headers=auth_headers,
        json={"file_name": "MOVIE.4k.mkv", "release_title": "MOVIE 4K"},
    )
    assert preview.status_code == 200
    assert preview.json()["matches"] == [
        {"tag_id": tag["id"], "name": "高画质", "matched_term": "4K"}
    ]

    library = make_library("tag-api", provider_key="test")
    movie = Movie.create(movie_number="TAG-API-001", title="tag api")
    media = Media.create(movie=movie, library=library, file_name="TAG-API-001.4k.mp4")
    MediaMediaTag.create(media=media, tag=tag["id"])

    listed = client.get(
        "/media-tags",
        headers=auth_headers,
        params={"query": "画", "sort": "media_count:desc"},
    )
    assert listed.status_code == 200
    assert listed.json()[0]["media_count"] == 1

    updated = client.put(
        f"/media-tags/{tag['id']}",
        headers=auth_headers,
        json={"name": "高清", "include_terms": ["1080p"], "exclude_terms": [], "enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "高清" and updated.json()["media_count"] == 1

    missing = client.put(
        "/media-tags/999999",
        headers=auth_headers,
        json={"name": "x", "include_terms": ["x"], "exclude_terms": [], "enabled": True},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "media_tag_not_found"

    deleted = client.delete(f"/media-tags/{tag['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    assert MediaTag.get_or_none(MediaTag.id == tag["id"]) is None
    assert not MediaMediaTag.select().exists()


def test_media_tag_manual_assignment_takeover_reset_and_media_list(
    client, auth_headers, make_library
):
    library = make_library("tag-assignment-api", provider_key="test")
    movie = Movie.create(movie_number="TAG-ASSIGN-001", title="assignment")
    media = Media.create(movie=movie, library=library, file_name="TAG-ASSIGN-001.4k.mp4")
    first = MediaTag.create(name="first", include_terms=["first"], exclude_terms=[])
    second = MediaTag.create(name="second", include_terms=["TAG-ASSIGN-001"], exclude_terms=[])

    initial = client.get(f"/media/{media.id}/tags", headers=auth_headers)
    assert initial.status_code == 200
    assert initial.json() == {
        "media_id": media.id,
        "tags": [],
        "is_media_tags_manually_managed": False,
    }

    assigned = client.put(
        f"/media/{media.id}/tags",
        headers=auth_headers,
        json={"tag_ids": [first.id, second.id]},
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json() == {
        "media_id": media.id,
        "tags": [
            {"id": first.id, "name": "first"},
            {"id": second.id, "name": "second"},
        ],
        "is_media_tags_manually_managed": True,
    }

    listed = client.get("/media", headers=auth_headers, params={"kind": "jav"})
    assert listed.status_code == 200
    listed_item = next(item for item in listed.json()["items"] if item["id"] == media.id)
    assert listed_item["tags"] == assigned.json()["tags"]
    assert listed_item["is_media_tags_manually_managed"] is True

    reset = client.post(f"/media/{media.id}/tags/reset", headers=auth_headers)
    assert reset.status_code == 200, reset.text
    assert reset.json() == {
        "media_id": media.id,
        "tags": [{"id": second.id, "name": "second"}],
        "is_media_tags_manually_managed": False,
    }


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        ({"name": "bad", "include_terms": ["   "], "exclude_terms": [], "enabled": True}, 422),
        ({"name": "bad", "include_terms": [123], "exclude_terms": [], "enabled": True}, 422),
        ({"name": "bad", "include_terms": ["ok"], "exclude_terms": [None], "enabled": True}, 422),
    ],
)
def test_media_tag_create_rejects_invalid_payloads(client, auth_headers, payload, expected_status):
    assert client.post("/media-tags", headers=auth_headers, json=payload).status_code == expected_status


def test_media_tag_validation_auth_and_assignment_errors(client, auth_headers, make_library):
    assert client.get("/media-tags").status_code == 401
    invalid_sort = client.get("/media-tags", headers=auth_headers, params={"sort": "unknown:desc"})
    assert invalid_sort.status_code == 422
    assert invalid_sort.json()["error"]["code"] == "invalid_media_tag_filter"

    library = make_library("tag-assignment-invalid", provider_key="test")
    video_media = Media.create(
        video_item=VideoItem.create(title="video"), library=library, file_name="video.mp4"
    )
    movie = Movie.create(movie_number="TAG-ASSIGN-002", title="invalid")
    jav_media = Media.create(movie=movie, library=library, file_name="TAG-ASSIGN-002.mp4")
    invalid_media = Media.create(
        movie=movie, library=library, file_name="TAG-ASSIGN-002-bad.mp4", valid=False
    )
    tag = MediaTag.create(name="t", include_terms=["never"], exclude_terms=[])

    assert client.get(f"/media/{jav_media.id}/tags").status_code == 401
    assert client.get("/media/999999/tags", headers=auth_headers).status_code == 404

    unsupported = client.put(
        f"/media/{video_media.id}/tags", headers=auth_headers, json={"tag_ids": []}
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "media_tag_not_supported"

    missing_tag = client.put(
        f"/media/{jav_media.id}/tags", headers=auth_headers, json={"tag_ids": [999999]}
    )
    assert missing_tag.status_code == 404
    assert missing_tag.json()["error"]["code"] == "media_tag_not_found"

    for bad_ids in ([0], [True], [1, 1]):
        bad = client.put(
            f"/media/{jav_media.id}/tags", headers=auth_headers, json={"tag_ids": bad_ids}
        )
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "validation_error"

    for response in (
        client.put(f"/media/{invalid_media.id}/tags", headers=auth_headers, json={"tag_ids": [tag.id]}),
        client.get(f"/media/{invalid_media.id}/tags", headers=auth_headers),
    ):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "media_tag_assignment_invalid"
