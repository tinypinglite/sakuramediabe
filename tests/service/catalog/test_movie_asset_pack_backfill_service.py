import zipfile
from types import SimpleNamespace

from src.common.image_store import read_image_bytes
from src.common.media_paths import (
    MOVIE_ASSETS_PACK_NAME,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.config.config import settings
from src.model import Image, Media, MediaLibrary, MediaThumbnail, Movie, MoviePlotImage
from src.service.catalog import image_pack_service
from src.service.playback import media_thumbnail_storage


def _reporter():
    events: list[dict] = []
    return SimpleNamespace(emit=lambda **payload: events.append(payload)), events


def _prepare_movie(
    tmp_path,
    monkeypatch,
    *,
    with_files: set[str] | None = None,
):
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    movie = Movie.create(movie_number="PACK-001", title="pack")
    movie_dir = image_root / movie_asset_relative_dir(
        normalize_asset_dir_name(movie.movie_number)
    )
    movie_dir.mkdir(parents=True)
    origins: list[str] = []

    def _add(name: str, data: bytes) -> Image:
        origin = (movie_dir / name).relative_to(image_root).as_posix()
        origins.append(origin)
        if with_files is None or name in with_files:
            (movie_dir / name).write_bytes(data)
        return Image.create(origin=origin)

    cover = _add("cover.png", b"cover-bytes")
    movie.cover_image = cover
    movie.save(only=[Movie.cover_image])
    for index in range(2):
        image = _add(f"plot-{index}.png", f"plot-{index}".encode())
        MoviePlotImage.create(movie=movie, image=image)
    return movie, movie_dir, origins


def test_backfill_packs_movie_assets_and_is_idempotent(test_db, monkeypatch, tmp_path):
    _, movie_dir, origins = _prepare_movie(tmp_path, monkeypatch)
    reporter, events = _reporter()

    stats = image_pack_service.backfill(reporter=reporter)

    assert stats["candidate_movies"] == 1
    assert stats["packed_movies"] == 1
    assert stats["failed_movies"] == 0
    pack_path = movie_dir / MOVIE_ASSETS_PACK_NAME
    with zipfile.ZipFile(pack_path) as archive:
        assert sorted(archive.namelist()) == [
            "cover.png",
            "plot-0.png",
            "plot-1.png",
        ]
        assert archive.read("cover.png") == b"cover-bytes"
    assert [p.name for p in movie_dir.iterdir()] == [MOVIE_ASSETS_PACK_NAME]
    assert read_image_bytes(origins[0]) == b"cover-bytes"
    assert events[-1]["summary_patch"] == stats

    second = image_pack_service.backfill(reporter=reporter)
    assert second["packed_movies"] == 0
    assert second["already_packed_movies"] == 1


def test_backfill_skips_movie_with_missing_legacy_file(test_db, monkeypatch, tmp_path):
    _, movie_dir, _ = _prepare_movie(tmp_path, monkeypatch, with_files={"cover.png"})
    reporter, _ = _reporter()

    stats = image_pack_service.backfill(reporter=reporter)

    assert stats["skipped_missing_files"] == 1
    assert stats["packed_movies"] == 0
    assert not (movie_dir / MOVIE_ASSETS_PACK_NAME).exists()
    assert (movie_dir / "cover.png").is_file()


def test_backfill_cleans_residue_when_pack_exists(test_db, monkeypatch, tmp_path):
    _, movie_dir, _ = _prepare_movie(tmp_path, monkeypatch)
    with zipfile.ZipFile(
        movie_dir / MOVIE_ASSETS_PACK_NAME, "w", zipfile.ZIP_STORED
    ) as archive:
        archive.writestr("cover.png", b"cover-bytes")
        archive.writestr("plot-0.png", b"plot-0")
        archive.writestr("plot-1.png", b"plot-1")
    reporter, _ = _reporter()

    stats = image_pack_service.backfill(reporter=reporter)

    assert stats["cleaned_movies"] == 1
    assert stats["packed_movies"] == 0
    assert [p.name for p in movie_dir.iterdir()] == [MOVIE_ASSETS_PACK_NAME]


def test_backfill_packs_movie_with_packed_timeline_thumbnails(
    test_db, monkeypatch, tmp_path
):
    movie, movie_dir, _ = _prepare_movie(tmp_path, monkeypatch)
    library = MediaLibrary.create(
        name="pack-media", provider_key="demo", provider_config={}
    )
    media = Media.create(movie=movie, library=library, file_name="pack.mp4")
    thumbnails_dir = media_thumbnail_storage.thumbnail_directory(media)
    thumbnails_dir.mkdir(parents=True)
    thumbnail_origin = (
        (thumbnails_dir / "10.webp").relative_to(tmp_path / "assets").as_posix()
    )
    thumbnail_image = Image.create(origin=thumbnail_origin)
    MediaThumbnail.create(media=media, image=thumbnail_image, offset=10)
    with zipfile.ZipFile(
        thumbnails_dir.with_name("thumbnails.zip"), "w", zipfile.ZIP_STORED
    ) as archive:
        archive.writestr("10.webp", b"thumb-10")
    thumbnails_dir.rmdir()

    reporter, _ = _reporter()
    stats = image_pack_service.backfill(reporter=reporter)

    assert stats["packed_movies"] == 1
    assert stats["skipped_missing_files"] == 0
    with zipfile.ZipFile(movie_dir / MOVIE_ASSETS_PACK_NAME) as archive:
        assert sorted(archive.namelist()) == ["cover.png", "plot-0.png", "plot-1.png"]
    assert read_image_bytes(thumbnail_origin) == b"thumb-10"


def test_live_origins_returns_direct_children_for_underscore_number(
    test_db, monkeypatch, tmp_path
):
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    movie_dir = movie_asset_relative_dir(normalize_asset_dir_name("052411_100"))
    scope_dir = image_root / movie_dir
    scope_dir.mkdir(parents=True)
    cover = (scope_dir / "cover.jpg").relative_to(image_root).as_posix()
    plot = (scope_dir / "plot-0.jpg").relative_to(image_root).as_posix()
    nested = (
        (scope_dir / "media" / "1" / "thumbnails" / "0.webp")
        .relative_to(image_root)
        .as_posix()
    )
    other_dir = movie_asset_relative_dir(normalize_asset_dir_name("052411X100"))
    other_scope_dir = image_root / other_dir
    other_scope_dir.mkdir(parents=True)
    other_cover = (other_scope_dir / "cover.jpg").relative_to(image_root).as_posix()
    for origin in (cover, plot, nested, other_cover):
        Image.create(origin=origin)

    assert image_pack_service.live_origins(movie_dir) == sorted([cover, plot])


def test_rebuild_movie_asset_pack_retries_on_concurrent_new_image(
    test_db, monkeypatch, tmp_path
):
    movie, movie_dir, _ = _prepare_movie(tmp_path, monkeypatch)
    rel_dir = movie_asset_relative_dir(normalize_asset_dir_name(movie.movie_number))
    new_origin = (rel_dir / "cover-new.png").as_posix()
    original_write_pack = image_pack_service.write_pack
    injected = {"done": False}

    def write_pack_with_concurrent_commit(target_path, entries):
        original_write_pack(target_path, entries)
        if not injected["done"]:
            injected["done"] = True
            (movie_dir / "cover-new.png").write_bytes(b"new-cover-bytes")
            Image.create(origin=new_origin)

    monkeypatch.setattr(
        image_pack_service, "write_pack", write_pack_with_concurrent_commit
    )

    assert image_pack_service.rebuild_movie_asset_pack(rel_dir) is True
    assert read_image_bytes(new_origin) == b"new-cover-bytes"
    with zipfile.ZipFile(movie_dir / MOVIE_ASSETS_PACK_NAME) as archive:
        assert "cover-new.png" in archive.namelist()


def test_prepare_metadata_images_failure_does_not_leak_or_touch_existing_pack(
    test_db, monkeypatch, tmp_path
):
    import pytest
    from PIL import UnidentifiedImageError

    from src.service.catalog.movie_image_service import MovieImageService

    movie, movie_dir, origins = _prepare_movie(tmp_path, monkeypatch)
    rel_dir = movie_asset_relative_dir(normalize_asset_dir_name(movie.movie_number))
    assert image_pack_service.rebuild_movie_asset_pack(rel_dir) is True
    concurrent_loose = movie_dir / "cover-concurrent.png"
    concurrent_loose.write_bytes(b"concurrent")
    corrupt_src = tmp_path / "corrupt.jpg"
    corrupt_src.write_bytes(b"not-a-valid-image")

    with (
        MovieImageService() as image_service,
        pytest.raises(UnidentifiedImageError),
        image_service.prepare_metadata_images(
            movie.movie_number, str(corrupt_src), [], generate_thin_cover=False
        ),
    ):
        pass

    # 失败路径绝不应在资产目录留下残留文件，也不应误触发 rebuild 删掉并发散落文件。
    assert concurrent_loose.is_file()
    assert sorted(p.name for p in movie_dir.iterdir()) == [
        MOVIE_ASSETS_PACK_NAME,
        "cover-concurrent.png",
    ]
    assert read_image_bytes(origins[0]) == b"cover-bytes"


def test_prepare_packed_metadata_images_writes_pack_directly_and_cleans_uncommitted_tmp(
    test_db, monkeypatch, tmp_path
):
    from PIL import Image as PillowImage

    from src.config.config import settings
    from src.service.catalog.movie_image_service import MovieImageService

    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    cover_src = src_dir / "cover.jpg"
    plot_src = src_dir / "plot.jpg"
    PillowImage.new("RGB", (60, 40), (20, 40, 60)).save(cover_src, format="JPEG")
    PillowImage.new("RGB", (40, 60), (60, 40, 20)).save(plot_src, format="JPEG")

    rel_dir = movie_asset_relative_dir(normalize_asset_dir_name("DIRECT-001"))
    movie_dir = image_root / rel_dir

    # 未调用 commit_pack 时应自动清理临时包，目录里不留任何残留。
    with (
        MovieImageService() as image_service,
        image_service.prepare_packed_metadata_images(
            "DIRECT-001", str(cover_src), [str(plot_src)]
        ) as (_cover, _plots, _thin, _commit_pack),
    ):
        pass
    assert not list(movie_dir.glob("*"))

    # 提交后只落一个 assets.zip，不产生任何散文件或 metadata-* 临时目录。
    with (
        MovieImageService() as image_service,
        image_service.prepare_packed_metadata_images(
            "DIRECT-001", str(cover_src), [str(plot_src)]
        ) as (cover, plots, thin, commit_pack),
    ):
        assert cover is not None
        assert len(plots) == 1
        assert thin.selected_plot_index == 0
        commit_pack()

    assert [p.name for p in movie_dir.iterdir()] == [MOVIE_ASSETS_PACK_NAME]
    assert not list(image_root.glob("metadata-*"))
    assert read_image_bytes(cover.relative_path) == cover_src.read_bytes()
    assert read_image_bytes(plots[0].relative_path) == plot_src.read_bytes()


def test_catalog_import_persists_packed_images_and_merges_if_pack_appears_concurrently(
    test_db, monkeypatch, tmp_path
):
    from PIL import Image as PillowImage

    from src.common.image_store import write_pack
    from src.config.config import settings
    from src.plugins.extensions.metadata import PluginMovieMetadata
    from src.service.catalog.movie_image_service import MovieImageService
    from src.service.catalog.movie_metadata_service import CatalogImportService

    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    cover_src = src_dir / "cover.jpg"
    plot_src = src_dir / "plot.jpg"
    PillowImage.new("RGB", (60, 40), (20, 40, 60)).save(cover_src, format="JPEG")
    PillowImage.new("RGB", (40, 60), (60, 40, 20)).save(plot_src, format="JPEG")

    detail = PluginMovieMetadata(
        movie_number="PACKED-IMPORT-001",
        title="Packed Movie",
        release_date="2026-01-01",
        duration_minutes=120,
        cover_image_path=str(cover_src),
        plot_image_paths=[str(plot_src)],
    )
    with CatalogImportService() as import_service:
        movie, created = import_service.import_movie(
            detail, {"plugin_id": "test", "display_name": "test"}
        )

    assert created is True
    reloaded = Movie.get_by_id(movie.id)
    assert reloaded.cover_image_id is not None
    assert reloaded.thin_cover_image_id is not None
    plot_links = list(MoviePlotImage.select().where(MoviePlotImage.movie == reloaded))
    assert len(plot_links) == 1
    assert reloaded.thin_cover_image_id == plot_links[0].image_id
    assert read_image_bytes(reloaded.cover_image.origin) == cover_src.read_bytes()
    assert read_image_bytes(plot_links[0].image.origin) == plot_src.read_bytes()

    rel_dir = movie_asset_relative_dir(normalize_asset_dir_name("PACKED-IMPORT-001"))
    assert [p.name for p in (image_root / rel_dir).iterdir()] == [MOVIE_ASSETS_PACK_NAME]

    # 模拟并发场景：进入 prepare_packed_metadata_images 时目录为空，但 commit_pack 前已有资产包。
    rel_dir_race = movie_asset_relative_dir(normalize_asset_dir_name("PACKED-RACE-001"))
    race_dir = image_root / rel_dir_race
    existing_origin = (rel_dir_race / "cover-existing.jpg").as_posix()
    Image.create(origin=existing_origin)
    with (
        MovieImageService() as image_service,
        image_service.prepare_packed_metadata_images(
            "PACKED-RACE-001", str(cover_src), []
        ) as (cover_task, _plots, _thin, commit_pack),
    ):
        assert cover_task is not None
        # 在 commit_pack 之前外部并发写入了另一张图片的资产包。
        write_pack(race_dir / MOVIE_ASSETS_PACK_NAME, [("cover-existing.jpg", b"existing")])
        persisted = image_service.persist_prepared_image(cover_task)
        assert persisted is not None
        commit_pack()

    assert read_image_bytes(existing_origin) == b"existing"
    assert read_image_bytes(cover_task.relative_path) == cover_src.read_bytes()
