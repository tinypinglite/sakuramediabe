from __future__ import annotations

import gzip
from pathlib import Path

from src.api import web_static
from src.api.app import create_app


def _write_web_bundle(root: Path, *, index_html: str = "<!doctype html><title>SakuraMedia</title>") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(index_html, encoding="utf-8")
    (root / "index.html.gz").write_bytes(gzip.compress(index_html.encode("utf-8")))
    js_payload = b"console.log('sakuramedia');" * 100
    (root / "main.dart.js").write_bytes(js_payload)
    (root / "main.dart.js.gz").write_bytes(gzip.compress(js_payload))
    (root / ".last_build_id").write_text("secret-marker", encoding="utf-8")
    fonts_dir = root / "fonts" / "roboto"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    (fonts_dir / "font.woff2").write_bytes(b"wOF2mock")
    canvaskit_dir = root / "canvaskit"
    canvaskit_dir.mkdir(parents=True, exist_ok=True)
    wasm_payload = b"\x00asm\x01\x00\x00\x00" * 64
    (canvaskit_dir / "canvaskit.wasm").write_bytes(wasm_payload)
    (canvaskit_dir / "canvaskit.wasm.gz").write_bytes(gzip.compress(wasm_payload))


def test_root_falls_back_to_landing_when_no_web_bundle(client, monkeypatch, tmp_path):
    monkeypatch.delenv(web_static.WEB_DIR_ENV_VAR, raising=False)
    monkeypatch.setattr(web_static, "DATA_WEB_DIR", tmp_path / "missing-data")
    monkeypatch.setattr(web_static, "BUNDLED_WEB_DIR", tmp_path / "missing-app")

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "后端服务运行中" in response.text


def test_root_and_assets_served_from_web_bundle_with_gzip_and_cache(
    client, monkeypatch, tmp_path
):
    web_root = tmp_path / "web"
    _write_web_bundle(web_root)
    (tmp_path / "outside.txt").write_text("do-not-leak", encoding="utf-8")
    monkeypatch.setenv(web_static.WEB_DIR_ENV_VAR, str(web_root))

    index_res = client.get("/", headers={"Accept-Encoding": "identity"})
    assert index_res.status_code == 200
    assert "<title>SakuraMedia</title>" in index_res.text
    assert index_res.headers["cache-control"] == "no-cache"
    assert index_res.headers["x-robots-tag"] == "noindex, nofollow"
    assert "accept-encoding" in index_res.headers["vary"].lower()

    # httpx transparently decodes Content-Encoding: gzip when present.
    js_gz = client.get("/main.dart.js", headers={"Accept-Encoding": "gzip"})
    assert js_gz.status_code == 200
    assert js_gz.headers["content-encoding"] == "gzip"
    assert "javascript" in js_gz.headers["content-type"]
    assert js_gz.headers["cache-control"] == "no-cache"
    assert js_gz.content == (web_root / "main.dart.js").read_bytes()

    js_plain = client.get("/main.dart.js", headers={"Accept-Encoding": "identity"})
    assert js_plain.status_code == 200
    assert "content-encoding" not in js_plain.headers
    assert js_plain.content == (web_root / "main.dart.js").read_bytes()

    wasm_res = client.get("/canvaskit/canvaskit.wasm", headers={"Accept-Encoding": "identity"})
    assert wasm_res.status_code == 200
    assert wasm_res.headers["content-type"] == "application/wasm"
    assert wasm_res.headers["cache-control"] == "public, max-age=31536000, immutable"

    font_res = client.get("/fonts/roboto/font.woff2", headers={"Accept-Encoding": "identity"})
    assert font_res.status_code == 200
    assert font_res.headers["content-type"] == "font/woff2"
    assert font_res.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_web_root_resolution_priority(monkeypatch, tmp_path):
    env_dir = tmp_path / "env"
    data_dir = tmp_path / "data"
    bundled_dir = tmp_path / "bundled"
    _write_web_bundle(env_dir, index_html="env")
    _write_web_bundle(data_dir, index_html="data")
    _write_web_bundle(bundled_dir, index_html="bundled")

    monkeypatch.setattr(web_static, "DATA_WEB_DIR", data_dir)
    monkeypatch.setattr(web_static, "BUNDLED_WEB_DIR", bundled_dir)

    monkeypatch.setenv(web_static.WEB_DIR_ENV_VAR, str(env_dir))
    assert web_static.resolve_web_root() == env_dir

    monkeypatch.delenv(web_static.WEB_DIR_ENV_VAR, raising=False)
    assert web_static.resolve_web_root() == data_dir

    monkeypatch.setattr(web_static, "DATA_WEB_DIR", tmp_path / "no-data")
    assert web_static.resolve_web_root() == bundled_dir

    monkeypatch.setenv(web_static.WEB_DIR_ENV_VAR, str(tmp_path / "missing-env"))
    assert web_static.resolve_web_root() is None


def test_security_and_api_404_405_preserved(client, monkeypatch, tmp_path):
    web_root = tmp_path / "web"
    _write_web_bundle(web_root)
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")
    monkeypatch.setenv(web_static.WEB_DIR_ENV_VAR, str(web_root))

    for bad_path in (
        "/../secret.txt",
        "/%2e%2e/secret.txt",
        "/.last_build_id",
        "/main.dart.js.gz",
        "/api-does-not-exist",
    ):
        res = client.get(bad_path)
        assert res.status_code == 404, bad_path
        assert res.json()["error"]["code"] == "http_error"

    assert client.get("/healthz").status_code == 200
    assert client.get("/auth/tokens").status_code == 405


def test_web_static_routes_excluded_from_openapi():
    paths = create_app().openapi()["paths"]
    assert "/" not in paths
    assert "/{asset_path:path}" not in paths
