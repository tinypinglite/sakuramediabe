"""影片图片资产包（``assets.zip``）的重建与存量回填。"""

from __future__ import annotations

import os
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger
from peewee import SQL, NodeList, Value

from src.common.image_store import write_pack
from src.common.media_paths import (
    MOVIE_ASSETS_PACK_NAME,
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.i18n import translate
from src.model import Image, Movie, MoviePlotImage

MAX_REBUILD_ATTEMPTS = 3


def _like_prefix_pattern(prefix: str):
    """LIKE 前缀模式；目录名可能含 ``_``，按 peewee ``startswith`` 同款规则转义。"""
    if any(char in prefix for char in ("_", "%", "\\")):
        escaped = (
            prefix.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
        )
        return NodeList(
            (
                Value(f"{escaped}%", converter=False),
                SQL("ESCAPE"),
                Value("\\", converter=False),
            )
        )
    return f"{prefix}%"


def _loose_asset_files(scope_dir: Path, pack_path: Path) -> list[Path]:
    """返回目录内除包本身及临时包外的平铺单文件/符号链接。"""
    if not scope_dir.is_dir():
        return []
    return [
        entry
        for entry in scope_dir.iterdir()
        if entry.name != pack_path.name
        and not entry.name.startswith(f"{pack_path.name}.")
        and (entry.is_file() or entry.is_symlink())
    ]


class MovieAssetPackService:
    @staticmethod
    def movie_asset_pack_path(movie_dir_relative: PurePosixPath | str) -> Path:
        return (
            media_image_root_path()
            / PurePosixPath(movie_dir_relative)
            / MOVIE_ASSETS_PACK_NAME
        )

    @classmethod
    def remove_movie_asset_pack(cls, movie_dir_relative: PurePosixPath | str) -> None:
        """删除影片资产包与遗留临时包；用于稳定路径覆盖写前先撤掉旧包。"""
        pack_path = cls.movie_asset_pack_path(movie_dir_relative)
        cls._cleanup_stale_temp_packs(pack_path)
        pack_path.unlink(missing_ok=True)

    @classmethod
    def rebuild_movie_asset_pack(cls, movie_dir_relative: PurePosixPath | str) -> bool:
        """重建影片资产包；返回当前是否存在包。活跃集为空时删除包。"""
        movie_dir = PurePosixPath(movie_dir_relative)
        image_root = media_image_root_path()
        pack_path = image_root / movie_dir / MOVIE_ASSETS_PACK_NAME
        scope_dir = image_root / movie_dir

        for _attempt in range(MAX_REBUILD_ATTEMPTS):
            origins = cls.live_origins(movie_dir)
            if not origins:
                pack_path.unlink(missing_ok=True)
                return False
            entries = cls._load_entries(pack_path, image_root, origins)
            if entries is None:
                continue
            cls._cleanup_stale_temp_packs(pack_path)
            tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid.uuid4().hex}")
            try:
                write_pack(tmp_path, entries)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            if cls.live_origins(movie_dir) != origins:
                tmp_path.unlink(missing_ok=True)
                continue
            os.replace(tmp_path, pack_path)
            for entry in _loose_asset_files(scope_dir, pack_path):
                try:
                    entry.unlink()
                except OSError:
                    continue
            return True

        logger.warning(
            "Rebuild movie asset pack skipped due to unstable live set dir={}",
            movie_dir,
        )
        return pack_path.is_file()

    @staticmethod
    def live_origins(movie_dir: PurePosixPath) -> list[str]:
        """影片目录直接子文件的图片 origin；media/ 等子目录不参与打包。"""
        prefix = f"{movie_dir.as_posix()}/"
        return [
            origin
            for (origin,) in Image.select(Image.origin)
            .where(Image.origin.like(_like_prefix_pattern(prefix)))
            .order_by(Image.origin.asc())
            .tuples()
            if origin.startswith(prefix) and "/" not in origin[len(prefix) :]
        ]

    @staticmethod
    def _load_entries(
        pack_path: Path, image_root: Path, origins: list[str]
    ) -> list[tuple[str, bytes]] | None:
        old_archive: zipfile.ZipFile | None = None
        if pack_path.is_file():
            try:
                old_archive = zipfile.ZipFile(pack_path)
            except (zipfile.BadZipFile, OSError) as exc:
                logger.warning(
                    "Open movie asset pack failed pack={} detail={}", pack_path, exc
                )
        entries: list[tuple[str, bytes]] = []
        try:
            for origin in origins:
                entry_name = PurePosixPath(origin).name
                loose_path = image_root / origin
                if loose_path.is_file():
                    entries.append((entry_name, loose_path.read_bytes()))
                    continue
                if old_archive is not None:
                    try:
                        entries.append((entry_name, old_archive.read(entry_name)))
                        continue
                    except KeyError:
                        pass
                return None
            return entries
        finally:
            if old_archive is not None:
                old_archive.close()

    @staticmethod
    def _cleanup_stale_temp_packs(pack_path: Path) -> None:
        for stale in pack_path.parent.glob(f"{pack_path.name}.tmp-*"):
            try:
                stale.unlink()
            except OSError:
                continue


class MovieAssetPackBackfillService:
    """把存量影片图片回填为包（手动任务）。"""

    TASK_KEY = "movie_asset_pack_backfill"

    @staticmethod
    def _candidate_movie_numbers() -> list[str]:
        with_cover_or_thin = {
            row.movie_number
            for row in Movie.select(Movie.movie_number).where(
                Movie.cover_image.is_null(False) | Movie.thin_cover_image.is_null(False)
            )
        }
        with_plots = {
            row[0]
            for row in (
                MoviePlotImage.select(Movie.movie_number)
                .join(Movie)
                .distinct()
                .tuples()
            )
        }
        return sorted(with_cover_or_thin | with_plots)

    @classmethod
    def _process_movie(cls, movie_number: str, stats: dict[str, Any]) -> None:
        movie_dir = movie_asset_relative_dir(normalize_asset_dir_name(movie_number))
        image_root = media_image_root_path()
        scope_dir = image_root / movie_dir
        pack_path = scope_dir / MOVIE_ASSETS_PACK_NAME
        origins = MovieAssetPackService.live_origins(movie_dir)
        if not origins:
            return

        had_pack = pack_path.is_file()
        loose_files = [p for p in _loose_asset_files(scope_dir, pack_path) if p.is_file()]
        if had_pack and not loose_files:
            stats["already_packed_movies"] += 1
            return

        if not had_pack:
            missing = [
                origin for origin in origins if not (image_root / origin).is_file()
            ]
            if missing:
                logger.warning(
                    "Movie asset legacy file missing movie_number={} missing={}",
                    movie_number,
                    len(missing),
                )
                stats["skipped_missing_files"] += 1
                return

        try:
            MovieAssetPackService.rebuild_movie_asset_pack(movie_dir)
        except Exception as exc:
            stats["failed_movies"] += 1
            logger.warning(
                "Movie asset pack backfill failed movie_number={} detail={}",
                movie_number,
                exc,
            )
            return
        if not pack_path.is_file():
            stats["failed_movies"] += 1
            logger.warning(
                "Movie asset pack backfill produced no pack movie_number={}",
                movie_number,
            )
            return
        stats["cleaned_movies" if had_pack else "packed_movies"] += 1

    @classmethod
    def backfill(cls, *, reporter) -> dict[str, Any]:
        movie_numbers = cls._candidate_movie_numbers()
        stats: dict[str, Any] = {
            "candidate_movies": len(movie_numbers),
            "packed_movies": 0,
            "cleaned_movies": 0,
            "already_packed_movies": 0,
            "skipped_missing_files": 0,
            "failed_movies": 0,
        }
        logger.info(
            "Movie asset pack backfill started candidate_movies={}",
            len(movie_numbers),
        )
        step = max(len(movie_numbers) // 20, 1)

        def emit_progress(completed: int) -> None:
            reporter.emit(
                current=completed,
                total=len(movie_numbers),
                text=translate(
                    "tasks.movie_asset_pack_backfill.progress.running",
                    current=completed,
                    total=len(movie_numbers),
                    packed=stats["packed_movies"],
                    cleaned=stats["cleaned_movies"],
                    skipped=stats["skipped_missing_files"],
                    failed=stats["failed_movies"],
                ),
                summary_patch=stats,
            )

        emit_progress(0)
        for completed, movie_number in enumerate(movie_numbers, start=1):
            if completed == 1 or completed % step == 0:
                logger.info(
                    "Movie asset pack backfill progress completed={}/{} packed={} cleaned={} skipped_missing={} failed={}",
                    completed,
                    len(movie_numbers),
                    stats["packed_movies"],
                    stats["cleaned_movies"],
                    stats["skipped_missing_files"],
                    stats["failed_movies"],
                )
            reporter.emit(
                current=completed - 1,
                total=len(movie_numbers),
                text=translate(
                    "tasks.movie_asset_pack_backfill.progress.processing",
                    current=completed,
                    total=len(movie_numbers),
                    packed=stats["packed_movies"],
                    failed=stats["failed_movies"],
                ),
                summary_patch=stats,
            )
            try:
                cls._process_movie(movie_number, stats)
            except Exception as exc:
                stats["failed_movies"] += 1
                logger.warning(
                    "Movie asset pack backfill failed movie_number={} detail={}",
                    movie_number,
                    exc,
                )
            emit_progress(completed)
        return stats
