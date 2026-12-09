from pathlib import Path
from types import SimpleNamespace

from src.config.config import settings
from src.model import Image, Media, MediaClip, MediaLibrary, MediaThumbnail, Movie
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY, ClipArtifact
from src.schema.playback.clips import MediaClipCreateRequest
from src.service.playback import media_clip_service


def test_invalid_clip_placeholder_is_removed_and_regenerated(
    test_db,
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(tmp_path))
    library = MediaLibrary.create(name="clip-library", provider_key="demo", provider_config={})
    movie = Movie.create(movie_number="CLIP-001", title="clip")
    media = Media.create(movie=movie, library=library, file_name="clip.mp4")
    first_image = Image.create(origin="clip-first.webp")
    second_image = Image.create(origin="clip-second.webp")
    start_thumbnail = MediaThumbnail.create(media=media, image=first_image, offset=0)
    end_thumbnail = MediaThumbnail.create(media=media, image=second_image, offset=10)
    stale = MediaClip.create(
        media=media,
        movie_number=movie.movie_number,
        start_offset_seconds=0,
        end_offset_seconds=10,
        file_path="",
        file_size_bytes=0,
        duration_seconds=0,
    )

    class Storage:
        def create_clip(self, *, workspace, **_kwargs):
            (workspace / "clip.mp4").write_bytes(b"valid clip")
            return ClipArtifact(relative_path="clip.mp4")

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: Storage())
    monkeypatch.setattr(
        media_clip_service.media_metadata_probe_service,
        "probe_file",
        lambda _path: SimpleNamespace(duration_seconds=10),
    )

    resource, created = media_clip_service.create_clip(
        media.id,
        MediaClipCreateRequest(
            start_thumbnail_id=start_thumbnail.id,
            end_thumbnail_id=end_thumbnail.id,
            title="clip",
        ),
    )

    assert created is True
    assert resource.clip_id != stale.id
    assert MediaClip.get_or_none(MediaClip.id == stale.id) is None
    assert media_clip_service.list_media_clips().total == 1


def test_clip_workspace_uses_clip_root_tmp_and_startup_cleans_stale_dirs(
    test_db,
    monkeypatch,
    tmp_path: Path,
):
    from src.common.media_paths import cleanup_stale_temp_workspaces

    clip_root = tmp_path / "clips"
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(clip_root))
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr(settings.media, "temp_dir", None)

    library = MediaLibrary.create(name="clip-lib-2", provider_key="demo", provider_config={})
    movie = Movie.create(movie_number="CLIP-002", title="clip2")
    media = Media.create(movie=movie, library=library, file_name="clip2.mp4")
    start_thumb = MediaThumbnail.create(
        media=media, image=Image.create(origin="clip2-a.webp"), offset=0
    )
    end_thumb = MediaThumbnail.create(
        media=media, image=Image.create(origin="clip2-b.webp"), offset=10
    )
    seen_workspaces: list[Path] = []

    class Storage:
        def create_clip(self, *, workspace: Path, **_kwargs):
            seen_workspaces.append(workspace)
            (workspace / "clip.mp4").write_bytes(b"valid clip")
            return ClipArtifact(relative_path="clip.mp4")

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: Storage())
    monkeypatch.setattr(
        media_clip_service.media_metadata_probe_service,
        "probe_file",
        lambda _path: SimpleNamespace(duration_seconds=10),
    )

    media_clip_service.create_clip(
        media.id,
        MediaClipCreateRequest(
            start_thumbnail_id=start_thumb.id,
            end_thumbnail_id=end_thumb.id,
            title="clip2",
        ),
    )
    assert len(seen_workspaces) == 1
    assert seen_workspaces[0].parent == (clip_root / ".tmp").resolve()

    stale_clip = clip_root / ".tmp" / "media-clip-999-stale"
    stale_thumb = image_root / ".tmp" / "media-thumbnails-888-stale"
    keep_other = image_root / ".tmp" / "keep-me"
    stale_clip.mkdir(parents=True)
    stale_thumb.mkdir(parents=True)
    keep_other.mkdir(parents=True)

    assert cleanup_stale_temp_workspaces() == 2
    assert not stale_clip.exists()
    assert not stale_thumb.exists()
    assert keep_other.exists()
