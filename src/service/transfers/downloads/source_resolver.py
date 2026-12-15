"""Canonical host-side download source and BT info-hash resolution."""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import httpx

from src.common.errors import ApiError
from src.plugins.provider_protocol import DownloadSourceKind

MAX_TORRENT_BYTES = 10 * 1024 * 1024
MAX_HTTP_REDIRECTS = 5
BT_SOURCE_KINDS: frozenset[DownloadSourceKind] = frozenset({"magnet", "torrent"})

_ED2K_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_HTTP_SCHEMES = {"http", "https"}
_MAGNET_NAME_PATTERN = re.compile(r"[?&]dn=([^&]*)", re.IGNORECASE)


@dataclass(frozen=True)
class ResolvedDownloadSource:
    kind: DownloadSourceKind
    source_uri: str
    resource_key: str
    info_hash: str | None
    display_name: str | None
    torrent_bytes: bytes | None = None


def _invalid_source(message: str) -> ApiError:
    return ApiError(422, "invalid_download_source", message)


def canonical_info_hash(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", value):
        return value.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", value):
        return base64.b32decode(value.upper()).hex()
    raise ApiError(422, "invalid_download_resource_hash", "资源缺少有效的 BT hash")


def resolve_magnet(source_uri: str) -> tuple[str, str | None]:
    """解析磁力链接；手动提交只允许磁力，种子文件走上传接口。"""
    if not source_uri.lower().startswith("magnet:"):
        raise _invalid_source("仅支持磁力链接，请上传种子文件")
    match = re.search(r"urn:btih:([A-Za-z0-9]+)", unquote(source_uri), re.IGNORECASE)
    if match is None:
        raise ApiError(
            422, "invalid_download_resource_hash", "磁力链接缺少有效的 BT hash"
        )
    info_hash = canonical_info_hash(match.group(1))
    name_match = _MAGNET_NAME_PATTERN.search(source_uri)
    name = unquote(name_match.group(1)).strip() if name_match is not None else ""
    return info_hash, name or None


def _torrent_info(payload: bytes) -> tuple[str, str | None]:
    import libtorrent as lt

    try:
        info = lt.torrent_info(payload)
        if not info.info_hashes().has_v1():
            raise ValueError("missing v1 hash")
        raw_name = info.name()
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        return canonical_info_hash(str(info.info_hash())), name or None
    except (RuntimeError, ValueError) as exc:
        raise ApiError(
            422, "invalid_download_torrent", "种子文件无效或缺少 BT v1 hash"
        ) from exc


def resolve_torrent_upload(payload: bytes) -> tuple[str, str | None]:
    """解析页面上传的 .torrent 字节，返回 info hash 与种子内名称。"""
    if not payload:
        raise ApiError(422, "invalid_download_torrent", "种子文件为空")
    if len(payload) > MAX_TORRENT_BYTES:
        raise ApiError(422, "download_torrent_too_large", "种子文件超过大小限制")
    return _torrent_info(payload)


def _resolve_magnet_source(source_uri: str) -> ResolvedDownloadSource:
    info_hash, name = resolve_magnet(source_uri)
    return ResolvedDownloadSource(
        kind="magnet",
        source_uri=source_uri,
        resource_key=f"bt:{info_hash}",
        info_hash=info_hash,
        display_name=name,
    )


def infer_candidate_source_kind(source_uri: str) -> DownloadSourceKind | None:
    """纯本地静态识别候选链接协议，不发起网络请求。

    Torznab 语境下 http/https 链接指向种子下载或代理重定向地址，按 torrent 预期处理，
    不当作 HTTP 视频直链。
    """
    text = (source_uri or "").strip()
    if not text:
        return None
    lower = text.lower()
    if lower.startswith("magnet:"):
        return "magnet"
    if lower.startswith("ed2k://"):
        return "ed2k"
    parsed = urlsplit(text)
    if parsed.scheme.lower() in _HTTP_SCHEMES and parsed.netloc:
        return "torrent"
    return None


def _parse_ed2k_parts(source_uri: str) -> tuple[str, int, str]:
    parts = source_uri.split("|")
    if (
        len(parts) < 6
        or parts[0].lower() != "ed2k://"
        or parts[1].lower() != "file"
        or not source_uri.rstrip().endswith("|/")
    ):
        raise _invalid_source("eD2k 链接必须是有效的文件链接")
    name = parts[2].strip()
    if not name:
        raise _invalid_source("eD2k 链接缺少文件名")
    try:
        size = int(parts[3])
    except ValueError as exc:
        raise _invalid_source("eD2k 链接缺少有效的文件大小") from exc
    if size <= 0:
        raise _invalid_source("eD2k 链接缺少有效的文件大小")
    info_hash = parts[4].strip().lower()
    if _ED2K_HASH_RE.fullmatch(info_hash) is None:
        raise _invalid_source("eD2k 链接缺少有效的 MD4 hash")
    return info_hash, size, unquote(name)


def extract_ed2k_size_bytes(source_uri: str) -> int | None:
    """从合法 eD2k 文件链接中提取文件字节数，格式无效时返回 None。"""
    text = (source_uri or "").strip()
    if not text.lower().startswith("ed2k://"):
        return None
    try:
        _, size, _ = _parse_ed2k_parts(text)
    except ApiError:
        return None
    return size


def _resolve_ed2k(source_uri: str) -> ResolvedDownloadSource:
    info_hash, size, display_name = _parse_ed2k_parts(source_uri)
    return ResolvedDownloadSource(
        kind="ed2k",
        source_uri=source_uri,
        resource_key=f"ed2k:{info_hash}:{size}",
        info_hash=None,
        display_name=display_name,
    )


def resolve_candidate_download_source(source_uri: str) -> ResolvedDownloadSource:
    """解析索引器候选链接（magnet / eD2k / HTTP 种子与重定向）为宿主统一来源标识。"""
    text = (source_uri or "").strip()
    if not text:
        raise _invalid_source("下载链接不能为空")
    lower = text.lower()
    if lower.startswith("magnet:"):
        return _resolve_magnet_source(text)
    if lower.startswith("ed2k://"):
        return _resolve_ed2k(text)

    current_uri = text
    try:
        with httpx.Client(
            timeout=120.0, follow_redirects=False, trust_env=False
        ) as client:
            for _ in range(MAX_HTTP_REDIRECTS + 1):
                parsed = urlsplit(current_uri)
                if parsed.scheme.lower() not in _HTTP_SCHEMES or not parsed.netloc:
                    raise _invalid_source("种子链接不受支持")
                with client.stream("GET", current_uri) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise _invalid_source("种子链接重定向地址无效")
                        current_uri = urljoin(current_uri, location).strip()
                        lower_target = current_uri.lower()
                        if lower_target.startswith("magnet:"):
                            return _resolve_magnet_source(current_uri)
                        if lower_target.startswith("ed2k://"):
                            return _resolve_ed2k(current_uri)
                        continue
                    if response.status_code == 404:
                        raise ApiError(
                            404, "download_source_not_found", "种子文件不存在"
                        )
                    if response.status_code >= 500:
                        raise ApiError(
                            503, "download_source_unavailable", "种子文件服务暂不可用"
                        )
                    if not 200 <= response.status_code < 300:
                        raise _invalid_source("种子文件获取失败")
                    payload = bytearray()
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        if len(payload) + len(chunk) > MAX_TORRENT_BYTES:
                            raise ApiError(
                                422,
                                "download_torrent_too_large",
                                "种子文件超过大小限制",
                            )
                        payload.extend(chunk)
                    torrent_bytes = bytes(payload)
                    info_hash, name = _torrent_info(torrent_bytes)
                    return ResolvedDownloadSource(
                        kind="torrent",
                        source_uri=current_uri,
                        resource_key=f"bt:{info_hash}",
                        info_hash=info_hash,
                        display_name=name,
                        torrent_bytes=torrent_bytes,
                    )
        raise _invalid_source("种子链接重定向次数过多")
    except httpx.HTTPError as exc:
        raise ApiError(
            503, "download_source_unavailable", "种子文件获取失败"
        ) from exc


def _resolve_http(source_uri: str) -> ResolvedDownloadSource:
    parsed = urlsplit(source_uri)
    scheme = parsed.scheme.lower()
    if scheme not in _HTTP_SCHEMES or not parsed.netloc:
        raise _invalid_source("HTTP 下载必须使用有效的 http/https 直链")
    if "@" in parsed.netloc:
        raise _invalid_source("HTTP 下载地址不能包含用户名或密码")
    host = parsed.hostname.lower() if parsed.hostname else ""
    if not host:
        raise _invalid_source("HTTP 下载地址缺少主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise _invalid_source("HTTP 下载地址端口无效") from exc
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host
    else:
        netloc = f"{host}:{port}"
    normalized = urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, ""))
    resource_key = "http:" + hashlib.sha256(normalized.encode()).hexdigest()
    path_name = unquote(urlsplit(normalized).path.rsplit("/", 1)[-1])
    return ResolvedDownloadSource(
        kind="http",
        source_uri=source_uri,
        resource_key=resource_key,
        info_hash=None,
        display_name=path_name or None,
    )


def resolve_manual_download_source(
    source_uri: str,
    *,
    source_kind: str | None = None,
    torrent_bytes: bytes | None = None,
) -> ResolvedDownloadSource:
    """Resolve one manually submitted source into a stable host identity."""
    if source_kind is not None and source_kind not in {"magnet", "torrent", "ed2k", "http"}:
        raise _invalid_source("不支持的下载来源类型")
    text = (source_uri or "").strip()

    if torrent_bytes is not None:
        if source_kind not in {None, "torrent"}:
            raise _invalid_source("来源类型与种子文件不匹配")
        info_hash, torrent_name = resolve_torrent_upload(torrent_bytes)
        return ResolvedDownloadSource(
            kind="torrent",
            source_uri=f"magnet:?xt=urn:btih:{info_hash}",
            resource_key=f"bt:{info_hash}",
            info_hash=info_hash,
            display_name=torrent_name,
            torrent_bytes=torrent_bytes,
        )

    if not text:
        raise _invalid_source("下载链接不能为空")

    lower = text.lower()
    if lower.startswith("magnet:"):
        if source_kind not in {None, "magnet"}:
            raise _invalid_source("来源类型与磁力链接不匹配")
        return _resolve_magnet_source(text)
    if lower.startswith("ed2k://"):
        if source_kind not in {None, "ed2k"}:
            raise _invalid_source("来源类型与 eD2k 链接不匹配")
        return _resolve_ed2k(text)
    if lower.startswith(("http://", "https://")):
        if source_kind not in {None, "http"}:
            raise _invalid_source("HTTP 链接只支持直链下载")
        return _resolve_http(text)

    raise _invalid_source("仅支持 magnet、eD2k、HTTP 直链或种子文件")


def resolve_submission_resource_identity(
    *,
    resource_key: str | None,
    info_hash: str | None,
) -> tuple[str, str | None] | None:
    """从提交记录字段解析规范化的 (resource_key, bt_info_hash)；无法识别返回 None。"""
    raw_key = (resource_key or "").strip()
    raw_hash = (info_hash or "").strip()
    canonical_hash: str | None = None
    if raw_hash:
        try:
            canonical_hash = canonical_info_hash(raw_hash)
        except ApiError:
            canonical_hash = None
    if raw_key:
        if raw_key.lower().startswith("bt:"):
            if canonical_hash is None:
                try:
                    canonical_hash = canonical_info_hash(raw_key[3:])
                except ApiError:
                    canonical_hash = None
            if canonical_hash is not None:
                return f"bt:{canonical_hash}", canonical_hash
        return raw_key, canonical_hash
    if canonical_hash is not None:
        return f"bt:{canonical_hash}", canonical_hash
    return None


def resource_suffix(resource_key: str) -> str:
    if resource_key.startswith("bt:"):
        return resource_key[3:][:6]
    if resource_key.startswith("ed2k:"):
        _, info_hash, _size = resource_key.split(":", 2)
        return info_hash[:6]
    if resource_key.startswith("http:"):
        return resource_key[5:][:6]
    return resource_key[:6]
