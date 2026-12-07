import zipfile
from pathlib import Path

import pytest

from src.common.image_store import (
    image_pack_path,
    read_image_bytes,
    read_image_bytes_batch,
    write_pack,
)
from src.config.config import settings


def _use_image_root(monkeypatch, tmp_path: Path) -> Path:
    image_root = tmp_path / "assets"
    image_root.mkdir()
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    return image_root


def test_read_image_bytes_reads_plain_file(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "videos/302/cover/0.webp"
    target = image_root / relative_path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"cover-bytes")

    assert image_pack_path(relative_path) is None
    assert read_image_bytes(relative_path) == b"cover-bytes"


def test_read_image_bytes_prefers_pack_entry(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "movies/aa/AAA-001/media/7/thumbnails/10.webp"
    thumbnails_dir = image_root / Path(relative_path).parent
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "10.webp").write_bytes(b"legacy-bytes")
    pack_path = thumbnails_dir.with_name("thumbnails.zip")
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("10.webp", b"packed-bytes")

    assert image_pack_path(relative_path) == pack_path
    assert read_image_bytes(relative_path) == b"packed-bytes"


def test_read_image_bytes_falls_back_to_file_when_entry_missing(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "movies/aa/AAA-001/media/7/thumbnails/10.webp"
    thumbnails_dir = image_root / Path(relative_path).parent
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "10.webp").write_bytes(b"legacy-bytes")
    pack_path = thumbnails_dir.with_name("thumbnails.zip")
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("20.webp", b"other-entry")

    assert read_image_bytes(relative_path) == b"legacy-bytes"


def test_read_image_bytes_missing_entry_and_file_raises(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "movies/aa/AAA-001/media/7/thumbnails/10.webp"
    thumbnails_dir = image_root / Path(relative_path).parent
    thumbnails_dir.mkdir(parents=True)
    pack_path = thumbnails_dir.with_name("thumbnails.zip")
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("20.webp", b"other-entry")

    with pytest.raises(FileNotFoundError):
        read_image_bytes(relative_path)


def test_read_image_bytes_corrupt_pack_falls_back_to_file(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "movies/aa/AAA-001/media/7/thumbnails/10.webp"
    thumbnails_dir = image_root / Path(relative_path).parent
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "10.webp").write_bytes(b"legacy-bytes")
    (thumbnails_dir.with_name("thumbnails.zip")).write_bytes(b"not-a-zip")

    assert read_image_bytes(relative_path) == b"legacy-bytes"


def test_movie_assets_pack_resolution_and_read(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    relative_path = "movies/ab/AAA-001/cover.jpg"
    movie_dir = image_root / "movies" / "ab" / "AAA-001"
    movie_dir.mkdir(parents=True)
    pack_path = movie_dir / "assets.zip"
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("cover.jpg", b"packed-cover")

    assert image_pack_path(relative_path) == pack_path
    assert read_image_bytes(relative_path) == b"packed-cover"


def test_subtitle_paths_have_no_pack(monkeypatch, tmp_path):
    _use_image_root(monkeypatch, tmp_path)

    assert image_pack_path("movies/ab/AAA-001/subtitles/AAA-001-1.srt") is None


def test_write_pack_stores_entries_without_compression(tmp_path):
    source = tmp_path / "0.webp"
    source.write_bytes(b"file-entry-bytes")
    pack_path = tmp_path / "nested" / "thumbnails.zip"

    write_pack(pack_path, [("0.webp", source), ("10.webp", b"bytes-entry")])

    with zipfile.ZipFile(pack_path) as archive:
        assert sorted(archive.namelist()) == ["0.webp", "10.webp"]
        assert archive.read("0.webp") == b"file-entry-bytes"
        assert archive.read("10.webp") == b"bytes-entry"
        assert archive.getinfo("0.webp").compress_type == zipfile.ZIP_STORED


def test_read_image_bytes_batch_opens_each_pack_once_and_falls_back(monkeypatch, tmp_path):
    image_root = _use_image_root(monkeypatch, tmp_path)
    rel_packed_1 = "movies/aa/AAA-001/media/7/thumbnails/10.webp"
    rel_packed_2 = "movies/aa/AAA-001/media/7/thumbnails/20.webp"
    rel_fallback = "movies/aa/AAA-001/media/7/thumbnails/30.webp"
    rel_missing = "movies/aa/AAA-001/media/7/thumbnails/40.webp"
    rel_plain = "videos/302/cover/0.webp"
    rel_corrupt_zip = "movies/aa/AAA-001/media/8/thumbnails/10.webp"

    thumbnails_dir = image_root / Path(rel_packed_1).parent
    thumbnails_dir.mkdir(parents=True)
    (thumbnails_dir / "30.webp").write_bytes(b"loose-30")
    pack_path = thumbnails_dir.with_name("thumbnails.zip")
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("10.webp", b"packed-10")
        archive.writestr("20.webp", b"packed-20")

    plain_path = image_root / rel_plain
    plain_path.parent.mkdir(parents=True)
    plain_path.write_bytes(b"plain-cover")

    corrupt_dir = image_root / Path(rel_corrupt_zip).parent
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "10.webp").write_bytes(b"corrupt-fallback")
    corrupt_dir.with_name("thumbnails.zip").write_bytes(b"not-a-zip")

    opened_packs: list[Path] = []
    real_zip_file = zipfile.ZipFile

    def spy_zip_file(file, *args, **kwargs):
        opened_packs.append(Path(file))
        return real_zip_file(file, *args, **kwargs)

    monkeypatch.setattr(zipfile, "ZipFile", spy_zip_file)

    results = read_image_bytes_batch(
        [
            rel_packed_1,
            rel_fallback,
            rel_plain,
            rel_packed_2,
            rel_missing,
            rel_corrupt_zip,
        ]
    )

    assert opened_packs.count(pack_path) == 1
    assert results[0] == (b"packed-10", None)
    assert results[1] == (b"loose-30", None)
    assert results[2] == (b"plain-cover", None)
    assert results[3] == (b"packed-20", None)
    assert results[4][0] is None and isinstance(results[4][1], FileNotFoundError)
    assert results[5] == (b"corrupt-fallback", None)
