"""影片字幕查询、读取与资产写入/登记。"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from loguru import logger

from src.common import build_signed_subtitle_url
from src.common.errors import ApiError
from src.common.media_paths import (
    MOVIE_SUBTITLE_EXTENSIONS,
    allocate_next_movie_subtitle_path,
    movie_subtitle_dir,
)
from src.common.subtitle_paths import ensure_movie_subtitle_path
from src.model import Movie, Subtitle
from src.schema.catalog.subtitles import (
    MovieSubtitleItemResource,
    MovieSubtitleListResource,
    SubtitleAsset,
    SubtitleContent,
    SubtitleImportResult,
    SubtitleImportStatus,
    SubtitleReadError,
)
from src.service.helpers import find_movie_by_number, require_record

MAX_SUBTITLE_CONTENT_BYTES = 10 * 1024 * 1024


def _prepare_movie_subtitle_target_path(
    movie_number: str, *, extension: str = ".srt"
) -> Path:
    normalized_extension = extension.lower()
    if not normalized_extension.startswith(".") or len(normalized_extension) > 16:
        raise ValueError("invalid subtitle extension")
    movie_subtitle_dir(movie_number).mkdir(parents=True, exist_ok=True)
    return allocate_next_movie_subtitle_path(movie_number, extension=normalized_extension)


def _sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class MovieSubtitleService:
    @staticmethod
    def resolve_subtitle_file_path(subtitle_id: int) -> Path:
        subtitle = Subtitle.get_or_none(Subtitle.id == subtitle_id)
        if subtitle is None:
            raise ApiError(404, "subtitle_not_found", "字幕不存在")
        return ensure_movie_subtitle_path(subtitle.movie, subtitle.file_path)

    @staticmethod
    def _require_subtitle_movie(movie_id: int) -> Movie:
        movie = Movie.get_or_none(Movie.id == movie_id)
        if movie is None:
            raise SubtitleReadError("movie_not_found", "影片不存在")
        return movie

    @staticmethod
    def _subtitle_query(movie: Movie):
        return (
            Subtitle.select(Subtitle)
            .where(Subtitle.movie == movie)
            .order_by(Subtitle.created_at.desc(), Subtitle.id.desc())
        )

    @classmethod
    def list_subtitle_assets(cls, movie_id: int) -> tuple[SubtitleAsset, ...]:
        """纯读已登记字幕，跳过失效记录，不扫描、登记或清理文件。"""
        movie = cls._require_subtitle_movie(movie_id)
        items = []
        for subtitle in cls._subtitle_query(movie):
            try:
                path = ensure_movie_subtitle_path(movie, subtitle.file_path)
                info = path.stat()
                if not stat.S_ISREG(info.st_mode):
                    continue
            except (ApiError, OSError, RuntimeError):
                continue
            items.append(
                SubtitleAsset(
                    subtitle_id=subtitle.id,
                    file_name=path.name,
                    format=path.suffix.lower().lstrip("."),
                    size_bytes=info.st_size,
                    created_at=subtitle.created_at,
                )
            )
        return tuple(items)

    @classmethod
    def read_subtitle_content(cls, movie_id: int, subtitle_id: int) -> SubtitleContent:
        movie = cls._require_subtitle_movie(movie_id)
        subtitle = Subtitle.get_or_none(
            (Subtitle.id == subtitle_id) & (Subtitle.movie == movie.id)
        )
        if subtitle is None:
            raise SubtitleReadError("subtitle_not_found", "该影片下不存在此字幕")
        try:
            path = ensure_movie_subtitle_path(movie, subtitle.file_path)
        except (ApiError, RuntimeError):
            raise SubtitleReadError("subtitle_path_invalid", "字幕路径非法") from None
        except OSError:
            raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问") from None
        try:
            if not path.is_file():
                raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问")
            with path.open("rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问")
                if info.st_size > MAX_SUBTITLE_CONTENT_BYTES:
                    raise SubtitleReadError("subtitle_too_large", "字幕文件超过 10 MiB")
                # 文件读取期间可能增长，必须同时限制实际读取量。
                content = file.read(MAX_SUBTITLE_CONTENT_BYTES + 1)
        except OSError:
            raise SubtitleReadError("subtitle_unavailable", "字幕文件不可访问") from None
        if len(content) > MAX_SUBTITLE_CONTENT_BYTES:
            raise SubtitleReadError("subtitle_too_large", "字幕文件超过 10 MiB")
        return SubtitleContent(
            subtitle_id=subtitle.id,
            content=content,
            sha256=hashlib.sha256(content).hexdigest(),
        )

    @classmethod
    def get_movie_subtitles(cls, movie_number: str) -> MovieSubtitleListResource:
        movie = require_record(
            Movie,
            Movie.movie_number == movie_number,
            error_code="movie_not_found",
            error_message="影片不存在",
            error_details={"movie_number": movie_number},
        )
        items: list[MovieSubtitleItemResource] = []
        for subtitle in cls._subtitle_query(movie):
            try:
                absolute_path = ensure_movie_subtitle_path(movie, subtitle.file_path)
            except ApiError:
                continue
            if not absolute_path.is_file():
                continue
            items.append(
                MovieSubtitleItemResource(
                    subtitle_id=subtitle.id,
                    url=build_signed_subtitle_url(subtitle.id),
                    created_at=subtitle.created_at,
                    file_name=absolute_path.name,
                )
            )
        return MovieSubtitleListResource(movie_number=movie.movie_number, items=items)

    @classmethod
    def movie_subtitle_hashes(cls, movie: Movie) -> set[str]:
        """该影片已登记字幕的内容指纹集合。"""
        hashes: set[str] = set()
        for subtitle in Subtitle.select().where(Subtitle.movie == movie):
            try:
                absolute_path = ensure_movie_subtitle_path(movie, subtitle.file_path)
            except Exception as exc:
                logger.warning(
                    "Subtitle path invalid movie_id={} subtitle_id={} detail={}",
                    movie.id,
                    subtitle.id,
                    exc,
                )
                continue
            if absolute_path.is_file():
                hashes.add(_sha256_file(absolute_path))
        return hashes

    @classmethod
    def import_subtitle_content(
        cls,
        movie_number: str,
        content: bytes,
        filename: str,
        language: str | None = None,
    ) -> SubtitleImportResult:
        """按番号写入一段字幕内容（插件下载场景）。"""
        del language  # Subtitle 模型暂无语言列，参数保留供后续版本使用。
        movie = find_movie_by_number(movie_number)
        if movie is None:
            return SubtitleImportResult(
                status=SubtitleImportStatus.MOVIE_NOT_FOUND,
                reason=f"影片不存在: {movie_number}",
            )

        suffix = Path(filename or "").suffix.lower()
        if suffix not in MOVIE_SUBTITLE_EXTENSIONS:
            return SubtitleImportResult(
                status=SubtitleImportStatus.INVALID_FORMAT,
                reason=f"不支持的扩展名: {suffix or '无'}（支持 {', '.join(MOVIE_SUBTITLE_EXTENSIONS)}）",
            )

        content_hash = hashlib.sha256(content).hexdigest()
        if content_hash in cls.movie_subtitle_hashes(movie):
            return SubtitleImportResult(status=SubtitleImportStatus.DUPLICATE)

        target_path = _prepare_movie_subtitle_target_path(
            movie.movie_number, extension=suffix
        )
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
        tmp_path.write_bytes(content)
        os.replace(tmp_path, target_path)
        subtitle = Subtitle.create(movie=movie, file_path=str(target_path))
        return SubtitleImportResult(
            status=SubtitleImportStatus.IMPORTED,
            subtitle_id=subtitle.id,
        )
