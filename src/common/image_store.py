"""媒体图片字节的统一读取入口：缩略图包优先、单文件兜底。

缩略图包与缩略图目录同级同名（``thumbnails.zip``）。包一旦存在即视为该 media
缩略图的主要存储；包内条目缺失时回退同名单文件，两者都没有时按"文件缺失"
处理（``FileNotFoundError``），与旧版调用方的异常语义保持一致。
"""

from __future__ import annotations

import os
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath

from src.common.file_signatures import resolve_image_file_path
from src.common.media_paths import image_pack_relative_path, media_image_root_path
from src.common.utils import atomic_write_bytes


def image_pack_path(relative_path: str) -> Path | None:
    """图片对应的包绝对路径；非可打包路径返回 None（不检查是否存在）。"""
    pack_relative = image_pack_relative_path(relative_path)
    if pack_relative is None:
        return None
    return media_image_root_path() / pack_relative


def read_image_bytes(relative_path: str) -> bytes:
    """读取图片字节：包条目优先，缺失时回退单文件，均不存在抛 FileNotFoundError。"""
    pack_path = image_pack_path(relative_path)
    if pack_path is not None and pack_path.is_file():
        entry_name = PurePosixPath(relative_path.replace("\\", "/")).name
        try:
            with zipfile.ZipFile(pack_path) as archive:
                return archive.read(entry_name)
        except (KeyError, zipfile.BadZipFile):
            # 条目缺失或包损坏属于异常状态：回退单文件，文件也不在则按缺失处理。
            pass
    return resolve_image_file_path(relative_path).read_bytes()


def read_image_bytes_batch(
    relative_paths: Sequence[str],
) -> list[tuple[bytes | None, Exception | None]]:
    """批量读取图片字节：同一 ZIP 包只打开一次，条目缺失或包损坏时回退单文件。"""
    results: list[tuple[bytes | None, Exception | None]] = [
        (None, None) for _ in relative_paths
    ]
    grouped_by_pack: dict[Path, list[tuple[int, str]]] = {}
    loose_items: list[tuple[int, str]] = []

    for index, relative_path in enumerate(relative_paths):
        pack_path = image_pack_path(relative_path)
        if pack_path is not None:
            grouped_by_pack.setdefault(pack_path, []).append((index, relative_path))
        else:
            loose_items.append((index, relative_path))

    for pack_path, entries in grouped_by_pack.items():
        try:
            if not pack_path.is_file():
                loose_items.extend(entries)
                continue
            archive = zipfile.ZipFile(pack_path)
        except (zipfile.BadZipFile, OSError):
            loose_items.extend(entries)
            continue
        with archive:
            for index, relative_path in entries:
                entry_name = PurePosixPath(relative_path.replace("\\", "/")).name
                try:
                    results[index] = (archive.read(entry_name), None)
                except (KeyError, zipfile.BadZipFile, OSError):
                    loose_items.append((index, relative_path))

    for index, relative_path in loose_items:
        try:
            results[index] = (resolve_image_file_path(relative_path).read_bytes(), None)
        except Exception as exc:
            results[index] = (None, exc)

    return results


def write_image_file(relative_path: str, data: bytes) -> None:
    """写松散图片文件：先写临时文件再原子替换，避免半成品被读取。"""
    atomic_write_bytes(resolve_image_file_path(relative_path), data)


def delete_image_file(relative_path: str) -> None:
    """按库内相对路径删除松散图片文件；文件本就不存在时静默放行。"""
    try:
        resolve_image_file_path(relative_path).unlink()
    except FileNotFoundError:
        return


def write_pack(
    pack_path: Path,
    entries: Iterable[tuple[str, Path | bytes]],
    *,
    sync: bool = False,
) -> None:
    """写 ZIP_STORED 图片包；调用方负责临时路径与原子替换。

    图片已是压缩格式，包只作容器不压缩；逐条目按给定顺序写入。
    派生缓存包默认不做逐包 fsync，减少大量小包写入时的磁盘刷盘放大。
    """
    pack_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        pack_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True
    ) as archive:
        for entry_name, source in entries:
            if isinstance(source, bytes):
                archive.writestr(entry_name, source)
            else:
                archive.write(source, arcname=entry_name)
    if sync:
        descriptor = os.open(pack_path, os.O_RDWR)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
