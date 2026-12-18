"""解析并下载随镜像内置的 Flutter Web 静态包。

默认从前端仓 ``tinypinglite/sakuramedia`` 的最新正式 Release 获取
``sakuramedia-web-<tag>.tar.gz`` 并校验 SHA-256，安全解压到输出目录。
本地手动构建默认不启用（``SAKURAMEDIA_BUNDLED_WEB=0``）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

GITHUB_API_ROOT = "https://api.github.com"
DEFAULT_WEB_REPO = "tinypinglite/sakuramedia"
BUILD_INFO_NAME = "WEB-BUILD-INFO.json"
HTTP_TIMEOUT_SECONDS = 60.0
_ASSET_PATTERN = re.compile(r"^sakuramedia-web-.*\.tar\.gz$")
_SHA256_PATTERN = re.compile(r"\b([0-9a-fA-F]{64})\b")
_DIGEST_PATTERN = re.compile(r"^sha256:([0-9a-fA-F]{64})$")


@dataclass(frozen=True)
class ResolvedWebBundle:
    repo: str
    tag: str
    asset_name: str
    download_url: str
    sha256_asset_url: str | None
    digest_sha256: str | None


def _github_headers(token: str | None, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "User-Agent": "SakuraMedia-BundledWeb/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_bytes(url: str, *, headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return response.read()


def _http_get_json(url: str, *, token: str | None = None) -> Any:
    raw = _http_get_bytes(url, headers=_github_headers(token))
    return json.loads(raw.decode("utf-8"))


def _extract_sha256_from_digest(digest: object) -> str | None:
    if not isinstance(digest, str):
        return None
    match = _DIGEST_PATTERN.match(digest.strip())
    return match.group(1).lower() if match else None


def resolve_release_asset(
    release: dict[str, Any],
    *,
    repo: str,
) -> ResolvedWebBundle:
    tag = str(release.get("tag_name") or "").strip()
    if not tag:
        raise ValueError("GitHub Release missing tag_name")
    assets = release.get("assets") or []
    archive_asset: dict[str, Any] | None = None
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if _ASSET_PATTERN.match(name):
            archive_asset = item
            break
    if archive_asset is None:
        raise ValueError(f"Release {repo}@{tag} does not contain a sakuramedia-web-*.tar.gz asset")

    asset_name = str(archive_asset["name"])
    download_url = str(archive_asset.get("browser_download_url") or "")
    if not download_url:
        raise ValueError(f"Asset {asset_name} missing browser_download_url")

    sha_name = f"{asset_name}.sha256"
    sha_asset = next(
        (
            item
            for item in assets
            if isinstance(item, dict) and item.get("name") == sha_name
        ),
        None,
    )
    sha_url = str(sha_asset.get("browser_download_url") or "") if sha_asset else None
    digest_sha = _extract_sha256_from_digest(archive_asset.get("digest"))
    return ResolvedWebBundle(
        repo=repo,
        tag=tag,
        asset_name=asset_name,
        download_url=download_url,
        sha256_asset_url=sha_url or None,
        digest_sha256=digest_sha,
    )


def _fetch_release_metadata(
    *,
    repo: str,
    pin: str | None,
    include_prerelease: bool,
    token: str | None,
) -> dict[str, Any]:
    if pin:
        url = f"{GITHUB_API_ROOT}/repos/{repo}/releases/tags/{pin}"
        return _http_get_json(url, token=token)
    if include_prerelease:
        url = f"{GITHUB_API_ROOT}/repos/{repo}/releases?per_page=30"
        releases = _http_get_json(url, token=token)
        for release in releases:
            if not isinstance(release, dict) or release.get("draft"):
                continue
            try:
                resolve_release_asset(release, repo=repo)
                return release
            except ValueError:
                continue
        raise ValueError(f"No non-draft release in {repo} contains a Web bundle asset")
    url = f"{GITHUB_API_ROOT}/repos/{repo}/releases/latest"
    return _http_get_json(url, token=token)


def parse_sha256_text(text: str) -> str:
    match = _SHA256_PATTERN.search(text or "")
    if match is None:
        raise ValueError("Unable to parse SHA-256 checksum from .sha256 file")
    return match.group(1).lower()


def verify_sha256(data: bytes, expected_sha256: str) -> None:
    actual = hashlib.sha256(data).hexdigest().lower()
    if actual != expected_sha256.lower():
        raise ValueError(f"SHA-256 mismatch: expected {expected_sha256}, got {actual}")


def safe_extract_tar(archive_path: Path, destination: Path) -> None:
    """安全解压 tar.gz：拒绝路径穿越、绝对路径与任何符号/硬链接条目。"""
    dest_root = destination.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode="r:gz") as archive:
        members = archive.getmembers()
        for member in members:
            raw_name = member.name.replace("\\", "/")
            if "\x00" in raw_name or raw_name.startswith("/"):
                raise ValueError(f"Unsafe archive entry path: {member.name}")
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"Unsupported archive entry type: {member.name}")
            parts = [part for part in PurePosixPath(raw_name).parts if part != "."]
            if any(part == ".." for part in parts):
                raise ValueError(f"Path traversal in archive entry: {member.name}")
            if not parts:
                continue
            target_path = (dest_root / PurePosixPath(*parts)).resolve()
            try:
                target_path.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"Archive entry escapes target dir: {member.name}") from exc
            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError(f"Failed to read archive entry: {member.name}")
                with source, target_path.open("wb") as handle:
                    shutil.copyfileobj(source, handle)


def main() -> None:
    parser = argparse.ArgumentParser(description="Resolve or fetch bundled Flutter Web assets.")
    parser.add_argument("--mode", choices=("resolve", "fetch"), required=True)
    parser.add_argument("--repo", default=DEFAULT_WEB_REPO)
    parser.add_argument("--output", default="/web")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument("--pin", default="")
    parser.add_argument("--include-prerelease", action="store_true")
    args = parser.parse_args()

    token = args.token.strip() or None
    pin = args.pin.strip() or None

    release = _fetch_release_metadata(
        repo=args.repo,
        pin=pin,
        include_prerelease=args.include_prerelease,
        token=token,
    )
    resolved = resolve_release_asset(release, repo=args.repo)
    print(json.dumps(resolved.__dict__, ensure_ascii=False, indent=2))
    if args.mode == "resolve":
        return

    output_dir = Path(args.output)
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    headers = _github_headers(token, accept="application/octet-stream")
    archive_bytes = _http_get_bytes(resolved.download_url, headers=headers)

    expected_sha = resolved.digest_sha256
    if not expected_sha and resolved.sha256_asset_url:
        sha_text = _http_get_bytes(
            resolved.sha256_asset_url,
            headers=headers,
        ).decode("utf-8", errors="replace")
        expected_sha = parse_sha256_text(sha_text)
    if not expected_sha:
        raise SystemExit(
            f"Missing SHA-256 checksum (neither release digest nor .sha256 asset) for {resolved.asset_name}"
        )
    verify_sha256(archive_bytes, expected_sha)

    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write(archive_bytes)
    try:
        safe_extract_tar(tmp_path, output_dir)
    finally:
        tmp_path.unlink(missing_ok=True)

    if not (output_dir / "index.html").is_file():
        raise SystemExit(f"Extracted web bundle is missing index.html in {output_dir}")

    build_info = {
        "repo": resolved.repo,
        "tag": resolved.tag,
        "asset_name": resolved.asset_name,
        "sha256": expected_sha,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    (output_dir / BUILD_INFO_NAME).write_text(
        json.dumps(build_info, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
