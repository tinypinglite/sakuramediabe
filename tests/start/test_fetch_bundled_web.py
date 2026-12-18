from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import tarfile
from pathlib import Path

import pytest


def _load_fetch_bundled_web_module():
    script_path = (
        Path(__file__).resolve().parents[2]
        / "docker"
        / "backend"
        / "fetch_bundled_web.py"
    )
    spec = importlib.util.spec_from_file_location("test_fetch_bundled_web", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous
    return module


_MOD = _load_fetch_bundled_web_module()


def test_resolve_release_asset_extracts_archive_sha_and_digest():
    release = {
        "tag_name": "v0.3.7",
        "assets": [
            {
                "name": "sakuramedia-web-v0.3.7.tar.gz",
                "browser_download_url": "https://example.test/web.tar.gz",
                "digest": "sha256:" + "a" * 64,
            },
            {
                "name": "sakuramedia-web-v0.3.7.tar.gz.sha256",
                "browser_download_url": "https://example.test/web.tar.gz.sha256",
            },
        ],
    }

    resolved = _MOD.resolve_release_asset(release, repo="tinypinglite/sakuramedia")
    assert resolved.tag == "v0.3.7"
    assert resolved.asset_name == "sakuramedia-web-v0.3.7.tar.gz"
    assert resolved.digest_sha256 == "a" * 64
    assert resolved.sha256_asset_url == "https://example.test/web.tar.gz.sha256"


def test_resolve_release_asset_missing_raises():
    with pytest.raises(ValueError, match="sakuramedia-web"):
        _MOD.resolve_release_asset({"tag_name": "v0.3.7", "assets": []}, repo="o/r")


def test_verify_sha256_and_parse_text():
    payload = b"hello web"
    digest = hashlib.sha256(payload).hexdigest()
    assert _MOD.parse_sha256_text(f"{digest}  sakuramedia-web-v0.3.7.tar.gz\n") == digest
    _MOD.verify_sha256(payload, digest)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        _MOD.verify_sha256(payload, "0" * 64)


def _make_tar(path: Path, entries: list[tuple[str, bytes | None, str]]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "file":
                assert data is not None
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                archive.addfile(info)


def test_safe_extract_tar_extracts_valid_bundle(tmp_path):
    archive = tmp_path / "web.tar.gz"
    out = tmp_path / "out"
    _make_tar(archive, [("./index.html", b"<html></html>", "file")])

    _MOD.safe_extract_tar(archive, out)
    assert (out / "index.html").read_bytes() == b"<html></html>"


def test_safe_extract_tar_blocks_traversal_and_symlinks(tmp_path):
    traversal = tmp_path / "traversal.tar.gz"
    _make_tar(traversal, [("../escape.txt", b"bad", "file")])
    with pytest.raises(ValueError, match="Path traversal"):
        _MOD.safe_extract_tar(traversal, tmp_path / "out1")

    absolute = tmp_path / "abs.tar.gz"
    _make_tar(absolute, [("/etc/passwd", b"bad", "file")])
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        _MOD.safe_extract_tar(absolute, tmp_path / "out2")

    symlink = tmp_path / "sym.tar.gz"
    _make_tar(symlink, [("evil", None, "sym")])
    with pytest.raises(ValueError, match="Unsupported archive entry type"):
        _MOD.safe_extract_tar(symlink, tmp_path / "out3")
