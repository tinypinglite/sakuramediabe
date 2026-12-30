"""影片图片准备、封面切割、显式替换与薄封面维护。"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from io import BytesIO
from itertools import islice
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import httpx
from loguru import logger
from peewee import EXCLUDED
from PIL import Image as PillowImage
from PIL import UnidentifiedImageError

from src.common.errors import ImageDownloadError
from src.common.image_store import read_image_bytes, write_pack
from src.common.media_paths import (
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.common.movie_numbers import classify_movie_number
from src.common.runtime_time import utc_now_for_db
from src.model import Image, Movie, MoviePlotImage, get_database
from src.plugins.image_delivery import resolve_plugin_image_path
from src.service.catalog import image_cleanup_service, image_pack_service
from src.service.catalog.ownership_gateway import (
    replace_movie_cover_image,
    take_movie_plot_images_ownership,
)
from src.service.helpers import backoff_delay

GFRIENDS_JSDELIVR_OWNER = "xinxin8816"
GFRIENDS_JSDELIVR_REPO = "gfriends"
GFRIENDS_RAW_HOST = "raw.githubusercontent.com"

# 这些番号的封面都是单张横图（FC2 / HEYZO / 欧美流媒体日期命名 / 素人纯数字编号），
# 不存在实体盘双页合订结构；按"合订封面书脊"裁出的右半只是普通切片，禁止生成薄封面。
THIN_COVER_SKIP_NUMBER_PATTERNS: tuple[re.Pattern[str], ...] = (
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
    if classify_movie_number(number) == "fc2":
        return True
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
    # 新片直打包路径直接落临时 assets.zip，不写散文件；persist_prepared_images 据此校验包存在。
    staged_pack_path: Path | None = None


@dataclass
class ThinCoverResolution:
    generated_task: ImagePersistTask | None = None
    selected_plot_index: int | None = None


def _normalize_image_extension(raw_extension: str | None) -> str:
    normalized_extension = (raw_extension or "").strip().lower()
    if not normalized_extension:
        return ".jpg"
    if not normalized_extension.startswith("."):
        normalized_extension = f".{normalized_extension}"
    if len(normalized_extension) > 8:
        return ".jpg"
    return normalized_extension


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


def detect_split_points(image, center_range: int = 100) -> tuple[int, int]:
    import numpy as np

    width, height = image.size
    center_x = width // 2
    column_gradient = _sobel_column_gradient(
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


_PILLOW_SAVE_FORMAT_BY_EXT: dict[str, str] = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".gif": "GIF",
    ".avif": "AVIF",
}


def split_cover_image_bytes(
    image_bytes: bytes,
    extension: str,
    center_range: int = 100,
    *,
    log_target: str = "<memory>",
) -> bytes | None:
    try:
        with PillowImage.open(BytesIO(image_bytes)) as source:
            image = source.convert("RGB")
    except (UnidentifiedImageError, OSError):
        logger.warning(
            "Thin cover split skipped because cover image cannot be decoded output={}",
            log_target,
        )
        return None
    try:
        left_point, right_point = detect_split_points(
            image, center_range=center_range
        )
    except Exception as exc:
        logger.warning(
            "Thin cover split point detection failed output={} detail={}",
            log_target,
            exc,
        )
        return None
    if left_point == -1 and right_point == -1:
        logger.info("Thin cover split points not found output={}", log_target)
        return None
    width, height = image.size
    cropped = image.crop((right_point, 0, width, height))
    normalized_ext = extension.lower()
    image_format = _PILLOW_SAVE_FORMAT_BY_EXT.get(normalized_ext, "JPEG")
    save_kwargs = (
        {"quality": 95} if normalized_ext in {".jpg", ".jpeg", ".webp"} else {}
    )
    buffer = BytesIO()
    try:
        cropped.save(buffer, format=image_format, **save_kwargs)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Thin cover split failed to encode output={} detail={}",
            log_target,
            exc,
        )
        return None
    return buffer.getvalue()


def split_cover_image(
    image_bytes: bytes, output_image_path: Path, center_range: int = 100
) -> bool:
    cropped_bytes = split_cover_image_bytes(
        image_bytes,
        output_image_path.suffix,
        center_range=center_range,
        log_target=str(output_image_path),
    )
    if cropped_bytes is None:
        return False
    output_image_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        output_image_path.write_bytes(cropped_bytes)
    except OSError as exc:
        logger.warning(
            "Thin cover split failed to write output={} detail={}",
            str(output_image_path),
            exc,
        )
        return False
    return True


def _is_portrait_image(image_bytes: bytes) -> bool:
    try:
        with PillowImage.open(BytesIO(image_bytes)) as image:
            width, height = image.size
            return width > 0 and height > width
    except (UnidentifiedImageError, OSError) as exc:
        logger.warning("Thin cover portrait check failed detail={}", exc)
        return False


def _build_generated_thin_cover_task(
    movie_number: str,
    extension: str,
    *,
    token: str | None = None,
    image_url: str = "",
) -> ImagePersistTask:
    normalized_extension = _normalize_image_extension(extension)
    suffix = f"-{token}" if token else ""
    relative_path = (
        _movie_asset_dir(movie_number) / f"thin-cover{suffix}{normalized_extension}"
    ).as_posix()
    return ImagePersistTask(
        image_type="thin_cover",
        image_url=image_url,
        relative_path=relative_path,
        absolute_path=media_image_root_path() / relative_path,
    )


def _select_portrait_plot_index(
    plot_items: Iterable[tuple[int, bytes]],
) -> int | None:
    # 业务约定只允许前两张剧情图参与竖封面回退。
    for plot_index, plot_bytes in islice(plot_items, 2):
        if _is_portrait_image(plot_bytes):
            return plot_index
    return None


def resolve_thin_cover(
    movie_number: str,
    cover_bytes: bytes | None,
    cover_extension: str | None,
    plot_items: Iterable[tuple[int, bytes]],
    *,
    token: str | None = None,
    output_root: Path | None = None,
) -> ThinCoverResolution:
    if cover_bytes is not None and not should_skip_thin_cover_crop(movie_number):
        thin_task = _build_generated_thin_cover_task(
            movie_number, cover_extension or ".jpg", token=token
        )
        target_path = (
            output_root / thin_task.relative_path
            if output_root is not None
            else thin_task.absolute_path
        )
        if split_cover_image(cover_bytes, target_path):
            return ThinCoverResolution(generated_task=thin_task)
        target_path.unlink(missing_ok=True)
    return ThinCoverResolution(
        selected_plot_index=_select_portrait_plot_index(plot_items)
    )


def _iter_existing_plot_bytes(
    plot_links: Sequence[MoviePlotImage],
) -> Iterable[tuple[int, bytes]]:
    for plot_index, plot_link in enumerate(plot_links):
        try:
            yield plot_index, read_image_bytes(plot_link.image.origin)
        except FileNotFoundError:
            continue


def _source_image_extension(image_url: str) -> str:
    if "://" not in image_url:
        return Path(image_url).suffix
    return Path(urlparse(image_url).path).suffix


def _build_image_task(
    owner_type: str,
    owner_key: str,
    image_url: str | None,
    plot_index: int | None = None,
    *,
    token: str | None = None,
) -> ImagePersistTask | None:
    if not image_url:
        return None

    safe_owner_key = normalize_asset_dir_name(owner_key)
    extension = _normalize_image_extension(_source_image_extension(image_url))
    suffix = f"-{token}" if token else ""

    if owner_type == "actor":
        relative_path = (Path("actors") / f"{safe_owner_key}{suffix}{extension}").as_posix()
        image_type = "actor"
    elif owner_type == "movie_cover":
        relative_path = (
            movie_asset_relative_dir(safe_owner_key) / f"cover{suffix}{extension}"
        ).as_posix()
        image_type = "cover"
    elif owner_type == "movie_plot":
        if plot_index is None:
            raise ValueError("plot_index is required for movie plot images")
        relative_path = (
            movie_asset_relative_dir(safe_owner_key)
            / f"plot-{plot_index}{suffix}{extension}"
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


def _build_movie_image_tasks(
    movie_number: str,
    cover_image_url: str | None,
    plot_urls: list[str],
    *,
    token: str | None = None,
) -> tuple[ImagePersistTask | None, list[ImagePersistTask]]:
    cover_task = _build_image_task(
        owner_type="movie_cover",
        owner_key=movie_number,
        image_url=cover_image_url,
        token=token,
    )
    plot_tasks = [
        task
        for image_index, plot_url in enumerate(plot_urls)
        if (
            task := _build_image_task(
                owner_type="movie_plot",
                owner_key=movie_number,
                image_url=plot_url,
                plot_index=image_index,
                token=token,
            )
        )
        is not None
    ]
    return cover_task, plot_tasks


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


def _validate_image_bytes(content: bytes) -> None:
    try:
        with PillowImage.open(BytesIO(content)) as image:
            image.load()
    except Exception as exc:
        raise ImageDownloadError(f"invalid_image:{exc}") from exc


class MovieImageService:
    """影片图片落盘、GFriends 头像下载与 Image 记录持久化客户端。"""

    IMAGE_DOWNLOAD_MAX_RETRIES = 6
    IMAGE_DOWNLOAD_TIMEOUT_SECONDS = 30

    def __init__(self, image_downloader: Callable[[str, Path], None] | None = None):
        self._http_client: httpx.Client | None = None
        self._http_client_lock = threading.Lock()
        self.image_downloader = image_downloader or self._download_image

    @property
    def http_client(self) -> httpx.Client:
        """懒建 HTTP 客户端：纯本地图片流程不打开连接池，需要下载时再初始化。"""
        with self._http_client_lock:
            if self._http_client is None:
                self._http_client = httpx.Client(
                    timeout=self.IMAGE_DOWNLOAD_TIMEOUT_SECONDS
                )
            return self._http_client

    @http_client.setter
    def http_client(self, client: httpx.Client | None) -> None:
        with self._http_client_lock:
            self._http_client = client

    def close(self) -> None:
        with self._http_client_lock:
            if self._http_client is not None:
                self._http_client.close()
                self._http_client = None

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        self.close()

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

    @contextmanager
    def prepare_metadata_images(
        self,
        movie_number: str,
        cover: str | None,
        plots: Sequence[str],
        *,
        thin_cover: str | None = None,
        generate_thin_cover: bool = True,
    ):
        """将本地封面/薄封面/剧照在临时目录校验后带随机 token 迁入资产目录；未落库时直接删散落文件。"""
        token = uuid4().hex
        cover_task, plot_tasks = _build_movie_image_tasks(
            movie_number, cover, list(dict.fromkeys(plots)), token=token
        )
        explicit_thin_task = (
            _build_generated_thin_cover_task(
                movie_number,
                Path(thin_cover).suffix or ".jpg",
                token=token,
                image_url=thin_cover,
            )
            if thin_cover
            else None
        )
        tasks = [
            task
            for task in (cover_task, explicit_thin_task, *plot_tasks)
            if task is not None
        ]
        root = media_image_root_path()
        root.mkdir(parents=True, exist_ok=True)
        temp_root = Path(tempfile.mkdtemp(prefix="metadata-", dir=root))
        staged_tasks: list[ImagePersistTask] = []
        published_paths: list[str] = []
        yielded = False
        try:
            for task in tasks:
                temp_path = temp_root / task.relative_path
                temp_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(task.image_url, temp_path)
                with PillowImage.open(temp_path) as image:
                    image.load()
                staged_tasks.append(task)
            if explicit_thin_task is not None:
                thin = ThinCoverResolution(generated_task=explicit_thin_task)
            elif generate_thin_cover:
                cover_bytes = (
                    (temp_root / cover_task.relative_path).read_bytes()
                    if cover_task is not None
                    else None
                )
                cover_ext = (
                    Path(cover_task.relative_path).suffix
                    if cover_task is not None
                    else None
                )
                thin = resolve_thin_cover(
                    movie_number,
                    cover_bytes,
                    cover_ext,
                    (
                        (
                            int(task.plot_index),
                            (temp_root / task.relative_path).read_bytes(),
                        )
                        for task in plot_tasks
                        if task.plot_index is not None
                    ),
                    token=token,
                    output_root=temp_root,
                )
                if thin.generated_task is not None:
                    staged_tasks.append(thin.generated_task)
            else:
                thin = ThinCoverResolution()
            for task in staged_tasks:
                task.absolute_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp_root / task.relative_path, task.absolute_path)
                published_paths.append(task.relative_path)
            yielded = True
            yield cover_task, plot_tasks, thin
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
            if published_paths:
                try:
                    used = (
                        {
                            item.origin
                            for item in Image.select(Image.origin).where(
                                Image.origin.in_(published_paths)
                            )
                        }
                        if yielded
                        else set()
                    )
                    # 这些文件都带本次独立 token 且从未打包进 assets.zip，直接 unlink 避免误触发整包重建。
                    for relative_path in set(published_paths) - used:
                        (root / relative_path).unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning("元数据未引用图片清理失败 detail={}", exc)

    @contextmanager
    def prepare_packed_metadata_images(
        self,
        movie_number: str,
        cover: str | None,
        plots: Sequence[str],
        *,
        generate_thin_cover: bool = True,
    ):
        """新片入库专用：内存中校验与裁薄封面并直接写出 assets.zip.tmp，跳过散文件落盘与二次打包。"""
        movie_dir = _movie_asset_dir(movie_number)
        pack_path = image_pack_service.movie_asset_pack_path(movie_dir)
        scope_dir = media_image_root_path() / movie_dir
        has_existing_assets = pack_path.exists() or bool(
            image_pack_service._loose_asset_files(scope_dir, pack_path)
        )
        if has_existing_assets:
            with self.prepare_metadata_images(
                movie_number,
                cover,
                plots,
                generate_thin_cover=generate_thin_cover,
            ) as (cover_task, plot_tasks, thin):
                yield (
                    cover_task,
                    plot_tasks,
                    thin,
                    lambda: image_pack_service.rebuild_movie_asset_pack(movie_dir),
                )
            return

        token = uuid4().hex
        cover_task, plot_tasks = _build_movie_image_tasks(
            movie_number, cover, list(dict.fromkeys(plots)), token=token
        )
        tasks = [task for task in (cover_task, *plot_tasks) if task is not None]
        raw_by_relative: dict[str, bytes] = {}
        pack_entries: dict[str, bytes] = {}
        for task in tasks:
            content = Path(task.image_url).read_bytes()
            with PillowImage.open(BytesIO(content)) as image:
                image.load()
            raw_by_relative[task.relative_path] = content
            pack_entries[Path(task.relative_path).name] = content

        if generate_thin_cover:
            cover_bytes = (
                raw_by_relative.get(cover_task.relative_path)
                if cover_task is not None
                else None
            )
            cover_ext = (
                Path(cover_task.relative_path).suffix
                if cover_task is not None
                else None
            )
            thin_bytes: bytes | None = None
            thin_task: ImagePersistTask | None = None
            if cover_bytes is not None and not should_skip_thin_cover_crop(movie_number):
                candidate = _build_generated_thin_cover_task(
                    movie_number, cover_ext or ".jpg", token=token
                )
                thin_bytes = split_cover_image_bytes(
                    cover_bytes,
                    Path(candidate.relative_path).suffix,
                    log_target=candidate.relative_path,
                )
                if thin_bytes is not None:
                    thin_task = candidate
                    pack_entries[Path(candidate.relative_path).name] = thin_bytes
            if thin_task is not None:
                thin = ThinCoverResolution(generated_task=thin_task)
            else:
                thin = ThinCoverResolution(
                    selected_plot_index=_select_portrait_plot_index(
                        (int(task.plot_index), raw_by_relative[task.relative_path])
                        for task in plot_tasks
                        if task.plot_index is not None
                    )
                )
        else:
            thin = ThinCoverResolution()

        tmp_path: Path | None = None
        committed = False
        created_fresh_pack = False
        if pack_entries:
            tmp_path = pack_path.with_name(f"{pack_path.name}.tmp-{uuid4().hex}")
            try:
                write_pack(tmp_path, sorted(pack_entries.items()))
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            for staged_task in (*tasks, thin.generated_task):
                if staged_task is not None:
                    staged_task.staged_pack_path = tmp_path

        def commit_pack() -> None:
            nonlocal committed, created_fresh_pack
            if tmp_path is None:
                return
            if pack_path.exists() or image_pack_service._loose_asset_files(
                scope_dir, pack_path
            ):
                # 进入 persist_lock 前若同目录并发出现了已有资产，退回增量合包避免整包覆盖。
                scope_dir.mkdir(parents=True, exist_ok=True)
                for entry_name, data in pack_entries.items():
                    (scope_dir / entry_name).write_bytes(data)
                tmp_path.unlink(missing_ok=True)
                committed = True
                image_pack_service.rebuild_movie_asset_pack(movie_dir)
                return
            os.replace(tmp_path, pack_path)
            committed = True
            created_fresh_pack = True

        try:
            yield cover_task, plot_tasks, thin, commit_pack
        except BaseException:
            if created_fresh_pack:
                pack_path.unlink(missing_ok=True)
            raise
        finally:
            if tmp_path is not None and not committed:
                tmp_path.unlink(missing_ok=True)

    def persist_image(
        self,
        owner_type: str,
        owner_key: str,
        image_url: str | None,
        plot_index: int | None = None,
    ) -> Image | None:
        """为单张远端图片（GFriends 头像）执行下载并 upsert 图片记录。"""
        image_task = _build_image_task(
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
        return self.persist_prepared_images([image_task]).get(image_task.relative_path)

    def persist_prepared_images(
        self, image_tasks: Iterable[ImagePersistTask | None]
    ) -> dict[str, Image]:
        persistable_paths: list[str] = []
        for image_task in image_tasks:
            if image_task is None:
                continue
            has_local_artifact = (
                image_task.staged_pack_path.is_file()
                if image_task.staged_pack_path is not None
                else image_task.absolute_path.exists()
            )
            if not has_local_artifact:
                logger.warning(
                    "Persist image skipped because local file is missing image_type={} url={} target={}",
                    image_task.image_type,
                    image_task.image_url,
                    str(image_task.staged_pack_path or image_task.absolute_path),
                )
                continue
            persistable_paths.append(image_task.relative_path)
        return _upsert_image_records(persistable_paths)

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

        fallback_url = _gfriends_raw_fallback_url(image_url)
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
                        _validate_image_bytes(fallback_response.content)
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
                _validate_image_bytes(response.content)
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


def finalize_movie_image_updates(
    movie_id: int,
    movie_number: str,
    image_service: MovieImageService,
    *,
    obsolete_images: Sequence[Image],
    old_plot_image_ids: Sequence[int],
    refresh_thin_cover: bool,
) -> None:
    """事务外收口旧图记录、按需重算薄封面、删旧剧照向量、清旧文件并重建资产包。"""
    obsolete_paths: set[str] = set()
    for image in obsolete_images:
        obsolete_paths.update(
            image_cleanup_service.delete_image_record_if_unused(image)
        )
    if refresh_thin_cover:
        refresh_movie_thin_cover(
            movie_id,
            image_service,
            token=uuid4().hex,
            rebuild_asset_pack=False,
        )
    delete_plot_image_vectors(list(old_plot_image_ids))
    image_cleanup_service.delete_obsolete_image_files(obsolete_paths)
    image_pack_service.rebuild_movie_asset_pack(_movie_asset_dir(movie_number))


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
    return image_cleanup_service.delete_image_record_if_unused(old_thin_cover_image)


def _image_service_context(image_service: MovieImageService | None):
    return (
        nullcontext(image_service)
        if image_service is not None
        else MovieImageService()
    )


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
        cover_bytes: bytes | None = None
        cover_ext: str | None = None
        if movie.cover_image is not None and not should_skip_thin_cover_crop(
            movie.movie_number
        ):
            try:
                cover_bytes = read_image_bytes(movie.cover_image.origin)
                cover_ext = Path(movie.cover_image.origin).suffix
            except FileNotFoundError:
                pass
        resolution = resolve_thin_cover(
            movie.movie_number,
            cover_bytes,
            cover_ext,
            _iter_existing_plot_bytes(plot_links),
            token=token,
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
        has_thin_cover = movie.thin_cover_image_id is not None
    image_cleanup_service.delete_obsolete_image_files(obsolete_paths)
    if rebuild_asset_pack:
        image_pack_service.rebuild_movie_asset_pack(_movie_asset_dir(movie_number))
    return has_thin_cover


def _validated_plugin_image_source(plugin_id: str, image_path: str) -> str:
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


def set_movie_cover_image(
    movie_id: int,
    plugin_id: str,
    image_path: str,
    expected_revision: int,
    *,
    image_service: MovieImageService | None = None,
) -> bool:
    """用插件交付的图片替换封面并取得 owner；冲突或版本不符返回 False。"""
    movie = Movie.get_or_none(Movie.id == movie_id)
    if movie is None:
        return False
    source_path = _validated_plugin_image_source(plugin_id, image_path)
    obsolete_paths: set[str] = set()
    with _image_service_context(image_service) as service:
        with service.prepare_metadata_images(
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
                    new_cover = service.persist_prepared_image(cover_task)
                    if new_cover is None or not replace_movie_cover_image(
                        movie_id, plugin_id, new_cover.id, expected_revision
                    ):
                        raise _ImageWriteConflict()
                    Movie.update(
                        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING,
                    ).where(Movie.id == movie_id).execute()
            except _ImageWriteConflict:
                return False
            if old_cover is not None and old_cover.id != new_cover.id:
                obsolete_paths = image_cleanup_service.delete_image_record_if_unused(
                    old_cover
                )
        image_cleanup_service.delete_obsolete_image_files(obsolete_paths)
        refresh_movie_thin_cover(
            movie_id, service, token=uuid4().hex, rebuild_asset_pack=False
        )
        image_pack_service.rebuild_movie_asset_pack(
            _movie_asset_dir(movie.movie_number)
        )
    return True


def _replace_movie_plot_images(
    service: MovieImageService,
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
            if not take_movie_plot_images_ownership(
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
            persisted = service.persist_prepared_images(plot_tasks)
            for task in plot_tasks:
                image = persisted.get(task.relative_path)
                if image is not None:
                    MoviePlotImage.create(movie=locked_movie, image=image)
    except _ImageWriteConflict:
        return False
    refresh_movie_thin_cover(
        movie.id, service, token=uuid4().hex, rebuild_asset_pack=False
    )
    obsolete_paths: set[str] = set()
    for image in obsolete_images:
        obsolete_paths.update(
            image_cleanup_service.delete_image_record_if_unused(image)
        )
    image_cleanup_service.delete_obsolete_image_files(obsolete_paths)
    delete_plot_image_vectors(old_plot_image_ids)
    image_pack_service.rebuild_movie_asset_pack(
        _movie_asset_dir(movie.movie_number)
    )
    return True


def set_movie_plot_images(
    movie_id: int,
    plugin_id: str,
    image_paths: list[str],
    expected_revision: int,
    *,
    image_service: MovieImageService | None = None,
) -> bool:
    """整组替换剧照并取得 owner；传空列表表示清空剧照。"""
    if isinstance(image_paths, (str, bytes)) or image_paths is None:
        raise ValueError("image_paths 必须是图片路径序列")
    movie = Movie.get_or_none(Movie.id == movie_id)
    if movie is None:
        return False
    source_paths = [
        _validated_plugin_image_source(plugin_id, path) for path in image_paths
    ]
    with _image_service_context(image_service) as service:
        if not source_paths:
            return _replace_movie_plot_images(
                service, movie, plugin_id, [], expected_revision
            )
        with service.prepare_metadata_images(
            movie.movie_number,
            None,
            source_paths,
            generate_thin_cover=False,
        ) as (_cover_task, plot_tasks, _thin):
            return _replace_movie_plot_images(
                service, movie, plugin_id, plot_tasks, expected_revision
            )


def backfill_missing_thin_cover_images(
    *, image_service: MovieImageService | None = None
) -> dict[str, int]:
    """批量为已有影片补算竖封面图。"""
    stats = {
        "scanned_movies": 0,
        "updated_movies": 0,
        "skipped_movies": 0,
        "failed_movies": 0,
    }
    query = Movie.select().where(Movie.thin_cover_image.is_null(True)).order_by(
        Movie.id
    )
    with _image_service_context(image_service) as service:
        for movie in query:
            stats["scanned_movies"] += 1
            try:
                updated = refresh_movie_thin_cover(movie.id, service)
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
