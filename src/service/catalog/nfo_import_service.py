"""基于外部扫描目录 NFO + 侧车图片的影片元数据入库服务。"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from uuid import uuid4

from loguru import logger
from peewee import IntegrityError
from PIL import Image as PillowImage
from PIL import UnidentifiedImageError

from src.common.han_variants import han_script_variants
from src.common.image_store import write_pack
from src.common.media_paths import (
    media_image_root_path,
    movie_asset_relative_dir,
    normalize_asset_dir_name,
)
from src.common.movie_numbers import parse_movie_number_from_text
from src.model import (
    Actor,
    Image,
    Movie,
    MovieActor,
    MoviePlotImage,
    MovieTag,
    Tag,
    get_database,
)
from src.model.catalog.movies import MOVIE_ACTOR_LIST_FIELD
from src.plugins.provider_protocol import ExternalScanEntry
from src.service.catalog import image_pack_service, movie_collection_rule_service
from src.service.catalog.actor_resolution_service import ActorLookupIndex
from src.service.catalog.movie_image_service import (
    _EXTENSION_FORMATS,
    MovieImageService,
    resolve_thin_cover,
)
from src.service.catalog.nfo_parser import MAX_NFO_BYTES, ParsedMovieNfo, parse_movie_nfo
from src.service.catalog.ownership_gateway import NFO_FIELD_OWNER
from src.service.catalog.tag_service import resolve_tag_name
from src.service.helpers import find_movie_by_number

MAX_SIDECAR_IMAGE_BYTES = 20 * 1024 * 1024
MAX_EXTRAFANART_COUNT = 20

_MULTIPART_SUFFIX = re.compile(
    r"(?i)(?:[-_.\s])(?:cd|part|pt|disc|disk)[\s_-]?([1-9]|[a-d])$"
)


@dataclass(frozen=True)
class DirSidecarIndex:
    """单个目录内的侧车文件索引。"""

    nfos: tuple[ExternalScanEntry, ...] = ()
    images: tuple[ExternalScanEntry, ...] = ()
    subtitles: tuple[ExternalScanEntry, ...] = ()
    extrafanart_images: tuple[ExternalScanEntry, ...] = ()
    is_dedicated_single_movie_dir: bool = False


def strip_multipart_suffix(stem: str) -> str:
    return _MULTIPART_SUFFIX.sub("", stem).strip()


def is_dedicated_movie_directory(video_entries: Sequence[ExternalScanEntry]) -> bool:
    """判定一个目录是否只包含单部影片（允许 cd1/cd2 分片或同番号多版本）。"""
    if len(video_entries) <= 1:
        return True
    parsed_numbers: set[str] = set()
    parsed_count = 0
    base_stems: set[str] = set()
    for item in video_entries:
        stem = PurePosixPath(item.name).stem
        base_stems.add(strip_multipart_suffix(stem).casefold())
        num = parse_movie_number_from_text(item.name)
        if num:
            parsed_numbers.add(num.casefold())
            parsed_count += 1
    if len(parsed_numbers) == 1 and parsed_count == len(video_entries):
        return True
    return len(base_stems) == 1


def match_sidecar_nfo(
    video_entry: ExternalScanEntry, sidecars: DirSidecarIndex
) -> ExternalScanEntry | None:
    """按严格优先级定位同目录 NFO，防止多片混放目录下误绑通用 movie.nfo。"""
    if not sidecars.nfos:
        return None
    stem = PurePosixPath(video_entry.name).stem.casefold()
    base_stem = strip_multipart_suffix(stem).casefold()
    by_name = {entry.name.casefold(): entry for entry in sidecars.nfos}

    exact = by_name.get(f"{stem}.nfo")
    if exact is not None:
        return exact
    if base_stem != stem:
        base_hit = by_name.get(f"{base_stem}.nfo")
        if base_hit is not None:
            return base_hit
    if sidecars.is_dedicated_single_movie_dir:
        generic = by_name.get("movie.nfo")
        if generic is not None:
            return generic
        if len(sidecars.nfos) == 1:
            return sidecars.nfos[0]
    return None


def compute_nfo_fingerprint(nfo_entry: ExternalScanEntry | None) -> str | None:
    if nfo_entry is None:
        return None
    stamp = (
        nfo_entry.content_sha1
        or nfo_entry.content_md5
        or (
            str(int(nfo_entry.modified_at.timestamp()))
            if nfo_entry.modified_at is not None
            else "0"
        )
    )
    raw = f"{nfo_entry.relative_path}:{nfo_entry.size_bytes}:{stamp}"
    if len(raw) <= 128:
        return raw
    import hashlib

    path_hash = hashlib.sha1(nfo_entry.relative_path.encode("utf-8")).hexdigest()[:24]
    return f"h:{path_hash}:{nfo_entry.size_bytes}:{stamp}"[:128]


def _pick_image_by_stems(
    images: Sequence[ExternalScanEntry], candidate_stems: Sequence[str]
) -> ExternalScanEntry | None:
    by_stem: dict[str, ExternalScanEntry] = {}
    for entry in images:
        stem = PurePosixPath(entry.name).stem.casefold()
        by_stem.setdefault(stem, entry)
    for wanted in candidate_stems:
        hit = by_stem.get(wanted.casefold())
        if hit is not None:
            return hit
    return None


def match_sidecar_images(
    video_entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
    *,
    include_extrafanart: bool = False,
) -> tuple[ExternalScanEntry | None, ExternalScanEntry | None, tuple[ExternalScanEntry, ...]]:
    """返回 (cover/fanart, thin_cover/poster, extrafanart_entries)。"""
    stem = PurePosixPath(video_entry.name).stem
    base_stem = strip_multipart_suffix(stem)

    cover_candidates = [
        f"{stem}-fanart",
        f"{stem}-thumb",
        f"{stem}-landscape",
    ]
    poster_candidates = [f"{stem}-poster"]
    if base_stem.casefold() != stem.casefold():
        cover_candidates.extend(
            [f"{base_stem}-fanart", f"{base_stem}-thumb", f"{base_stem}-landscape"]
        )
        poster_candidates.append(f"{base_stem}-poster")
    if sidecars.is_dedicated_single_movie_dir:
        cover_candidates.extend(["fanart", "backdrop", "thumb", "landscape", stem, base_stem])
        poster_candidates.extend(["poster", "folder", "cover"])

    cover_entry = _pick_image_by_stems(sidecars.images, cover_candidates)
    poster_entry = _pick_image_by_stems(sidecars.images, poster_candidates)
    if cover_entry is None and poster_entry is not None:
        cover_entry = poster_entry

    plots: tuple[ExternalScanEntry, ...] = ()
    if include_extrafanart and sidecars.is_dedicated_single_movie_dir:
        plots = tuple(
            sorted(
                sidecars.extrafanart_images,
                key=lambda item: (item.name.casefold(), item.name),
            )[:MAX_EXTRAFANART_COUNT]
        )
    return cover_entry, poster_entry, plots


def validate_sidecar_image_bytes(raw: bytes, filename: str) -> tuple[bytes, str] | None:
    if not raw or len(raw) > MAX_SIDECAR_IMAGE_BYTES:
        return None
    suffix = PurePosixPath(filename).suffix.lower()
    expected_formats = _EXTENSION_FORMATS.get(suffix)
    if expected_formats is None:
        return None
    try:
        with PillowImage.open(BytesIO(raw)) as img:
            if img.format not in expected_formats:
                return None
            img.verify()
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    return raw, suffix


def _pack_movie_sidecar_images(
    *,
    movie_number: str,
    cover_bytes: tuple[bytes, str] | None,
    poster_bytes: tuple[bytes, str] | None,
    plot_bytes_list: Sequence[tuple[bytes, str]],
) -> tuple[Image | None, Image | None, list[Image]]:
    """将侧车图片打包写入影片目录 assets.zip，并在 DB 中登记 Image 记录。"""
    if cover_bytes is None and poster_bytes is None and not plot_bytes_list:
        return None, None, []

    movie_dir = movie_asset_relative_dir(normalize_asset_dir_name(movie_number))
    pack_path = image_pack_service.movie_asset_pack_path(movie_dir)
    image_root = media_image_root_path()
    pack_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="sakura-nfo-img-") as tmp:
        tmp_dir = Path(tmp)
        entries: list[tuple[str, Path]] = []
        cover_rel: str | None = None
        thin_rel: str | None = None
        plot_rels: list[str] = []

        if cover_bytes is not None:
            raw, ext = cover_bytes
            name = f"cover{ext}"
            target = tmp_dir / name
            target.write_bytes(raw)
            entries.append((name, target))
            cover_rel = f"{movie_dir}/{name}"

        if poster_bytes is not None:
            raw, ext = poster_bytes
            name = f"thin_cover{ext}"
            target = tmp_dir / name
            target.write_bytes(raw)
            entries.append((name, target))
            thin_rel = f"{movie_dir}/{name}"
        elif cover_bytes is not None:
            # 无专门 poster 时沿用既有裁切逻辑尝试从双页封面裁薄封面。
            raw, ext = cover_bytes
            plot_pairs = [(idx, raw_p) for idx, (raw_p, _) in enumerate(plot_bytes_list)]
            resolution = resolve_thin_cover(
                movie_number,
                raw,
                ext,
                plot_pairs,
                token=uuid4().hex[:8],
                output_root=tmp_dir,
            )
            if resolution.generated_task is not None:
                generated_file = tmp_dir / resolution.generated_task.relative_path
                if generated_file.is_file():
                    thin_name = generated_file.name
                    entries.append((thin_name, generated_file))
                    thin_rel = f"{movie_dir}/{thin_name}"

        for idx, (raw_p, ext_p) in enumerate(plot_bytes_list):
            name = f"plot_{idx}{ext_p}"
            target = tmp_dir / name
            target.write_bytes(raw_p)
            entries.append((name, target))
            plot_rels.append(f"{movie_dir}/{name}")

        if not entries:
            return None, None, []

        tmp_pack = pack_path.with_name(f"{pack_path.name}.tmp-{uuid4().hex}")
        try:
            write_pack(tmp_pack, entries)
            os.replace(tmp_pack, pack_path)
        except Exception:
            tmp_pack.unlink(missing_ok=True)
            raise

    cover_image = Image.create(origin=cover_rel) if cover_rel else None
    thin_image = Image.create(origin=thin_rel) if thin_rel else None
    plot_images = [Image.create(origin=rel) for rel in plot_rels]
    return cover_image, thin_image, plot_images


def resolve_nfo_actors(
    actor_names: Sequence[str], *, lookup: ActorLookupIndex
) -> list[Actor]:
    """优先按已有规范名/别名（含繁简变体）复用演员，防 NFO 制造重复人名。"""
    resolved: list[Actor] = []
    seen_ids: set[int] = set()
    for raw_name in actor_names:
        name = (raw_name or "").strip()
        if not name:
            continue
        candidates = list(dict.fromkeys([name, *han_script_variants(name)]))
        actor_id = lookup.find_existing_id(candidates)
        if actor_id is not None:
            actor = Actor.get_or_none(Actor.id == actor_id)
        else:
            actor = None
        if actor is None:
            actor = Actor.create(name=name, alias_name="")
            lookup.add_or_refresh(actor)
        if actor.id not in seen_ids:
            seen_ids.add(actor.id)
            resolved.append(actor)
    return resolved


def import_movie_from_nfo(
    *,
    parsed: ParsedMovieNfo,
    library_id: int,
    lock_nfo_metadata: bool,
    read_bytes: Callable[[ExternalScanEntry, int], bytes | None],
    cover_entry: ExternalScanEntry | None,
    poster_entry: ExternalScanEntry | None,
    plot_entries: Sequence[ExternalScanEntry],
    actor_lookup: ActorLookupIndex,
) -> tuple[Movie, bool]:
    """用 NFO 创建新 Movie；若番号已存在则默认保留主库元数据不覆盖。"""
    existing = find_movie_by_number(parsed.movie_number)
    if existing is not None:
        return existing, False

    cover_bytes: tuple[bytes, str] | None = None
    poster_bytes: tuple[bytes, str] | None = None
    plot_bytes_list: list[tuple[bytes, str]] = []

    if cover_entry is not None:
        raw = read_bytes(cover_entry, MAX_SIDECAR_IMAGE_BYTES)
        if raw is not None:
            cover_bytes = validate_sidecar_image_bytes(raw, cover_entry.name)
    if poster_entry is not None:
        if (
            cover_entry is not None
            and poster_entry.relative_path == cover_entry.relative_path
        ):
            # 仅有 poster.jpg 时直接复用为薄封面，避免把竖版图再送去双页裁切。
            poster_bytes = cover_bytes
        else:
            raw = read_bytes(poster_entry, MAX_SIDECAR_IMAGE_BYTES)
            if raw is not None:
                poster_bytes = validate_sidecar_image_bytes(raw, poster_entry.name)
    for plot_entry in plot_entries:
        raw = read_bytes(plot_entry, MAX_SIDECAR_IMAGE_BYTES)
        if raw is None:
            continue
        validated = validate_sidecar_image_bytes(raw, plot_entry.name)
        if validated is not None:
            plot_bytes_list.append(validated)

    actors = resolve_nfo_actors(parsed.actors, lookup=actor_lookup)
    cover_img, thin_img, plot_imgs = _pack_movie_sidecar_images(
        movie_number=parsed.movie_number,
        cover_bytes=cover_bytes,
        poster_bytes=poster_bytes,
        plot_bytes_list=plot_bytes_list,
    )

    field_owners: dict[str, str] = {}
    if lock_nfo_metadata:
        if parsed.title:
            field_owners["title"] = NFO_FIELD_OWNER
        if parsed.summary:
            field_owners["summary"] = NFO_FIELD_OWNER
        if parsed.maker_name:
            field_owners["maker_name"] = NFO_FIELD_OWNER
        if parsed.director_name:
            field_owners["director_name"] = NFO_FIELD_OWNER
        if cover_img is not None:
            field_owners["cover_image"] = NFO_FIELD_OWNER
        if plot_imgs:
            field_owners["plot_images"] = NFO_FIELD_OWNER
        if actors:
            field_owners[MOVIE_ACTOR_LIST_FIELD] = NFO_FIELD_OWNER

    def _cleanup_packed_images() -> None:
        packed_images = [
            img for img in (cover_img, thin_img, *plot_imgs) if img is not None
        ]
        if not packed_images:
            return
        from src.service.catalog import image_cleanup_service

        obsolete_paths: set[str] = set()
        for img in packed_images:
            obsolete_paths |= image_cleanup_service.delete_image_record_if_unused(img)
        image_cleanup_service.delete_obsolete_image_files(obsolete_paths)

    try:
        with get_database().atomic():
            existing = find_movie_by_number(parsed.movie_number)
            if existing is not None:
                created_movie = None
            else:
                movie = Movie.create(
                    movie_number=parsed.movie_number,
                    title=parsed.title,
                    summary=parsed.summary,
                    release_date=parsed.release_date,
                    duration_minutes=parsed.duration_minutes,
                    maker_name=parsed.maker_name,
                    director_name=parsed.director_name,
                    series_name=parsed.series_name,
                    cover_image=cover_img,
                    thin_cover_image=thin_img,
                    metadata_source={"source": "nfo", "library_id": str(library_id)},
                    field_owners=field_owners,
                )
                for actor in actors:
                    MovieActor.get_or_create(movie=movie, actor=actor)
                for tag_name in parsed.tags:
                    tag, _ = Tag.get_or_create(name=resolve_tag_name(tag_name))
                    MovieTag.get_or_create(movie=movie, tag=tag)
                movie_collection_rule_service.evaluate_and_apply_for_movie(movie)
                for plot_img in plot_imgs:
                    MoviePlotImage.create(movie=movie, image=plot_img)
                return movie, True
        _cleanup_packed_images()
        assert existing is not None
        return existing, False
    except IntegrityError:
        _cleanup_packed_images()
        existing = find_movie_by_number(parsed.movie_number)
        if existing is not None:
            return existing, False
        raise
    except Exception:
        _cleanup_packed_images()
        raise


def load_nfo_for_entry(
    *,
    video_entry: ExternalScanEntry,
    sidecars: DirSidecarIndex,
    read_bytes: Callable[[ExternalScanEntry, int], bytes | None],
    fallback_number: str | None = None,
) -> tuple[ExternalScanEntry | None, ParsedMovieNfo | None]:
    """定位并解析单个视频对应的 NFO；返回 (nfo_entry, parsed_nfo)。"""
    nfo_entry = match_sidecar_nfo(video_entry, sidecars)
    if nfo_entry is None:
        return None, None
    raw = read_bytes(nfo_entry, MAX_NFO_BYTES)
    if raw is None:
        return nfo_entry, None
    parsed = parse_movie_nfo(raw, fallback_number=fallback_number)
    if parsed is None:
        logger.warning(
            "NFO parse failed relative_path={}", nfo_entry.relative_path
        )
    return nfo_entry, parsed


__all__ = [
    "MAX_EXTRAFANART_COUNT",
    "MAX_SIDECAR_IMAGE_BYTES",
    "DirSidecarIndex",
    "compute_nfo_fingerprint",
    "import_movie_from_nfo",
    "is_dedicated_movie_directory",
    "load_nfo_for_entry",
    "match_sidecar_images",
    "match_sidecar_nfo",
    "resolve_nfo_actors",
    "strip_multipart_suffix",
    "validate_sidecar_image_bytes",
]
