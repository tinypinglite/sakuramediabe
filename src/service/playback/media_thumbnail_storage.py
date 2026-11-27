"""缩略图产物落盘、打包校验，以及按文件指纹归档与收养复用。"""

from __future__ import annotations

import os
import uuid
from io import BytesIO
from pathlib import Path, PurePosixPath

from loguru import logger
from PIL import Image as PILImage

from src.common.image_store import read_image_bytes, write_pack
from src.common.media_paths import (
    MEDIA_THUMBNAILS_SUBDIR,
    MOVIE_MEDIA_SUBDIR,
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.common.runtime_time import utc_now_for_db
from src.model import (
    Image,
    Media,
    MediaThumbnail,
    MediaThumbnailArchive,
    get_database,
)
from src.plugins.provider_protocol import ThumbnailArtifact
from src.schema.catalog.actors import ImageResource
from src.schema.playback.media import MediaThumbnailResource


def _initial_index_status(media: Media) -> int:
    # 非 JAV 缩略图直接落 SKIPPED，避免向量索引队列长期滞留 PENDING。
    return (
        MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING
        if media.movie_number
        else MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SKIPPED
    )


class ThumbnailArtifactService:
    @staticmethod
    def thumbnail_directory(media: Media) -> Path:
        namespace = (
            Path(movie_asset_relative_dir(normalize_asset_dir_name(media.movie_number)))
            if media.movie_number
            else Path("videos") / str(media.video_item_id)
        )
        return (
            media_image_root_path()
            / namespace
            / MOVIE_MEDIA_SUBDIR
            / str(media.id)
            / MEDIA_THUMBNAILS_SUBDIR
        )

    @staticmethod
    def thumbnail_pack_file(media: Media) -> Path:
        """缩略图包路径：与 ``thumbnails/`` 目录同级同名 + ``.zip``。"""
        thumbnails_dir = ThumbnailArtifactService.thumbnail_directory(media)
        return thumbnails_dir.with_name(f"{thumbnails_dir.name}.zip")

    @staticmethod
    def _workspace_file(workspace: Path, relative_path: str) -> Path:
        normalized = (relative_path or "").strip().replace("\\", "/")
        if not normalized or normalized.startswith("/"):
            raise ValueError("thumbnail_artifact_path_invalid")
        parts = normalized.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("thumbnail_artifact_path_invalid")
        candidate = (workspace / PurePosixPath(*parts)).resolve()
        try:
            candidate.relative_to(workspace.resolve())
        except ValueError as exc:
            raise ValueError("thumbnail_artifact_path_invalid") from exc
        return candidate

    @classmethod
    def validate_artifact(
        cls,
        workspace: Path,
        artifact: ThumbnailArtifact,
    ) -> Path:
        if artifact.offset_seconds < 0:
            raise ValueError("thumbnail_offset_invalid")
        if not artifact.relative_path.lower().endswith(".webp"):
            raise ValueError("thumbnail_artifact_not_webp")
        source = cls._workspace_file(workspace, artifact.relative_path)
        if not source.is_file() or source.stat().st_size <= 0:
            raise ValueError("thumbnail_artifact_empty")
        try:
            with PILImage.open(source) as image:
                if image.format != "WEBP":
                    raise ValueError("thumbnail_artifact_not_webp")
                image.verify()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("thumbnail_artifact_invalid") from exc
        return source

    @staticmethod
    def _cleanup_stale_temp_packs(pack_path: Path) -> None:
        # 历史崩溃可能留下未替换的临时包，重写前顺手清掉，避免长期堆积。
        for stale in pack_path.parent.glob(f"{pack_path.name}.tmp-*"):
            try:
                stale.unlink()
            except OSError:
                continue

    @classmethod
    def persist(
        cls,
        media: Media,
        artifacts: list[tuple[ThumbnailArtifact, Path]],
    ) -> int:
        if not artifacts:
            return 0

        target_dir = cls.thumbnail_directory(media)
        pack_path = cls.thumbnail_pack_file(media)
        tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid.uuid4().hex}")
        backup_path = pack_path.with_name(f"{pack_path.name}.bak")
        image_root = media_image_root_path()
        initial_index_status = _initial_index_status(media)
        cls._cleanup_stale_temp_packs(pack_path)
        try:
            write_pack(
                tmp_path,
                [
                    (f"{artifact.offset_seconds}.webp", source)
                    for artifact, source in sorted(
                        artifacts, key=lambda item: item[0].offset_seconds
                    )
                ],
            )
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        # 先原子替换包再提交数据库；提交失败时恢复旧包。
        had_pack = pack_path.exists()
        try:
            if had_pack:
                os.replace(pack_path, backup_path)
            os.replace(tmp_path, pack_path)
        except Exception:
            if had_pack and not pack_path.exists() and backup_path.exists():
                os.replace(backup_path, pack_path)
            tmp_path.unlink(missing_ok=True)
            raise

        try:
            with get_database().atomic():
                for artifact, _source in artifacts:
                    relative_path = (
                        target_dir / f"{artifact.offset_seconds}.webp"
                    ).relative_to(image_root).as_posix()
                    # 复用已存在的同 origin Image 行：迁移/清理容错可能残留共享引用，
                    # 若直接 create 会撞唯一约束使重生成永久失败。
                    image, _created = Image.get_or_create(origin=relative_path)
                    MediaThumbnail.create(
                        media=media,
                        image=image,
                        offset=artifact.offset_seconds,
                        image_search_index_status=initial_index_status,
                    )
        except Exception:
            if had_pack and backup_path.exists():
                os.replace(backup_path, pack_path)
            else:
                pack_path.unlink(missing_ok=True)
            raise

        if backup_path.exists():
            try:
                backup_path.unlink()
            except OSError as exc:
                logger.warning(
                    "Remove thumbnail pack backup failed path={} detail={}",
                    backup_path,
                    exc,
                )
        return len(artifacts)

    @staticmethod
    def read_dimensions(image_origin: str) -> tuple[int | None, int | None]:
        with PILImage.open(BytesIO(read_image_bytes(image_origin))) as image:
            return image.size

    @classmethod
    def list_media_thumbnails(cls, media_id: int) -> list[MediaThumbnailResource]:
        thumbnails = list(
            MediaThumbnail.select(MediaThumbnail, Image)
            .join(Image)
            .where(MediaThumbnail.media == media_id)
            .order_by(MediaThumbnail.offset.asc(), MediaThumbnail.id.asc())
        )
        width, height = None, None
        if thumbnails:
            try:
                width, height = cls.read_dimensions(thumbnails[0].image.origin)
            except Exception as exc:
                logger.warning(
                    "Resolve media thumbnail dimensions failed media_id={} detail={}",
                    media_id,
                    exc,
                )
        return [
            MediaThumbnailResource(
                thumbnail_id=thumbnail.id,
                media_id=thumbnail.media_id,
                offset_seconds=thumbnail.offset,
                image=ImageResource.from_attributes_model(thumbnail.image),
                width=width,
                height=height,
            )
            for thumbnail in thumbnails
        ]


class ThumbnailAdoptionService:
    """按文件指纹保存和复用缩略图，避免同内容文件反复远端抽帧。"""

    @staticmethod
    def _image_readable(image_id: int) -> bool:
        image = Image.get_or_none(Image.id == image_id)
        if image is None or not image.origin:
            return False
        try:
            read_image_bytes(image.origin)
        except Exception as exc:
            logger.warning(
                "Adoptable thumbnail image unreadable image_id={} origin={} detail={}",
                image_id,
                image.origin,
                exc,
            )
            return False
        return True

    @classmethod
    def archive_media_thumbnails(cls, media: Media) -> int:
        """把待删 Media 的缩略图写进归档；返回新增归档条数。"""
        if not media.file_hash:
            return 0
        entries = list(
            MediaThumbnail.select(MediaThumbnail.offset, MediaThumbnail.image_id)
            .where(MediaThumbnail.media == media.id)
            .tuples()
        )
        if not entries:
            return 0

        now = utc_now_for_db()
        rows = [
            {
                MediaThumbnailArchive.file_hash: media.file_hash,
                MediaThumbnailArchive.offset: int(offset),
                MediaThumbnailArchive.image: image_id,
                MediaThumbnailArchive.created_at: now,
                MediaThumbnailArchive.updated_at: now,
            }
            for offset, image_id in entries
        ]
        query = (
            MediaThumbnailArchive.insert_many(rows)
            .on_conflict_ignore()
            .returning(MediaThumbnailArchive.id)
        )
        return sum(1 for _ in query.execute())

    @classmethod
    def adopt_for_media(cls, media: Media) -> int:
        """为缺缩略图的 Media 复用同 hash 已有产物；成功返回收养条数。"""
        if not media.file_hash or media.thumbnail_adoption_blocked:
            return 0
        if (
            MediaThumbnail.select(MediaThumbnail.id)
            .where(MediaThumbnail.media == media.id)
            .exists()
        ):
            return 0
        entries = cls._live_sibling_entries(media) or cls._archived_entries(media)
        if not entries:
            return 0

        index_status = _initial_index_status(media)
        with get_database().atomic():
            for offset, image_id in entries:
                MediaThumbnail.create(
                    media=media,
                    image=image_id,
                    offset=offset,
                    image_search_index_status=index_status,
                )
            Media.update(
                **Media.thumbnail_reset_values(
                    Media.THUMBNAIL_STATE_SUCCEEDED,
                    updated_at=utc_now_for_db(),
                )
            ).where(Media.id == media.id).execute()
        media.thumbnail_generation_state = Media.THUMBNAIL_STATE_SUCCEEDED
        logger.info(
            "Media thumbnails adopted media_id={} file_hash={} count={}",
            media.id,
            media.file_hash,
            len(entries),
        )
        return len(entries)

    @classmethod
    def _live_sibling_entries(cls, media: Media) -> list[tuple[int, int]]:
        """优先复用存活副本的缩略图；同归属的兄弟排在前面。"""
        sibling_rows = list(
            Media.select(Media.id, Media.movie_number, Media.video_item_id)
            .where(
                Media.id != media.id,
                Media.file_hash == media.file_hash,
                Media.id.in_(MediaThumbnail.select(MediaThumbnail.media)),
            )
            .order_by(Media.valid.desc(), Media.updated_at.desc(), Media.id.desc())
            .tuples()
        )
        same_owner: list[int] = []
        others: list[int] = []
        for sibling_id, movie_number, video_item_id in sibling_rows:
            if (
                movie_number == media.movie_number
                and video_item_id == media.video_item_id
            ):
                same_owner.append(int(sibling_id))
            else:
                others.append(int(sibling_id))
        for sibling_id in (*same_owner, *others):
            entries = cls._thumbnail_entries(sibling_id)
            if entries and cls._image_readable(entries[0][1]):
                return entries
        return []

    @classmethod
    def _archived_entries(cls, media: Media) -> list[tuple[int, int]]:
        entries = [
            (int(offset), int(image_id))
            for offset, image_id in (
                MediaThumbnailArchive.select(
                    MediaThumbnailArchive.offset,
                    MediaThumbnailArchive.image_id,
                )
                .where(MediaThumbnailArchive.file_hash == media.file_hash)
                .order_by(MediaThumbnailArchive.offset.asc())
                .tuples()
            )
        ]
        if not entries or not cls._image_readable(entries[0][1]):
            return []
        return entries

    @staticmethod
    def _thumbnail_entries(media_id: int) -> list[tuple[int, int]]:
        return [
            (int(offset), int(image_id))
            for offset, image_id in (
                MediaThumbnail.select(MediaThumbnail.offset, MediaThumbnail.image_id)
                .where(MediaThumbnail.media == media_id)
                .order_by(MediaThumbnail.offset.asc())
                .tuples()
            )
        ]


__all__ = ["ThumbnailAdoptionService", "ThumbnailArtifactService"]
