from types import SimpleNamespace

import pytest
from PIL import Image as PILImage

from src.config.config import settings
from src.model import Media, MediaLibrary, Movie
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
    ThumbnailArtifact,
    ThumbnailBackendUnavailable,
    ThumbnailGeneration,
)
from src.service.playback import media_thumbnail_service


def _write_webp(workspace, name: str = "0.webp") -> ThumbnailGeneration:
    PILImage.new("RGB", (4, 4), (10, 20, 30)).save(workspace / name, format="WEBP")
    return ThumbnailGeneration(1, (ThumbnailArtifact(0, name),))


def test_thumbnail_empty_task_finishes_explicitly(test_db):
    events = []
    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **payload: events.append(payload)),
    )

    assert result["pending_media"] == 0
    assert events and events[0]["current"] == events[0]["total"] == 0
    assert events[-1]["text"]


def test_thumbnail_backend_failure_pauses_only_its_library(
    test_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    cloud_lib = MediaLibrary.create(name="cloud", provider_key="cloud115", provider_config={})
    local_lib = MediaLibrary.create(name="local", provider_key="local", provider_config={})
    movie = Movie.create(movie_number="LANE-001", title="lane")
    m1 = Media.create(movie=movie, library=cloud_lib, file_name="1.mp4")
    Media.create(movie=movie, library=cloud_lib, file_name="2.mp4")
    m3 = Media.create(movie=movie, library=local_lib, file_name="3.mp4")
    called_media_ids: list[int] = []

    class _CloudStorage:
        def generate_thumbnails(self, *, media, workspace, progress_callback=None):
            called_media_ids.append(media.media_id)
            raise ThumbnailBackendUnavailable(
                "backend down", error_code="cloud115_thumbnail_unavailable"
            )

    class _LocalStorage:
        def generate_thumbnails(self, *, media, workspace, progress_callback=None):
            called_media_ids.append(media.media_id)
            return _write_webp(workspace)

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "storage_for",
        lambda handle: _CloudStorage() if handle.provider_key == "cloud115" else _LocalStorage(),
    )

    events = []
    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **kwargs: events.append(kwargs))
    )

    assert called_media_ids == [m1.id, m3.id]
    assert result["backend_failed_lanes"] == 1
    assert result["backend_deferred_media"] == 2
    assert result["successful_media"] == 1
    assert result["generated_thumbnails"] == 1
    assert events[0]["current"] == 0 and events[-1]["current"] == events[-1]["total"] == 3


@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailableError("missing"),
        ProviderOperationError(
            provider_key="demo",
            operation="generate_thumbnails",
            code="unavailable",
            safe_message="provider unavailable",
            retryable=True,
        ),
    ],
)
def test_provider_unavailable_defers_without_consuming_failure_attempt(
    test_db, monkeypatch, error
):
    library = MediaLibrary.create(name="unavail", provider_key="demo", provider_config={})
    movie = Movie.create(movie_number="THUMB-001", title="thumb")
    media = Media.create(
        movie=movie, library=library, file_name="thumb.mp4", thumbnail_attempt_count=1
    )

    def unavailable(_library):
        raise error

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", unavailable)

    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None)
    )
    stored = Media.get_by_id(media.id)
    assert result["deferred_media"] == 1
    assert stored.thumbnail_generation_state == Media.THUMBNAIL_STATE_RETRY_WAIT
    assert stored.thumbnail_attempt_count == 1
    assert stored.thumbnail_deferred_count == 1
    assert stored.thumbnail_terminal_at is None


@pytest.mark.parametrize("supports_progress", [False, True])
def test_thumbnail_provider_progress_callback_compatibility(
    test_db, monkeypatch, tmp_path, supports_progress
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    monkeypatch.setattr(media_thumbnail_service, "PROGRESS_THROTTLE_SECONDS", 0.0)
    library = MediaLibrary.create(name="prog", provider_key="local", provider_config={})
    movie = Movie.create(movie_number="PROG-001", title="prog")
    Media.create(movie=movie, library=library, file_name="prog.mp4")

    events: list[dict] = []

    def legacy(*, media, workspace):
        return _write_webp(workspace)

    def modern(*, media, workspace, progress_callback=None):
        progress_callback("STEP_SENTINEL 1/1")
        return _write_webp(workspace)

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "storage_for",
        lambda _handle: SimpleNamespace(
            generate_thumbnails=modern if supports_progress else legacy
        ),
    )

    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **payload: events.append(payload))
    )
    assert result["successful_media"] == result["generated_thumbnails"] == 1
    assert events[-1]["current"] == events[-1]["total"] == 1
    assert any("STEP_SENTINEL 1/1" in e["text"] for e in events) == supports_progress


def test_thumbnail_post_commit_cleanup_failure_still_marks_succeeded(
    test_db, monkeypatch, tmp_path
):
    from src.service.playback import media_thumbnail_storage

    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "img"))
    library = MediaLibrary.create(name="cleanup", provider_key="local", provider_config={})
    movie = Movie.create(movie_number="POST-001", title="post")
    media = Media.create(movie=movie, library=library, file_name="post.mp4")

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "storage_for",
        lambda _handle: SimpleNamespace(
            generate_thumbnails=lambda *, media, workspace, progress_callback=None: _write_webp(
                workspace
            )
        ),
    )

    real_persist = media_thumbnail_storage.persist_thumbnails

    def persist_then_cleanup_error(target_media, artifacts):
        real_persist(target_media, artifacts)
        raise OSError("cleanup temp dir failed")

    monkeypatch.setattr(
        media_thumbnail_storage, "persist_thumbnails", persist_then_cleanup_error
    )

    result = media_thumbnail_service.generate_pending_thumbnails(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None)
    )
    stored = Media.get_by_id(media.id)
    assert result["successful_media"] == 1
    assert result["generated_thumbnails"] == 1
    assert result["retryable_failed_media"] == 0
    assert result["terminal_failed_media"] == 0
    assert stored.thumbnail_generation_state == Media.THUMBNAIL_STATE_SUCCEEDED


def test_has_pending_thumbnails_respects_state_and_retry_window(test_db):
    from datetime import timedelta

    from src.common.runtime_time import utc_now_for_db

    assert media_thumbnail_service.has_pending_thumbnails() is False

    library = MediaLibrary.create(name="probe", provider_key="local", provider_config={})
    movie = Movie.create(movie_number="PROBE-001", title="probe")
    media = Media.create(
        movie=movie,
        library=library,
        file_name="probe.mp4",
        thumbnail_generation_state=Media.THUMBNAIL_STATE_RETRY_WAIT,
        thumbnail_next_retry_at=utc_now_for_db() + timedelta(minutes=30),
    )
    assert media_thumbnail_service.has_pending_thumbnails() is False

    Media.update(
        thumbnail_next_retry_at=utc_now_for_db() - timedelta(seconds=1)
    ).where(Media.id == media.id).execute()
    assert media_thumbnail_service.has_pending_thumbnails() is True
