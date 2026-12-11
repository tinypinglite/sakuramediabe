import hashlib
import re
import shutil
from pathlib import Path, PurePosixPath

from loguru import logger

from src.config.config import settings

# 影片资产在图片根下的一级目录名，与 videos/、actors/ 平级。
MOVIE_ASSETS_SUBDIR = "movies"
# 番号目录内部的保留子目录名：缩略图按 media/<media_id>/thumbnails 归档，字幕平铺在 subtitles/。
MOVIE_MEDIA_SUBDIR = "media"
MOVIE_SUBTITLES_SUBDIR = "subtitles"

# 时间轴缩略图的存储形态：<...>/media/<media_id>/thumbnails/ 下的单文件，
# 或与目录同级同名、不含压缩的 thumbnails.zip（条目名 = 文件名）。
MEDIA_THUMBNAILS_SUBDIR = "thumbnails"
MEDIA_THUMBNAILS_PACK_SUFFIX = ".zip"

# 用户资产图片（时刻钉图、视频自选封面）的独立存储：拷贝自缩略图字节，
# 但归属各自领域，不参与缩略图的整体重建；均为松散单文件，直接删文件回收。
MEDIA_POINTS_SUBDIR = "media_points"
VIDEO_COVER_SUBDIR = "cover"
# 手动刮削预览的临时暂存目录：与 movies/ 平级、无前导点以兼容反代，不参与资产包打包。
MANUAL_SCRAPE_PREVIEWS_SUBDIR = "manual_scrape_previews"
# 影片图片（封面/薄封面/剧情图）平铺在 movies/<shard>/<番号>/ 下，
# 打包形态是同目录、不含压缩的 assets.zip（条目名 = 文件名）。
MOVIE_ASSETS_PACK_NAME = "assets.zip"

# 分片目录名取 sha1 十六进制前 2 位，固定 256 片；顶层 movies/ 的条目数从番号数降到常数 256。
MOVIE_ASSET_SHARD_HEX_LENGTH = 2
MOVIE_ASSET_SHARD_NAMES = frozenset(
    f"{index:0{MOVIE_ASSET_SHARD_HEX_LENGTH}x}"
    for index in range(16 ** MOVIE_ASSET_SHARD_HEX_LENGTH)
)

_UNSAFE_ASSET_DIR_NAME_PATTERN = re.compile(r"[^0-9A-Za-z._-]")


def media_image_root_path() -> Path:
    """返回媒体图片根目录的规范绝对路径。"""
    image_root_path = Path(settings.media.import_image_root_path).expanduser()
    if not image_root_path.is_absolute():
        image_root_path = (Path.cwd() / image_root_path).resolve()
    return image_root_path


def manual_scrape_previews_root() -> Path:
    """返回手动刮削预览暂存目录的绝对路径。"""
    return media_image_root_path() / MANUAL_SCRAPE_PREVIEWS_SUBDIR


def media_thumbnail_temp_root() -> Path:
    """返回缩略图抽帧临时目录根：优先用显式配置的 temp_dir（如 tmpfs），否则回退到图片根下的 .tmp。"""
    configured = (settings.media.temp_dir or "").strip()
    if configured:
        temp_root = Path(configured).expanduser()
        if not temp_root.is_absolute():
            temp_root = (Path.cwd() / temp_root).resolve()
        return temp_root
    return media_image_root_path() / ".tmp"


def media_clip_root_path() -> Path:
    clip_root_path = Path(settings.media.media_clip_root_path).expanduser()
    if not clip_root_path.is_absolute():
        clip_root_path = Path.cwd() / clip_root_path
    return clip_root_path.resolve()


_STALE_TEMP_PREFIXES = ("media-clip-", "media-thumbnails-")


def cleanup_stale_temp_workspaces(_database=None) -> int:
    """清理异常退出遗留在 .tmp 下的缩略图与剪辑工作目录。"""
    removed = 0
    candidate_roots = {
        media_clip_root_path() / ".tmp",
        media_thumbnail_temp_root(),
    }
    for temp_root in candidate_roots:
        if not temp_root.is_dir():
            continue
        for entry in temp_root.iterdir():
            if not entry.is_dir() or not entry.name.startswith(_STALE_TEMP_PREFIXES):
                continue
            try:
                shutil.rmtree(entry)
                removed += 1
            except OSError as exc:
                logger.warning(
                    "Remove stale temp workspace failed path={} detail={}", entry, exc
                )
    if removed:
        logger.info("Cleaned stale temp workspaces count={}", removed)
    return removed


def normalize_asset_dir_name(owner_key: str) -> str:
    """把番号等 owner key 归一成安全目录名。

    封面、剧照、缩略图、字幕四类资产必须走同一个归一化，否则同一部影片会散到两个目录。
    """
    return _UNSAFE_ASSET_DIR_NAME_PATTERN.sub("_", owner_key).strip("._-") or "unknown"


def movie_asset_shard(dir_name: str) -> str:
    """番号资产目录的分片名：sha1 十六进制前 2 位。

    入参必须是最终落盘的目录名本身（已归一化），确保各调用方算出同一个分片。
    """
    return hashlib.sha1(dir_name.encode("utf-8")).hexdigest()[:MOVIE_ASSET_SHARD_HEX_LENGTH]


def movie_asset_relative_dir(dir_name: str) -> PurePosixPath:
    """番号资产目录的库内相对路径 ``movies/<shard>/<番号>``，可直接拼进 image.origin。"""
    return PurePosixPath(MOVIE_ASSETS_SUBDIR, movie_asset_shard(dir_name), dir_name)


def movie_asset_dir(movie_number: str) -> Path:
    """番号资产目录的绝对路径。"""
    return media_image_root_path() / movie_asset_relative_dir(normalize_asset_dir_name(movie_number))


def movie_subtitle_dir(movie_number: str) -> Path:
    """影片字幕统一存放目录 ``<图片根>/movies/<shard>/<番号>/subtitles``。

    provider 媒体与宿主字幕资产的字幕都落这里；媒体库内不再存放 .srt。
    """
    return movie_asset_dir(movie_number) / MOVIE_SUBTITLES_SUBDIR


def media_point_image_relative_path(file_name: str) -> PurePosixPath:
    """时刻钉图的库内相对路径 ``media_points/<file_name>``。"""
    return PurePosixPath(MEDIA_POINTS_SUBDIR, file_name)


def video_cover_image_relative_path(video_item_id: int, file_name: str) -> PurePosixPath:
    """视频自选封面的库内相对路径 ``videos/<video_item_id>/cover/<file_name>``。"""
    return PurePosixPath(
        "videos", str(video_item_id), VIDEO_COVER_SUBDIR, file_name
    )


def image_pack_relative_path(relative_path: str) -> PurePosixPath | None:
    """图片对应的包相对路径；非可打包路径返回 None。

    约定一：``<...>/media/<media_id>/thumbnails/<name>`` 的包与目录同级同名，
    即 ``<...>/media/<media_id>/thumbnails.zip``，条目名就是 ``<name>``。
    约定二：``movies/<shard>/<番号>/<name>``（目录深度固定 4）的包是同目录
    ``assets.zip``；更深的子目录（如 subtitles/、media/.../thumbnails/）不匹配。
    只负责路径推导，不检查包是否存在。
    """
    normalized = PurePosixPath((relative_path or "").strip().replace("\\", "/"))
    if not normalized.name:
        return None
    if normalized.parent.name == MEDIA_THUMBNAILS_SUBDIR:
        return normalized.parent.with_name(
            f"{normalized.parent.name}{MEDIA_THUMBNAILS_PACK_SUFFIX}"
        )
    if len(normalized.parts) == 4 and normalized.parts[0] == MOVIE_ASSETS_SUBDIR:
        return normalized.parent / MOVIE_ASSETS_PACK_NAME
    return None


# 统一字幕命名：``<番号>-<N>.<ext>``，N 从 1 递增；同一部影片内连续但不严格无洞。
# 默认仍为 .srt，插件/资产 API 可显式指定 .ass/.ssa/.vtt。
MOVIE_SUBTITLE_EXTENSION = ".srt"
MOVIE_SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")


def is_movie_subtitle_target_name(movie_number: str, file_name: str) -> bool:
    """判断文件名是否已经符合 ``<番号>-<N>.<ext>`` 命名格式。

    已符合格式的字幕可直接作为已有目标文件使用。
    """
    prefix = f"{movie_number}-"
    for extension in MOVIE_SUBTITLE_EXTENSIONS:
        if not file_name.endswith(extension):
            continue
        stem = file_name[: -len(extension)]
        if not stem.startswith(prefix):
            return False
        tail = stem[len(prefix):]
        return tail.isdigit() and tail == str(int(tail))  # 拒绝 "01" 这类前导零
    return False


def _current_max_subtitle_sequence(subtitle_dir: Path, movie_number: str) -> int:
    """扫 ``subtitles/`` 目录里已有的 ``<番号>-<N>.srt`` 找最大 N；目录不存在返回 0。"""
    if not subtitle_dir.is_dir():
        return 0
    max_seq = 0
    for entry in subtitle_dir.iterdir():
        if not entry.is_file():
            continue
        if not is_movie_subtitle_target_name(movie_number, entry.name):
            continue
        seq = int(entry.stem[len(f"{movie_number}-"):])
        max_seq = max(max_seq, seq)
    return max_seq


def allocate_next_movie_subtitle_path(
    movie_number: str,
    *,
    reserved_names: set[str] | None = None,
    extension: str = MOVIE_SUBTITLE_EXTENSION,
) -> Path:
    """分配下一个 ``<subtitles>/<番号>-<N><extension>`` 目标路径。

    N 从 ``max(现有落盘 seq, reserved 里已占用的 seq) + 1`` 起。同一批处理里传
    ``reserved_names``（本批已分配还没落盘的文件名集合）可避免连续分配撞车。

    幂等策略：调用侧写文件前可以先判断"字幕文件已经在正确目录 & 符合命名"，是的话不必再分配。
    """
    normalized_extension = extension.lower()
    if normalized_extension not in MOVIE_SUBTITLE_EXTENSIONS:
        raise ValueError(f"不支持的字幕扩展名: {extension}")
    subtitle_dir = movie_subtitle_dir(movie_number)
    max_seq = _current_max_subtitle_sequence(subtitle_dir, movie_number)
    if reserved_names:
        for name in reserved_names:
            if not is_movie_subtitle_target_name(movie_number, name):
                continue
            seq = int(Path(name).stem[len(f"{movie_number}-"):])
            max_seq = max(max_seq, seq)
    return subtitle_dir / f"{movie_number}-{max_seq + 1}{normalized_extension}"
