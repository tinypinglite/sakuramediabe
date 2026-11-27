"""影片图片准备、封面切割、显式替换与薄封面维护。"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import httpx
from loguru import logger
from peewee import EXCLUDED
from PIL import Image as PillowImage
from PIL import UnidentifiedImageError

from src.common.errors import ImageDownloadError
from src.common.image_store import read_image_bytes
from src.common.media_paths import (
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.common.runtime_time import utc_now_for_db
from src.model import Image, Movie, MoviePlotImage, get_database
from src.plugins.image_delivery import resolve_plugin_image_path
from src.service.catalog.image_cleanup_service import ImageCleanupService
from src.service.catalog.image_pack_service import MovieAssetPackService
from src.service.catalog.ownership_gateway import MovieOwnershipGateway
from src.service.helpers import backoff_delay

GFRIENDS_JSDELIVR_OWNER = "xinxin8816"
GFRIENDS_JSDELIVR_REPO = "gfriends"
GFRIENDS_RAW_HOST = "raw.githubusercontent.com"

# 这些番号的封面都是单张横图（FC2 / HEYZO / 欧美流媒体日期命名 / 素人纯数字编号），
# 不存在实体盘双页合订结构；按"合订封面书脊"裁出的右半只是普通切片，禁止生成薄封面。
THIN_COVER_SKIP_NUMBER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^FC2-", re.IGNORECASE),
    re.compile(r"^HEYZO-", re.IGNORECASE),
    re.compile(r"^[a-z][a-z0-9]*\.\d{2,4}\.\d{2}\.\d{2}", re.IGNORECASE),
    re.compile(r"^\d+[-_]\d+"),
)

# 只放宿主图片入口确实能解码的格式：HEIC/HEIF 依赖 pillow-heif 注册（图片入口未注册）。
_EXTENSION_FORMATS: dict[str, frozenset[str]] = {
    ".jpg": frozenset({"JPEG", "MPO"}),
    ".jpeg": frozenset({"JPEG", "MPO"}),
    ".png": frozenset({"PNG"}),
    ".webp": frozenset({"WEBP"}),
    ".gif": frozenset({"GIF"}),
    ".avif": frozenset({"AVIF"}),
}


class _ImageWriteConflict(Exception):
    """owner 或 revision 不匹配，事务整体回滚。"""


def should_skip_thin_cover_crop(movie_number: str) -> bool:
    number = (movie_number or "").strip()
    return any(pattern.match(number) for pattern in THIN_COVER_SKIP_NUMBER_PATTERNS)


def _movie_asset_dir(movie_number: str):
    """影片图片目录（相对图片根），封面/剧照/薄封面与资产包同层。"""
    return movie_asset_relative_dir(normalize_asset_dir_name(movie_number))


@dataclass
class ImagePersistTask:
    image_type: str
    image_url: str
    relative_path: str
    absolute_path: Path
    plot_index: int | None = None


@dataclass
class PreparedImageFile:
    image_task: ImagePersistTask
    temp_path: Path
    temp_root: Path


@dataclass
class ThinCoverResolution:
    generated_task: ImagePersistTask | None = None
    generated_prepared_file: PreparedImageFile | None = None
    selected_plot_index: int | None = None


class MovieImageService:
    """影片图片落盘、封面切割、GFriends 头像下载与 Image 记录持久化。"""

    IMAGE_DOWNLOAD_MAX_RETRIES = 6
    IMAGE_DOWNLOAD_TIMEOUT_SECONDS = 30

    def __init__(self, image_downloader: Callable[[str, Path], None] | None = None):
        self._http_client: httpx.Client | None = None
        self.image_downloader = image_downloader or self._download_image

    @property
    def http_client(self) -> httpx.Client:
        """懒建 HTTP 客户端：纯本地图片流程不打开连接池，需要下载时再初始化。"""
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=self.IMAGE_DOWNLOAD_TIMEOUT_SECONDS
            )
        return self._http_client

    @http_client.setter
    def http_client(self, client: httpx.Client | None) -> None:
        self._http_client = client

    def close(self) -> None:
        if self._http_client is not None:
            self._http_client.close()
            self._http_client = None

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

    @staticmethod
    def _normalize_image_extension(raw_extension: str | None) -> str:
        normalized_extension = (raw_extension or "").strip().lower()
        if not normalized_extension:
            return ".jpg"
        if not normalized_extension.startswith("."):
            normalized_extension = f".{normalized_extension}"
        if len(normalized_extension) > 8:
            return ".jpg"
        return normalized_extension

    @staticmethod
    def _sobel_column_gradient(gray):
        """按列汇总横向 Sobel 梯度；等价于 cv2.Sobel(..., 1, 0, ksize=3)。"""
        import numpy as np

        padded = np.pad(gray, 1, mode="reflect")
        sobel = (
            padded[:-2, 2:]
            + 2 * padded[1:-1, 2:]
            + padded[2:, 2:]
            - padded[:-2, :-2]
            - 2 * padded[1:-1, :-2]
            - padded[2:, :-2]
        )
        return np.sum(np.abs(sobel), axis=0)

    @classmethod
    def _detect_split_points(cls, image, center_range: int = 100) -> tuple[int, int]:
        import numpy as np

        width, height = image.size
        center_x = width // 2
        column_gradient = cls._sobel_column_gradient(
            np.asarray(image.convert("L"), dtype=np.float64)
        )
        max_gradient = float(column_gradient.max()) if column_gradient.size else 0.0
        if max_gradient <= 0:
            return -1, -1
        column_gradient /= max_gradient
        left_range = range(max(0, center_x - center_range), center_x)
        right_range = range(center_x, min(width, center_x + center_range))
        try:
            left_point = max(left_range, key=lambda index: column_gradient[index])
            right_point = max(right_range, key=lambda index: column_gradient[index])
        except ValueError:
            return -1, -1
        left_distance = abs(center_x - left_point)
        right_distance = abs(right_point - center_x)
        if abs(left_distance - right_distance) < 10 or abs(right_distance - 20) < 10:
            return left_point, right_point
        crop_aspect_ratio = (width - right_point) / height if height > 0 else 0
        right_edge_strength = float(column_gradient[right_point])
        wide_spine_matched = (
            12 <= right_distance <= center_range
            and 0.45 <= crop_aspect_ratio <= 0.85
            and right_edge_strength >= 0.35
        )
        narrow_spine_matched = (
            4 <= right_distance <= 11
            and 0.55 <= crop_aspect_ratio <= 0.80
            and right_edge_strength >= 0.50
        )
        center_split_matched = (
            right_distance == 0
            and 0.55 <= crop_aspect_ratio <= 0.80
            and right_edge_strength >= 0.50
        )
        if not (wide_spine_matched or narrow_spine_matched or center_split_matched):
            return -1, -1
        return left_point, right_point

    @classmethod
    def _split_image(
        cls, image_bytes: bytes, output_image_path: Path, center_range: int = 100
    ) -> bool:
        try:
            with PillowImage.open(BytesIO(image_bytes)) as source:
                image = source.convert("RGB")
        except (UnidentifiedImageError, OSError):
            logger.warning(
                "Thin cover split skipped because cover image cannot be decoded output={}",
                str(output_image_path),
            )
            return False
        try:
            left_point, right_point = cls._detect_split_points(
                image, center_range=center_range
            )
        except Exception as exc:
            logger.warning(
                "Thin cover split point detection failed output={} detail={}",
                str(output_image_path),
                exc,
            )
            return False
        if left_point == -1 and right_point == -1:
            logger.info("Thin cover split points not found output={}", str(output_image_path))
            return False
        output_image_path.parent.mkdir(parents=True, exist_ok=True)
        width, height = image.size
        cropped = image.crop((right_point, 0, width, height))
        save_kwargs = (
            {"quality": 95}
            if output_image_path.suffix.lower() in {".jpg", ".jpeg", ".webp"}
            else {}
        )
        try:
            cropped.save(output_image_path, **save_kwargs)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Thin cover split failed to write output={} detail={}",
                str(output_image_path),
                exc,
            )
            return False
        return True

    @staticmethod
    def _is_portrait_image(image_bytes: bytes) -> bool:
        try:
            with PillowImage.open(BytesIO(image_bytes)) as image:
                width, height = image.size
                return width > 0 and height > width
        except (UnidentifiedImageError, OSError) as exc:
            logger.warning("Thin cover portrait check failed detail={}", exc)
            return False

    def _build_generated_thin_cover_task(
        self, movie_number: str, extension: str, *, token: str | None = None
    ) -> ImagePersistTask:
        normalized_extension = self._normalize_image_extension(extension)
        suffix = f"-{token}" if token else ""
        relative_path = (
            _movie_asset_dir(movie_number) / f"thin-cover{suffix}{normalized_extension}"
        ).as_posix()
        return ImagePersistTask(
            image_type="thin_cover",
            image_url="",
            relative_path=relative_path,
            absolute_path=media_image_root_path() / relative_path,
        )

    def _select_portrait_plot_index(self, plot_items: list[tuple[int, bytes]]) -> int | None:
        # 业务约定只允许前两张剧情图参与竖封面回退。
        for plot_index, plot_bytes in plot_items[:2]:
            if self._is_portrait_image(plot_bytes):
                return plot_index
        return None

    def resolve_thin_cover_from_prepared_images(
        self,
        movie_number: str,
        cover_task: ImagePersistTask | None,
        plot_tasks: list[ImagePersistTask],
        prepared_files: list[PreparedImageFile],
    ) -> ThinCoverResolution:
        prepared_by_relative_path = {
            item.image_task.relative_path: item for item in prepared_files
        }
        if cover_task is not None and not should_skip_thin_cover_crop(movie_number):
            prepared_cover = prepared_by_relative_path.get(cover_task.relative_path)
            if prepared_cover is not None:
                thin_task = self._build_generated_thin_cover_task(
                    movie_number, Path(cover_task.relative_path).suffix
                )
                temp_path = prepared_cover.temp_root / thin_task.relative_path
                if self._split_image(prepared_cover.temp_path.read_bytes(), temp_path):
                    return ThinCoverResolution(
                        generated_task=thin_task,
                        generated_prepared_file=PreparedImageFile(
                            image_task=thin_task,
                            temp_path=temp_path,
                            temp_root=prepared_cover.temp_root,
                        ),
                    )
                temp_path.unlink(missing_ok=True)
        selected_plot_index = self._select_portrait_plot_index(
            [
                (
                    int(plot_task.plot_index),
                    prepared_by_relative_path[plot_task.relative_path].temp_path.read_bytes(),
                )
                for plot_task in plot_tasks
                if plot_task.plot_index is not None
                and plot_task.relative_path in prepared_by_relative_path
            ]
        )
        return ThinCoverResolution(selected_plot_index=selected_plot_index)

    def resolve_thin_cover_from_existing_movie(
        self,
        movie: Movie,
        plot_links: list[MoviePlotImage],
        *,
        token: str | None = None,
    ) -> ThinCoverResolution:
        cover_image = movie.cover_image
        if cover_image is not None and not should_skip_thin_cover_crop(movie.movie_number):
            try:
                cover_bytes = read_image_bytes(cover_image.origin)
            except FileNotFoundError:
                cover_bytes = None
            if cover_bytes is not None:
                thin_task = self._build_generated_thin_cover_task(
                    movie.movie_number, Path(cover_image.origin).suffix, token=token
                )
                if self._split_image(cover_bytes, thin_task.absolute_path):
                    return ThinCoverResolution(generated_task=thin_task)
                thin_task.absolute_path.unlink(missing_ok=True)
        return self.resolve_thin_cover_from_plot_images(plot_links)

    def resolve_thin_cover_from_plot_images(
        self, plot_links: list[MoviePlotImage]
    ) -> ThinCoverResolution:
        plot_items: list[tuple[int, bytes]] = []
        for plot_index, plot_link in enumerate(plot_links):
            try:
                plot_items.append((plot_index, read_image_bytes(plot_link.image.origin)))
            except FileNotFoundError:
                continue
        return ThinCoverResolution(
            selected_plot_index=self._select_portrait_plot_index(plot_items)
        )

    def resolve_persisted_thin_cover_image(
        self,
        resolution: ThinCoverResolution,
        plot_images_by_index: dict[int, Image],
    ) -> Image | None:
        if resolution.generated_task is not None:
            return self.persist_prepared_image(resolution.generated_task)
        if resolution.selected_plot_index is not None:
            return plot_images_by_index.get(resolution.selected_plot_index)
        return None

    def _build_movie_image_tasks(
        self, movie_number: str, cover_image_url: str | None, plot_urls: list[str]
    ) -> tuple[ImagePersistTask | None, list[ImagePersistTask]]:
        cover_task = self._build_image_task(
            owner_type="movie_cover",
            owner_key=movie_number,
            image_url=cover_image_url,
        )
        plot_tasks: list[ImagePersistTask] = []
        for image_index, plot_url in enumerate(plot_urls):
            image_task = self._build_image_task(
                owner_type="movie_plot",
                owner_key=movie_number,
                image_url=plot_url,
                plot_index=image_index,
            )
            if image_task is not None:
                plot_tasks.append(image_task)
        return cover_task, plot_tasks

    def _build_image_task(
        self,
        owner_type: str,
        owner_key: str,
        image_url: str | None,
        plot_index: int | None = None,
    ) -> ImagePersistTask | None:
        if not image_url:
            return None

        safe_owner_key = normalize_asset_dir_name(owner_key)
        extension = self._normalize_image_extension(
            self._source_image_extension(image_url)
        )

        if owner_type == "actor":
            relative_path = (Path("actors") / f"{safe_owner_key}{extension}").as_posix()
            image_type = "actor"
        elif owner_type == "movie_cover":
            relative_path = (
                movie_asset_relative_dir(safe_owner_key) / f"cover{extension}"
            ).as_posix()
            image_type = "cover"
        elif owner_type == "movie_plot":
            if plot_index is None:
                raise ValueError("plot_index is required for movie plot images")
            relative_path = (
                movie_asset_relative_dir(safe_owner_key) / f"plot-{plot_index}{extension}"
            ).as_posix()
            image_type = "plot"
        else:
            raise ValueError(f"unsupported owner_type: {owner_type}")

        return ImagePersistTask(
            image_type=image_type,
            image_url=image_url,
            relative_path=relative_path,
            absolute_path=media_image_root_path() / relative_path,
            plot_index=plot_index,
        )

    @staticmethod
    def _source_image_extension(image_url: str) -> str:
        if "://" not in image_url:
            return Path(image_url).suffix
        return Path(urlparse(image_url).path).suffix

    def finalize_prepared_image_files(self, prepared_files: list[PreparedImageFile]) -> None:
        for prepared_file in prepared_files:
            final_path = prepared_file.image_task.absolute_path
            final_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(prepared_file.temp_path, final_path)
        for temp_root in {prepared_file.temp_root for prepared_file in prepared_files}:
            shutil.rmtree(temp_root, ignore_errors=True)

    @contextmanager
    def prepare_metadata_images(
        self,
        movie_number: str,
        cover: str | None,
        plots: Sequence[str],
        *,
        generate_thin_cover: bool = True,
    ):
        """将插件交付的本地封面/剧照带随机 token 独立落盘；未落库时自动回收。"""
        cover_task, plot_tasks = self._build_movie_image_tasks(
            movie_number, cover, list(dict.fromkeys(plots))
        )
        tasks: list[ImagePersistTask] = []
        seen_paths: set[str] = set()
        for task in [cover_task, *plot_tasks]:
            if task is not None and task.relative_path not in seen_paths:
                seen_paths.add(task.relative_path)
                tasks.append(task)

        root = media_image_root_path()
        root.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="metadata-", dir=root))
        prepared: list[PreparedImageFile] = []
        final_paths: list[str] = []
        try:
            for task in tasks:
                path = temp_root / task.relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(task.image_url, path)
                with PillowImage.open(path) as image:
                    image.load()
                prepared.append(PreparedImageFile(task, path, temp_root))
            if generate_thin_cover:
                thin = self.resolve_thin_cover_from_prepared_images(
                    movie_number, cover_task, plot_tasks, prepared
                )
                if thin.generated_prepared_file is not None:
                    prepared.append(thin.generated_prepared_file)
            else:
                thin = ThinCoverResolution()
            token = uuid4().hex
            for item in prepared:
                path = Path(item.image_task.relative_path)
                relative = path.with_name(f"{path.stem}-{token}{path.suffix}")
                item.image_task.relative_path = relative.as_posix()
                item.image_task.absolute_path = root / relative
                final_paths.append(relative.as_posix())
            self.finalize_prepared_image_files(prepared)
            yield cover_task, plot_tasks, thin
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
            if final_paths:
                try:
                    used = {
                        item.origin
                        for item in Image.select(Image.origin).where(
                            Image.origin.in_(final_paths)
                        )
                    }
                    ImageCleanupService.delete_obsolete_image_files(
                        set(final_paths) - used
                    )
                except Exception as exc:
                    logger.warning("元数据未引用图片清理失败 detail={}", exc)

    def persist_image(
        self,
        owner_type: str,
        owner_key: str,
        image_url: str | None,
        plot_index: int | None = None,
    ) -> Image | None:
        """为单张远端图片（GFriends 头像）执行下载并 upsert 图片记录。"""
        image_task = self._build_image_task(
            owner_type=owner_type,
            owner_key=owner_key,
            image_url=image_url,
            plot_index=plot_index,
        )
        if image_task is None:
            return None
        image_task.absolute_path.parent.mkdir(parents=True, exist_ok=True)
        if not image_task.absolute_path.exists():
            self.image_downloader(image_task.image_url, image_task.absolute_path)
        return self.persist_prepared_image(image_task)

    def persist_prepared_image(self, image_task: ImagePersistTask | None) -> Image | None:
        if image_task is None:
            return None
        if not image_task.absolute_path.exists():
            logger.warning(
                "Persist image skipped because local file is missing image_type={} url={} target={}",
                image_task.image_type,
                image_task.image_url,
                str(image_task.absolute_path),
            )
            return None
        return self._upsert_image_records([image_task.relative_path])[
            image_task.relative_path
        ]

    def persist_prepared_images(
        self, image_tasks: Iterable[ImagePersistTask | None]
    ) -> dict[str, Image]:
        persistable_paths: list[str] = []
        for image_task in image_tasks:
            if image_task is None:
                continue
            if not image_task.absolute_path.exists():
                logger.warning(
                    "Persist image skipped because local file is missing image_type={} url={} target={}",
                    image_task.image_type,
                    image_task.image_url,
                    str(image_task.absolute_path),
                )
                continue
            persistable_paths.append(image_task.relative_path)
        return self._upsert_image_records(persistable_paths)

    @staticmethod
    def _upsert_image_records(relative_paths: Sequence[str]) -> dict[str, Image]:
        """单条 INSERT ... ON CONFLICT DO UPDATE ... RETURNING 批量落库 Image。"""
        unique_paths = list(dict.fromkeys(path for path in relative_paths if path))
        if not unique_paths:
            return {}

        now = utc_now_for_db()
        rows = [
            {Image.origin: path, Image.created_at: now, Image.updated_at: now}
            for path in unique_paths
        ]
        query = (
            Image.insert_many(rows)
            .on_conflict(
                conflict_target=[Image.origin],
                update={Image.updated_at: EXCLUDED.updated_at},
            )
            .returning(Image)
        )
        return {image.origin: image for image in query.execute()}

    def _download_image(self, image_url: str, target_path: Path) -> None:
        """下载单张远端图片（含 GFriends jsDelivr → GitHub raw 403 回退）并校验解码。"""
        if target_path.exists():
            try:
                with PillowImage.open(target_path) as image:
                    image.load()
                return
            except Exception as exc:
                logger.warning(
                    "Existing image is invalid; downloading again path={} detail={}",
                    str(target_path),
                    exc,
                )
                target_path.unlink(missing_ok=True)

        fallback_url = self._gfriends_raw_fallback_url(image_url)
        fallback_attempted = False
        last_error: Exception | None = None
        for attempt in range(1, self.IMAGE_DOWNLOAD_MAX_RETRIES + 1):
            try:
                response = self.http_client.request("GET", image_url)
                if (
                    response.status_code == 403
                    and fallback_url
                    and not fallback_attempted
                ):
                    fallback_attempted = True
                    logger.warning(
                        "Import image download got 403; retrying once via GitHub raw url={} fallback={}",
                        image_url,
                        fallback_url,
                    )
                    try:
                        fallback_response = self.http_client.request("GET", fallback_url)
                        if fallback_response.status_code != 200:
                            raise ImageDownloadError(
                                f"fallback_unexpected_status_code:{fallback_response.status_code}"
                            )
                        self._validate_image_bytes(fallback_response.content)
                        target_path.write_bytes(fallback_response.content)
                        return
                    except (httpx.HTTPError, ImageDownloadError) as fallback_exc:
                        last_error = fallback_exc
                        logger.warning(
                            "Import image fallback failed url={} target={} detail={}",
                            fallback_url,
                            str(target_path),
                            fallback_exc,
                        )
                        break
                if response.status_code != 200:
                    raise ImageDownloadError(
                        f"unexpected_status_code:{response.status_code}"
                    )
                self._validate_image_bytes(response.content)
                target_path.write_bytes(response.content)
                return
            except (httpx.HTTPError, ImageDownloadError) as exc:
                last_error = exc
                logger.warning(
                    "Import image download failed url={} target={} attempt={}/{} detail={}",
                    image_url,
                    str(target_path),
                    attempt,
                    self.IMAGE_DOWNLOAD_MAX_RETRIES,
                    exc,
                )
                if attempt < self.IMAGE_DOWNLOAD_MAX_RETRIES:
                    time.sleep(backoff_delay(attempt, step=0.3, cap=1.0))

        raise ImageDownloadError(f"download_failed:{image_url}:{last_error}")

    @staticmethod
    def _gfriends_raw_fallback_url(image_url: str) -> str | None:
        """把 GFriends 的 jsDelivr 图片地址映射到同路径的 GitHub raw 地址。"""
        parsed = urlparse(image_url)
        if parsed.scheme != "https" or parsed.hostname != "cdn.jsdelivr.net":
            return None
        path_parts = parsed.path.split("/")
        if (
            len(path_parts) < 5
            or path_parts[1] != "gh"
            or path_parts[2] != GFRIENDS_JSDELIVR_OWNER
            or (
                path_parts[3] != GFRIENDS_JSDELIVR_REPO
                and not path_parts[3].startswith(f"{GFRIENDS_JSDELIVR_REPO}@")
            )
        ):
            return None
        repo_segment = path_parts[3]
        ref = repo_segment.split("@", 1)[1] if "@" in repo_segment else "HEAD"
        if not ref:
            return None
        relative_path = "/".join(path_parts[4:])
        return urlunparse(
            (
                "https",
                GFRIENDS_RAW_HOST,
                f"/{GFRIENDS_JSDELIVR_OWNER}/{GFRIENDS_JSDELIVR_REPO}/{ref}/{relative_path}",
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )

    @staticmethod
    def _validate_image_bytes(content: bytes) -> None:
        try:
            with PillowImage.open(BytesIO(content)) as image:
                image.load()
        except Exception as exc:
            raise ImageDownloadError(f"invalid_image:{exc}") from exc


def delete_plot_image_vectors(plot_image_ids: list[int]) -> None:
    """删除被替换剧照的图搜向量；未启用图搜或删除失败只告警，不影响主流程。"""
    if not plot_image_ids:
        return
    try:
        from src.config.optional_services import image_search_enabled
        from src.service.discovery.qdrant_plot_image_store import (
            get_qdrant_plot_image_store,
        )

        if image_search_enabled():
            get_qdrant_plot_image_store().delete_by_plot_image_ids(plot_image_ids)
    except Exception as exc:
        logger.warning(
            "Delete plot image vectors failed count={} detail={}",
            len(plot_image_ids),
            exc,
        )


def apply_thin_cover_resolution(
    image_service: MovieImageService,
    movie: Movie,
    old_thin_cover_image: Image | None,
    resolution: ThinCoverResolution,
    plot_images_by_index: dict[int, Image],
) -> set[str]:
    """持久化薄封面解析结果并回写 Movie 引用；返回待清理的旧图路径。"""
    new_thin_cover_image = image_service.resolve_persisted_thin_cover_image(
        resolution, plot_images_by_index
    )
    movie.thin_cover_image = new_thin_cover_image
    movie.save(only=[Movie.thin_cover_image])
    if old_thin_cover_image is None:
        return set()
    if (
        new_thin_cover_image is not None
        and old_thin_cover_image.id == new_thin_cover_image.id
    ):
        return set()
    return ImageCleanupService.delete_image_record_if_unused(old_thin_cover_image)


def refresh_movie_thin_cover(
    movie_id: int,
    image_service: MovieImageService,
    *,
    token: str | None = None,
    rebuild_asset_pack: bool = True,
) -> bool:
    """基于已落盘封面/剧照重算薄封面并清理旧图；返回重算后是否存在薄封面。"""
    obsolete_paths: set[str] = set()
    with get_database().atomic():
        movie = Movie.select().where(Movie.id == movie_id).for_update().get()
        old_thin_cover_image = movie.thin_cover_image
        plot_links = list(
            MoviePlotImage.select(MoviePlotImage, Image)
            .join(Image)
            .where(MoviePlotImage.movie == movie)
            .order_by(MoviePlotImage.id)
        )
        resolution = image_service.resolve_thin_cover_from_existing_movie(
            movie, plot_links, token=token
        )
        if (
            resolution.generated_task is None
            and resolution.selected_plot_index is None
            and old_thin_cover_image is None
        ):
            return False
        obsolete_paths.update(
            apply_thin_cover_resolution(
                image_service,
                movie,
                old_thin_cover_image,
                resolution,
                {index: link.image for index, link in enumerate(plot_links)},
            )
        )
        movie_number = movie.movie_number
    ImageCleanupService.delete_obsolete_image_files(obsolete_paths)
    if rebuild_asset_pack:
        MovieAssetPackService.rebuild_movie_asset_pack(_movie_asset_dir(movie_number))
    return Movie.get_by_id(movie_id).thin_cover_image_id is not None


class MovieImageWriteService:
    """插件显式写封面/剧照的唯一入口；图片路径必须来自插件自己的 data/ 目录。"""

    def __init__(self, image_service: MovieImageService | None = None):
        self.image_service = image_service or MovieImageService()

    @staticmethod
    def _validated_source_path(plugin_id: str, image_path: str) -> str:
        path = resolve_plugin_image_path(plugin_id, image_path)
        expected_formats = _EXTENSION_FORMATS.get(path.suffix.lower())
        if expected_formats is None:
            raise ValueError(
                "图片扩展名必须是 " + " / ".join(sorted(_EXTENSION_FORMATS))
            )
        try:
            with PillowImage.open(path) as image:
                image.load()
                detected = image.format
        except (OSError, UnidentifiedImageError, PillowImage.DecompressionBombError) as exc:
            raise ValueError("图片文件无法解析") from exc
        if detected not in expected_formats:
            raise ValueError("图片扩展名与实际图片格式不一致")
        return str(path)

    def set_cover(
        self,
        movie_id: int,
        plugin_id: str,
        image_path: str,
        expected_revision: int,
    ) -> bool:
        """用插件交付的图片替换封面并取得 owner；冲突或版本不符返回 False。"""
        movie = Movie.get_or_none(Movie.id == movie_id)
        if movie is None:
            return False
        source_path = self._validated_source_path(plugin_id, image_path)
        obsolete_paths: set[str] = set()
        with self.image_service.prepare_metadata_images(
            movie.movie_number,
            source_path,
            [],
            generate_thin_cover=False,
        ) as (cover_task, _plot_tasks, _thin):
            if cover_task is None:
                return False
            try:
                with get_database().atomic():
                    locked = (
                        Movie.select().where(Movie.id == movie_id).for_update().get()
                    )
                    old_cover = locked.cover_image
                    new_cover = self.image_service.persist_prepared_image(cover_task)
                    if new_cover is None or not MovieOwnershipGateway.replace_cover_image(
                        movie_id, plugin_id, new_cover.id, expected_revision
                    ):
                        raise _ImageWriteConflict()
            except _ImageWriteConflict:
                return False
            if old_cover is not None and old_cover.id != new_cover.id:
                obsolete_paths = ImageCleanupService.delete_image_record_if_unused(
                    old_cover
                )
        ImageCleanupService.delete_obsolete_image_files(obsolete_paths)
        refresh_movie_thin_cover(
            movie_id, self.image_service, token=uuid4().hex, rebuild_asset_pack=False
        )
        MovieAssetPackService.rebuild_movie_asset_pack(
            _movie_asset_dir(movie.movie_number)
        )
        return True

    def set_plot_images(
        self,
        movie_id: int,
        plugin_id: str,
        image_paths: list[str],
        expected_revision: int,
    ) -> bool:
        """整组替换剧照并取得 owner；传空列表表示清空剧照。"""
        if isinstance(image_paths, (str, bytes)) or image_paths is None:
            raise ValueError("image_paths 必须是图片路径序列")
        movie = Movie.get_or_none(Movie.id == movie_id)
        if movie is None:
            return False
        source_paths = [
            self._validated_source_path(plugin_id, path) for path in image_paths
        ]
        if not source_paths:
            return self._replace_plot_images(movie, plugin_id, [], expected_revision)
        with self.image_service.prepare_metadata_images(
            movie.movie_number,
            None,
            source_paths,
            generate_thin_cover=False,
        ) as (_cover_task, plot_tasks, _thin):
            return self._replace_plot_images(
                movie, plugin_id, plot_tasks, expected_revision
            )

    def _replace_plot_images(
        self,
        movie: Movie,
        plugin_id: str,
        plot_tasks,
        expected_revision: int,
    ) -> bool:
        obsolete_images: list[Image] = []
        old_plot_image_ids: list[int] = []
        try:
            with get_database().atomic():
                locked_movie = (
                    Movie.select().where(Movie.id == movie.id).for_update().get()
                )
                if not MovieOwnershipGateway.take_plot_images_ownership(
                    movie.id, plugin_id, expected_revision
                ):
                    raise _ImageWriteConflict()
                old_links = list(
                    MoviePlotImage.select().where(MoviePlotImage.movie == movie.id)
                )
                old_plot_image_ids = [link.id for link in old_links]
                obsolete_images = [link.image for link in old_links]
                MoviePlotImage.delete().where(
                    MoviePlotImage.movie == movie.id
                ).execute()
                persisted = self.image_service.persist_prepared_images(plot_tasks)
                for task in plot_tasks:
                    image = persisted.get(task.relative_path)
                    if image is not None:
                        MoviePlotImage.create(movie=locked_movie, image=image)
        except _ImageWriteConflict:
            return False
        refresh_movie_thin_cover(
            movie.id, self.image_service, token=uuid4().hex, rebuild_asset_pack=False
        )
        obsolete_paths: set[str] = set()
        for image in obsolete_images:
            obsolete_paths.update(
                ImageCleanupService.delete_image_record_if_unused(image)
            )
        ImageCleanupService.delete_obsolete_image_files(obsolete_paths)
        delete_plot_image_vectors(old_plot_image_ids)
        MovieAssetPackService.rebuild_movie_asset_pack(
            _movie_asset_dir(movie.movie_number)
        )
        return True


class MovieThinCoverBackfillService:
    """批量为已有影片补算竖封面图。"""

    def __init__(self, image_service: MovieImageService | None = None):
        self.image_service = image_service or MovieImageService()

    def backfill_missing_thin_cover_images(self) -> dict[str, int]:
        stats = {
            "scanned_movies": 0,
            "updated_movies": 0,
            "skipped_movies": 0,
            "failed_movies": 0,
        }
        query = Movie.select().where(Movie.thin_cover_image.is_null(True)).order_by(
            Movie.id
        )
        for movie in query:
            stats["scanned_movies"] += 1
            try:
                updated = refresh_movie_thin_cover(movie.id, self.image_service)
            except Exception as exc:
                stats["failed_movies"] += 1
                logger.exception(
                    "Movie thin cover backfill failed movie_id={} movie_number={} detail={}",
                    movie.id,
                    movie.movie_number,
                    exc,
                )
                continue
            stats["updated_movies" if updated else "skipped_movies"] += 1
        return stats
