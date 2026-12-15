import zipfile
from types import SimpleNamespace

from src.config.config import settings
from src.model import BackgroundTaskRun, Image, Media, MediaPoint, MediaThumbnail, Movie
from src.service.playback import media_thumbnail_service, media_thumbnail_storage


def _prepare_media_with_pack(
    make_library, monkeypatch, tmp_path, *, movie_number: str = "FORCE-001", offsets=(10, 20)
):
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr(
        media_thumbnail_service,
        "get_qdrant_thumbnail_store",
        lambda: SimpleNamespace(delete_by_media_id=lambda _media_id: None),
    )
    library = make_library("force-reset-library")
    movie = Movie.create(movie_number=movie_number, title="force")
    media = Media.create(
        movie=movie,
        library=library,
        file_name="force.mp4",
        thumbnail_generation_state=Media.THUMBNAIL_STATE_SUCCEEDED,
    )
    thumbnails_dir = media_thumbnail_storage.thumbnail_directory(media)
    thumbnails_dir.mkdir(parents=True)
    pack_path = media_thumbnail_storage.thumbnail_pack_file(media)
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        for offset in offsets:
            archive.writestr(f"{offset}.webp", f"thumb-{offset}".encode())
    thumbnails = []
    for offset in offsets:
        relative_path = (thumbnails_dir / f"{offset}.webp").relative_to(image_root).as_posix()
        image = Image.create(origin=relative_path)
        thumbnails.append(MediaThumbnail.create(media=media, image=image, offset=offset))
    return media, thumbnails, pack_path


def test_reset_media_thumbnail_terminal_state(client, auth_headers, make_library):
    library = make_library("thumbnail-reset-library", provider_key="test")
    movie = Movie.create(movie_number="THRESET-001", title="reset")
    media = Media.create(
        movie=movie,
        library=library,
        file_name="reset.mp4",
        thumbnail_generation_state=Media.THUMBNAIL_STATE_TERMINAL,
        thumbnail_attempt_count=2,
        thumbnail_deferred_count=3,
        thumbnail_next_retry_at="2026-03-12 10:00:00",
        thumbnail_last_error_code="thumbnail_generation_empty",
        thumbnail_last_error="no artifacts",
        thumbnail_terminal_at="2026-03-12 10:00:00",
    )

    response = client.post(
        "/media/thumbnails/reset", json={"media_ids": [media.id]}, headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == {"reset_count": 1}
    reset_media = Media.get_by_id(media.id)
    assert reset_media.thumbnail_generation_state == Media.THUMBNAIL_STATE_PENDING
    assert reset_media.thumbnail_attempt_count == 0
    assert reset_media.thumbnail_deferred_count == 0
    assert reset_media.thumbnail_next_retry_at is None
    assert reset_media.thumbnail_last_error_code is None
    assert reset_media.thumbnail_last_error is None
    assert reset_media.thumbnail_terminal_at is None
    queued = list(
        BackgroundTaskRun.select().where(
            BackgroundTaskRun.task_key == media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY
        )
    )
    assert len(queued) == 1
    assert queued[0].state == "pending"


def test_force_reset_deletes_existing_thumbnails(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    media, thumbnails, pack_path = _prepare_media_with_pack(make_library, monkeypatch, tmp_path)
    image_ids = [thumbnail.image_id for thumbnail in thumbnails]

    response = client.post(
        "/media/thumbnails/reset",
        json={"media_ids": [media.id], "force": True},
        headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"reset_count": 1}
    reset_media = Media.get_by_id(media.id)
    assert reset_media.thumbnail_generation_state == Media.THUMBNAIL_STATE_PENDING
    assert reset_media.thumbnail_attempt_count == 0
    assert not MediaThumbnail.select().where(MediaThumbnail.media == media).exists()
    assert not Image.select().where(Image.id.in_(image_ids)).exists()
    assert not pack_path.exists()
    assert media_thumbnail_service.count_media_states().pending_media == 1


def test_force_reset_keeps_moment_image(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    media, thumbnails, pack_path = _prepare_media_with_pack(make_library, monkeypatch, tmp_path)
    created = client.post(
        "/media-points",
        json={"media_id": media.id, "thumbnail_id": thumbnails[0].id},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    point_id = created.json()["point_id"]
    point_image = MediaPoint.get_by_id(point_id).image
    point_file = tmp_path / "assets" / point_image.origin
    assert point_image.origin.startswith("media_points/")
    assert point_file.read_bytes() == b"thumb-10"

    response = client.post(
        "/media/thumbnails/reset",
        json={"media_ids": [media.id], "force": True},
        headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"reset_count": 1}
    assert MediaPoint.get_or_none(MediaPoint.id == point_id) is not None
    assert Image.get_or_none(Image.id == point_image.id) is not None
    assert point_file.is_file()
    assert not MediaThumbnail.select().where(MediaThumbnail.media == media).exists()
    assert not pack_path.exists()


def test_force_reset_skips_invalid_and_missing_media(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    media, thumbnails, pack_path = _prepare_media_with_pack(make_library, monkeypatch, tmp_path)
    media.valid = False
    media.save()

    response = client.post(
        "/media/thumbnails/reset",
        json={"media_ids": [media.id, 999999], "force": True},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"reset_count": 0}
    assert MediaThumbnail.select().where(MediaThumbnail.media == media).count() == len(thumbnails)
    assert pack_path.exists()
    assert Media.get_by_id(media.id).thumbnail_generation_state == Media.THUMBNAIL_STATE_SUCCEEDED
    assert (
        BackgroundTaskRun.select()
        .where(
            BackgroundTaskRun.task_key == media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY
        )
        .count()
        == 0
    )
