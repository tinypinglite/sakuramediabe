"""单端口托管 Flutter Web 静态资源。

根路径 ``/`` 在静态包存在时返回 ``index.html``，否则回退 ``landing.py``；
所有其他路径只在静态包内存在真实文件时放行，绝不对缺失路径回退 ``index.html``，
确保 API 404 依然返回标准 JSON 错误结构。
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path, PurePosixPath

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

#精简镜像 (python:3.10-slim-bookworm) 的系统 mime.types 可能缺少 wasm / woff2。
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/javascript", ".js")

WEB_DIR_ENV_VAR = "SAKURAMEDIA_WEB_DIR"
DATA_WEB_DIR = Path("/data/web")
BUNDLED_WEB_DIR = Path("/app/web")

_NO_CACHE_FILES = frozenset(
    {
        "index.html",
        "flutter_bootstrap.js",
        "flutter_service_worker.js",
        "version.json",
        "manifest.json",
    }
)
_IMMUTABLE_PREFIXES = ("fonts/", "canvaskit/", "assets/")
_ROBOTS_HEADER = "noindex, nofollow"


def resolve_web_root() -> Path | None:
    """按 SAKURAMEDIA_WEB_DIR -> /data/web -> /app/web 顺序解析有效静态目录。"""
    env_dir = (os.environ.get(WEB_DIR_ENV_VAR) or "").strip()
    if env_dir:
        candidate = Path(env_dir)
        return candidate if (candidate / "index.html").is_file() else None
    for candidate in (DATA_WEB_DIR, BUNDLED_WEB_DIR):
        if (candidate / "index.html").is_file():
            return candidate
    return None


def _resolve_static_file(web_root: Path, relative_path: str) -> Path | None:
    normalized = (relative_path or "").strip()
    if (
        not normalized
        or normalized.startswith("/")
        or "\\" in normalized
        or "\x00" in normalized
        or normalized.endswith(".gz")
    ):
        return None
    parts = normalized.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        return None
    root = web_root.resolve()
    candidate = (root / PurePosixPath(*parts)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _accepts_gzip(accept_encoding: str) -> bool:
    for item in accept_encoding.split(","):
        parts = [part.strip().lower() for part in item.split(";")]
        if not parts or parts[0] != "gzip":
            continue
        q_value = 1.0
        for param in parts[1:]:
            if param.startswith("q="):
                try:
                    q_value = float(param[2:])
                except ValueError:
                    q_value = 0.0
        return q_value > 0
    return False


def _cache_control_for(relative_path: str) -> str:
    if relative_path in _NO_CACHE_FILES:
        return "no-cache"
    if relative_path.startswith(_IMMUTABLE_PREFIXES):
        return "public, max-age=31536000, immutable"
    return "no-cache"


def build_static_file_response(
    request: Request,
    web_root: Path,
    relative_path: str,
) -> FileResponse | None:
    file_path = _resolve_static_file(web_root, relative_path)
    if file_path is None:
        return None
    media_type, _ = mimetypes.guess_type(relative_path)
    resolved_media_type = media_type or "application/octet-stream"
    gz_path = file_path.with_name(f"{file_path.name}.gz")
    has_gz = gz_path.is_file()
    headers: dict[str, str] = {
        "Cache-Control": _cache_control_for(relative_path),
        "X-Robots-Tag": _ROBOTS_HEADER,
    }
    if has_gz:
        headers["Vary"] = "Accept-Encoding"
        if _accepts_gzip(request.headers.get("accept-encoding", "")):
            headers["Content-Encoding"] = "gzip"
            return FileResponse(
                gz_path,
                media_type=resolved_media_type,
                headers=headers,
            )
    return FileResponse(
        file_path,
        media_type=resolved_media_type,
        headers=headers,
    )


def serve_web_index(request: Request) -> Response | None:
    web_root = resolve_web_root()
    if web_root is None:
        return None
    return build_static_file_response(request, web_root, "index.html")


def register_web_static_routes(app: FastAPI) -> None:
    """在所有 API 路由之后注册静态文件路由；未命中静态文件时保留原有 404/405 语义。"""
    api_routes = list(app.routes)

    @app.api_route(
        "/{asset_path:path}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    async def serve_web_asset(request: Request, asset_path: str):
        web_root = resolve_web_root()
        if web_root is not None:
            response = build_static_file_response(request, web_root, asset_path)
            if response is not None:
                return response
        for route in api_routes:
            match, _ = route.matches(request.scope)
            if match == Match.PARTIAL:
                raise StarletteHTTPException(status_code=405)
        raise StarletteHTTPException(status_code=404)
