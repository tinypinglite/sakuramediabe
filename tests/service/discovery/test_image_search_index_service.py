import threading
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image as PillowImage

from src.api.exception.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import (
    BackgroundTaskRun,
    Image,
    ImageSearchIndexState,
    ImageSearchSession,
    Media,
    MediaLibrary,
    MediaThumbnail,
    Movie,
    MoviePlotImage,
)
from src.service.discovery import (
    image_search_index_service,
    normalize_image_search_query,
)
from src.service.discovery.embedding_client import EmbeddingClientError
from src.service.discovery.image_search_index_service import (
    IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE,
    INDEX_SPACE_STATE_REBUILD_REQUIRED,
    INDEX_SPACE_STATE_UNINITIALIZED,
    ImageSearchIndexRebuildRequiredError,
)
from src.service.discovery.image_search_service import (
    get_image_search_service,
    get_movie_cover_image_search_service,
    get_movie_plot_image_search_service,
)
from src.service.discovery.qdrant_cover_image_store import CoverImageVectorSearchHit
from src.service.discovery.qdrant_plot_image_store import PlotImageVectorSearchHit
from src.service.system import task_queue_service


class _Store:
    def __init__(self, name: str = "store", trace: list[str] | None = None, hits=None) -> None:
        self.name = name
        self.trace = trace
        self.hits = list(hits or [])
        self.ensure_table_calls = 0
        self.ensure_scalar_indices_calls = 0
        self.clear_count = 0
        self.batches = []

    def ensure_table(self, vector_size: int) -> None:
        assert vector_size == 2
        self.ensure_table_calls += 1

    def ensure_scalar_indices(self) -> None:
        self.ensure_scalar_indices_calls += 1

    def clear(self) -> None:
        self.clear_count += 1
        if self.trace is not None:
            self.trace.append(f"clear-{self.name}")

    def upsert_records(self, records) -> None:
        self.batches.append(list(records))
        if self.trace is not None:
            self.trace.append(self.name)

    def search(self, _vector, limit, offset, _movie_ids, _exclude_movie_ids):
        return self.hits[offset : offset + limit]


class _Embedder:
    def __init__(self) -> None:
        self.batch_sizes: list[int] = []
        self.payloads: list[bytes] = []

    @staticmethod
    def describe():
        return SimpleNamespace(space_id="siglip2-current", dimension=2)

    def embed_images(self, payloads):
        self.batch_sizes.append(len(payloads))
        self.payloads.extend(payloads)
        return [[0.2, 0.3] for _ in payloads]

    def embed_texts(self, _texts):
        return [[0.2, 0.3]]


def _prepare_images(
    tmp_path: Path,
    *,
    thumbnail_count: int,
    plot_count: int,
    cover_count: int = 0,
    status=None,
):
    movie = Movie.create(movie_number="INDEX-001", title="movie")
    library = MediaLibrary.create(
        name="index-library", provider_key="test", provider_config={}
    )
    media = Media.create(movie=movie, library=library, file_name="index.mp4")
    thumbnails, plot_images, cover_movies, paths = [], [], [], {}
    for index in range(thumbnail_count):
        origin = f"movies/thumbnail-{index}.jpg"
        path = tmp_path / f"thumbnail-{index}.jpg"
        PillowImage.new("RGB", (12, 8), (index, 30, 30)).save(path, format="JPEG")
        paths[origin] = path
        kwargs = {"image_search_index_status": status} if status is not None else {}
        thumbnails.append(
            MediaThumbnail.create(media=media, image=Image.create(origin=origin), offset=index, **kwargs)
        )
    for index in range(plot_count):
        origin = f"movies/plot-{index}.jpg"
        path = tmp_path / f"plot-{index}.jpg"
        PillowImage.new("RGB", (12, 8), (30, index, 30)).save(path, format="JPEG")
        paths[origin] = path
        kwargs = {"image_search_index_status": status} if status is not None else {}
        plot_images.append(
            MoviePlotImage.create(movie=movie, image=Image.create(origin=origin), **kwargs)
        )
    for index in range(cover_count):
        origin = f"movies/cover-{index}.jpg"
        path = tmp_path / f"cover-{index}.jpg"
        PillowImage.new("RGB", (12, 8), (30, 30, index)).save(path, format="JPEG")
        paths[origin] = path
        kwargs = (
            {"cover_image_search_index_status": status} if status is not None else {}
        )
        cover_movies.append(
            Movie.create(
                movie_number=f"COVER-{index:03d}",
                title=f"cover-{index}",
                cover_image=Image.create(origin=origin),
                **kwargs,
            )
        )
    return thumbnails, plot_images, cover_movies, paths


def _patch_image_files(monkeypatch, paths: dict[str, Path]) -> None:
    monkeypatch.setattr(
        "src.service.discovery.image_search_index_service.read_image_bytes",
        lambda origin: paths[origin].read_bytes(),
    )


def test_normalize_image_search_query_handles_png_gif_heic_and_invalid_inputs():
    png_buf = BytesIO()
    PillowImage.new("RGBA", (4, 3), (12, 34, 56, 128)).save(png_buf, format="PNG")
    with PillowImage.open(BytesIO(normalize_image_search_query(png_buf.getvalue()))) as img:
        assert (img.format, img.mode, img.size) == ("WEBP", "RGBA", (4, 3))

    gif_buf = BytesIO()
    PillowImage.new("RGB", (4, 3), (255, 0, 0)).save(
        gif_buf, format="GIF", save_all=True, append_images=[PillowImage.new("RGB", (4, 3), (0, 0, 255))]
    )
    with PillowImage.open(BytesIO(normalize_image_search_query(gif_buf.getvalue()))) as img:
        assert img.format == "WEBP" and img.convert("RGB").getpixel((0, 0)) == (255, 0, 0)

    heic_buf = BytesIO()
    PillowImage.new("RGB", (4, 3), (12, 34, 56)).save(heic_buf, format="HEIF")
    heic_bytes = heic_buf.getvalue()
    with PillowImage.open(BytesIO(normalize_image_search_query(heic_bytes))) as img:
        assert (img.format, img.mode, img.size) == ("WEBP", "RGB", (4, 3))

    for bad_bytes in (b"not an image", heic_bytes[: len(heic_bytes) // 2]):
        with pytest.raises(ValueError, match="uploaded image is invalid"):
            normalize_image_search_query(bad_bytes)


def test_index_task_drains_all_three_queues_in_bounded_round_robin_batches(
    test_db, monkeypatch, tmp_path
):
    thumbnails, plot_images, cover_movies, paths = _prepare_images(
        tmp_path, thumbnail_count=3, plot_count=3, cover_count=3
    )
    _patch_image_files(monkeypatch, paths)
    monkeypatch.setattr("src.config.config.settings.image_search.index_upsert_batch_size", 2)
    monkeypatch.setattr("src.config.config.settings.image_search.inference_batch_size", 1)
    trace: list[str] = []
    thumbnail_store = _Store("thumbnail", trace)
    plot_store = _Store("plot", trace)
    cover_store = _Store("cover", trace)
    embedder, progress = _Embedder(), []

    stats = image_search_index_service.index_pending_images(
        store=thumbnail_store,
        plot_store=plot_store,
        cover_store=cover_store,
        embedder=embedder,
        progress_callback=progress.append,
    )

    assert stats == {
        "processed_thumbnails": 3, "successful_thumbnails": 3, "failed_thumbnails": 0,
        "processed_plot_images": 3, "successful_plot_images": 3, "failed_plot_images": 0,
        "processed_cover_images": 3, "successful_cover_images": 3, "failed_cover_images": 0,
        "processed": 9, "succeeded": 9, "failed": 0, "pending": 0,
    }
    assert trace == ["thumbnail", "plot", "cover", "thumbnail", "plot", "cover"]
    assert [len(b) for b in thumbnail_store.batches] == [2, 1]
    assert [len(b) for b in plot_store.batches] == [2, 1]
    assert [len(b) for b in cover_store.batches] == [2, 1]
    assert embedder.batch_sizes == [1] * 9
    assert (
        thumbnail_store.ensure_table_calls
        == plot_store.ensure_table_calls
        == cover_store.ensure_table_calls
        == 1
    )
    assert (progress[0]["current"], progress[0]["total"]) == (0, 0)
    assert (progress[1]["current"], progress[1]["total"]) == (0, 9)
    assert progress[-1]["current"] == progress[-1]["total"] == 9
    assert progress[-1]["summary_patch"] == stats
    assert all(
        MediaThumbnail.get_by_id(t.id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        for t in thumbnails
    )
    assert all(
        MoviePlotImage.get_by_id(p.id).image_search_index_status == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        for p in plot_images
    )
    assert all(
        Movie.get_by_id(m.id).cover_image_search_index_status == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        for m in cover_movies
    )


def test_reset_task_clears_vectors_then_reindexes_current_space(
    test_db, monkeypatch, tmp_path
):
    thumbnails, plot_images, cover_movies, paths = _prepare_images(
        tmp_path,
        thumbnail_count=1,
        plot_count=1,
        cover_count=1,
        status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    ImageSearchIndexState.create(id=1, indexed_space_id="siglip2-previous")
    ImageSearchSession.create(session_id="reset-index-session", query_vector=[0.1], expires_at=utc_now_for_db())
    _patch_image_files(monkeypatch, paths)
    trace: list[str] = []
    thumbnail_store = _Store("thumbnail", trace)
    plot_store = _Store("plot", trace)
    cover_store = _Store("cover", trace)
    progress: list[dict] = []

    stats = image_search_index_service.index_pending_images(
        store=thumbnail_store,
        plot_store=plot_store,
        cover_store=cover_store,
        embedder=_Embedder(),
        progress_callback=progress.append,
        reset=True,
    )

    assert trace == [
        "clear-thumbnail",
        "clear-plot",
        "clear-cover",
        "thumbnail",
        "plot",
        "cover",
    ]
    assert thumbnail_store.clear_count == plot_store.clear_count == cover_store.clear_count == 1
    assert ImageSearchIndexState.get_by_id(1).indexed_space_id == "siglip2-current"
    assert ImageSearchSession.select().count() == 0
    assert (
        stats["sessions_deleted"],
        stats["thumbnails_reset"],
        stats["plot_images_reset"],
        stats["cover_images_reset"],
    ) == (1, 1, 1, 1)
    assert (stats["processed"], stats["succeeded"], stats["failed"], stats["pending"]) == (3, 3, 0, 0)
    assert len(progress) >= 3 and all(item.get("text") for item in progress)
    assert progress[-1]["current"] == progress[-1]["total"] == 3
    assert MediaThumbnail.get_by_id(thumbnails[0].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    assert MoviePlotImage.get_by_id(plot_images[0].id).image_search_index_status == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    assert Movie.get_by_id(cover_movies[0].id).cover_image_search_index_status == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS


@pytest.mark.parametrize("rejected_status_code", [422, 413])
def test_batch_rejection_falls_back_to_single_images_and_only_fails_bad_image(
    test_db, monkeypatch, tmp_path, rejected_status_code
):
    thumbnails, _, _, paths = _prepare_images(tmp_path, thumbnail_count=2, plot_count=0)
    PillowImage.new("RGB", (64, 64), (255, 0, 0)).save(paths[thumbnails[1].image.origin], format="JPEG")
    bad_payload = paths[thumbnails[1].image.origin].read_bytes()
    _patch_image_files(monkeypatch, paths)
    monkeypatch.setattr("src.config.config.settings.image_search.inference_batch_size", 2)

    class _RejectingEmbedder(_Embedder):
        def embed_images(self, payloads):
            if len(payloads) > 1 or payloads[0] == bad_payload:
                raise EmbeddingClientError(rejected_status_code, "invalid_image", "invalid image")
            return [[0.2, 0.3]]

    stats = image_search_index_service.index_pending_images(
        store=_Store("thumbnail"),
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=_RejectingEmbedder(),
    )

    assert (stats["successful_thumbnails"], stats["failed_thumbnails"]) == (1, 1)
    assert MediaThumbnail.get_by_id(thumbnails[0].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    assert MediaThumbnail.get_by_id(thumbnails[1].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_FAILED


def test_qdrant_failure_and_mismatched_space_leave_batch_pending(
    test_db, monkeypatch, tmp_path
):
    thumbnails, _, _, paths = _prepare_images(tmp_path, thumbnail_count=1, plot_count=0)
    _patch_image_files(monkeypatch, paths)

    class _FailingStore(_Store):
        def upsert_records(self, records) -> None:
            raise RuntimeError("qdrant unavailable")

    with pytest.raises(RuntimeError, match="qdrant unavailable"):
        image_search_index_service.index_pending_images(
            store=_FailingStore("thumbnail"),
            plot_store=_Store("plot"),
            cover_store=_Store("cover"),
            embedder=_Embedder(),
        )
    assert MediaThumbnail.get_by_id(thumbnails[0].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING

    ImageSearchIndexState.update(indexed_space_id="siglip2-previous").where(
        ImageSearchIndexState.id == 1
    ).execute()
    store = _Store("thumbnail")
    with pytest.raises(ImageSearchIndexRebuildRequiredError):
        image_search_index_service.index_pending_images(
            store=store,
            plot_store=_Store("plot"),
            cover_store=_Store("cover"),
            embedder=_Embedder(),
        )
    assert store.batches == []
    assert MediaThumbnail.get_by_id(thumbnails[0].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING


def test_png_images_are_normalized_before_embedding(test_db, monkeypatch, tmp_path):
    thumbnails, _, _, paths = _prepare_images(tmp_path, thumbnail_count=1, plot_count=0)
    PillowImage.new("RGBA", (12, 8), (30, 120, 30, 180)).save(paths[thumbnails[0].image.origin], format="PNG")
    _patch_image_files(monkeypatch, paths)
    embedder = _Embedder()

    stats = image_search_index_service.index_pending_images(
        store=_Store("thumbnail"),
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=embedder,
    )

    assert stats["successful_thumbnails"] == 1
    assert embedder.payloads[0].startswith(b"RIFF") and embedder.payloads[0][8:12] == b"WEBP"


@pytest.mark.parametrize(
    ("thumbnail_count", "plot_count", "cover_count", "failure_kind"),
    [
        (2, 0, 0, "invalid_bytes"),
        (2, 0, 0, "broken_png"),
        (0, 2, 0, "broken_png"),
        (0, 0, 2, "broken_png"),
    ],
)
def test_corrupt_or_invalid_image_is_marked_failed_without_aborting_batch(
    test_db, monkeypatch, tmp_path, thumbnail_count, plot_count, cover_count, failure_kind
):
    thumbnails, plot_images, cover_movies, paths = _prepare_images(
        tmp_path,
        thumbnail_count=thumbnail_count,
        plot_count=plot_count,
        cover_count=cover_count,
    )
    records = thumbnails or plot_images or cover_movies
    bad_origin = (
        records[0].cover_image.origin if cover_movies else records[0].image.origin
    )
    if failure_kind == "invalid_bytes":
        paths[bad_origin].write_bytes(b"not-an-image")
        _patch_image_files(monkeypatch, paths)
    else:
        def read_image_bytes(origin: str) -> bytes:
            if origin == bad_origin:
                raise SyntaxError("broken PNG file")
            return paths[origin].read_bytes()

        monkeypatch.setattr("src.service.discovery.image_search_index_service.read_image_bytes", read_image_bytes)

    stats = image_search_index_service.index_pending_images(
        store=_Store("thumbnail"),
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=_Embedder(),
    )

    assert (stats["processed"], stats["succeeded"], stats["failed"], stats["pending"]) == (2, 1, 1, 0)
    if cover_movies:
        assert [Movie.get_by_id(r.id).cover_image_search_index_status for r in records] == [
            Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_FAILED,
            Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        ]
    else:
        model = MediaThumbnail if thumbnails else MoviePlotImage
        assert [model.get_by_id(r.id).image_search_index_status for r in records] == [
            model.IMAGE_SEARCH_INDEX_STATUS_FAILED,
            model.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
        ]


def test_reset_image_search_queues_async_rebuild_and_rejects_conflict(test_db, tmp_path):
    thumbnails, plot_images, cover_movies, _ = _prepare_images(
        tmp_path,
        thumbnail_count=1,
        plot_count=1,
        cover_count=1,
        status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    ImageSearchSession.create(session_id="reset-session", query_vector=[0.1], expires_at=utc_now_for_db())

    result = image_search_index_service.reset_image_search()
    task_run = BackgroundTaskRun.get(BackgroundTaskRun.mutex_key == "aps:image_search_index")
    assert result == {"task_run_id": task_run.id}
    assert task_run.params == {"reset": True}
    assert ImageSearchSession.select().count() == 1
    assert MediaThumbnail.get_by_id(thumbnails[0].id).image_search_index_status == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    assert MoviePlotImage.get_by_id(plot_images[0].id).image_search_index_status == MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    assert Movie.get_by_id(cover_movies[0].id).cover_image_search_index_status == Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS

    with pytest.raises(ApiError) as exc_info:
        image_search_index_service.reset_image_search()
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "image_search_reset_conflict"

    # 已有活跃索引任务时同样拒绝重置。
    BackgroundTaskRun.delete().execute()
    task_queue_service.enqueue(task_key="image_search_index", trigger_type="manual")
    with pytest.raises(ApiError) as conflict:
        image_search_index_service.reset_image_search()
    assert conflict.value.code == "image_search_reset_conflict"


def test_index_space_status_claiming_legacy_rebuild_and_search_guard(test_db):
    assert image_search_index_service.get_index_space_status("siglip2-current").state == INDEX_SPACE_STATE_UNINITIALIZED

    movie = Movie.create(
        movie_number="SPACE-001",
        title="space",
        cover_image=Image.create(origin="movies/space-cover.jpg"),
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    legacy = image_search_index_service.get_index_space_status("siglip2-current")
    assert legacy.state == INDEX_SPACE_STATE_REBUILD_REQUIRED and legacy.indexed_space_id is None

    Movie.update(
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_PENDING
    ).where(Movie.id == movie.id).execute()
    image_search_index_service.prepare_for_indexing("siglip2-current")
    assert ImageSearchIndexState.get_by_id(1).indexed_space_id == "siglip2-current"

    ImageSearchIndexState.update(indexed_space_id="siglip2-previous").where(ImageSearchIndexState.id == 1).execute()
    assert image_search_index_service.get_index_space_status("siglip2-current").state == INDEX_SPACE_STATE_REBUILD_REQUIRED
    with pytest.raises(ImageSearchIndexRebuildRequiredError):
        image_search_index_service.prepare_for_indexing("siglip2-current")

    for svc in (
        get_image_search_service(store=_Store(), embedder=_Embedder()),
        get_movie_plot_image_search_service(store=_Store(), embedder=_Embedder()),
        get_movie_cover_image_search_service(store=_Store(), embedder=_Embedder()),
    ):
        with pytest.raises(ApiError) as exc_info:
            svc.create_session_and_first_page(b"query")
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == IMAGE_SEARCH_INDEX_REBUILD_REQUIRED_ERROR_CODE
        assert exc_info.value.details == {
            "reason": "space_id_changed",
            "indexed_space_id": "siglip2-previous",
            "current_space_id": "siglip2-current",
        }


def test_plot_image_search_returns_dedicated_result_and_paginates(test_db):
    first_movie = Movie.create(movie_number="PLOT-001", title="first")
    second_movie = Movie.create(movie_number="PLOT-002", title="second")
    first = MoviePlotImage.create(movie=first_movie, image=Image.create(origin="movies/plot-1.jpg"))
    second = MoviePlotImage.create(movie=second_movie, image=Image.create(origin="movies/plot-2.jpg"))
    service = get_movie_plot_image_search_service(
        store=_Store(
            hits=[
                PlotImageVectorSearchHit(plot_image_id=first.id, movie_id=first_movie.id, score=0.9),
                PlotImageVectorSearchHit(plot_image_id=second.id, movie_id=second_movie.id, score=0.8),
            ]
        ),
        embedder=_Embedder(),
    )

    first_page = service.create_session_and_first_page(b"query", page_size=1)
    second_page = service.list_results(first_page.session_id, first_page.next_cursor)
    assert [item.plot_image_id for item in first_page.items] == [first.id]
    assert first_page.items[0].movie_number == "PLOT-001" and first_page.next_cursor
    assert [item.plot_image_id for item in second_page.items] == [second.id]
    assert second_page.next_cursor is None


def test_cover_image_search_filters_blacklisted_and_paginates(test_db):
    first_movie = Movie.create(
        movie_number="COV-001",
        title="first",
        cover_image=Image.create(origin="movies/cov-1.jpg"),
    )
    blocked_movie = Movie.create(
        movie_number="COV-BLOCKED",
        title="blocked",
        cover_image=Image.create(origin="movies/cov-blocked.jpg"),
        is_blacklisted=True,
    )
    second_movie = Movie.create(
        movie_number="COV-002",
        title="second",
        cover_image=Image.create(origin="movies/cov-2.jpg"),
    )
    ImageSearchIndexState.create(id=1, indexed_space_id="siglip2-current")
    service = get_movie_cover_image_search_service(
        store=_Store(
            hits=[
                CoverImageVectorSearchHit(movie_id=first_movie.id, score=0.95),
                CoverImageVectorSearchHit(movie_id=blocked_movie.id, score=0.90),
                CoverImageVectorSearchHit(movie_id=second_movie.id, score=0.85),
            ]
        ),
        embedder=_Embedder(),
    )

    first_page = service.create_session_and_first_page(b"query", page_size=1)
    second_page = service.list_results(first_page.session_id, first_page.next_cursor)
    assert [(item.movie_id, item.movie_number) for item in first_page.items] == [
        (first_movie.id, "COV-001")
    ]
    assert first_page.next_cursor
    assert [(item.movie_id, item.movie_number) for item in second_page.items] == [
        (second_movie.id, "COV-002")
    ]
    assert second_page.next_cursor is None

    text_page = service.create_text_session_and_first_page("outdoor beach", page_size=2)
    assert [item.movie_number for item in text_page.items] == ["COV-001", "COV-002"]


def test_index_pipeline_overlaps_inference_with_async_upsert_and_throttles_metadata_calls(
    test_db, monkeypatch, tmp_path
):
    thumbnails, _, _, paths = _prepare_images(tmp_path, thumbnail_count=4, plot_count=0)
    _patch_image_files(monkeypatch, paths)
    monkeypatch.setattr("src.config.config.settings.image_search.index_upsert_batch_size", 2)
    monkeypatch.setattr("src.config.config.settings.image_search.inference_batch_size", 2)

    upsert_started = threading.Event()
    second_embed_started = threading.Event()
    overlapped = False

    class _BlockingUpsertStore(_Store):
        def upsert_records(self, records) -> None:
            nonlocal overlapped
            if not self.batches:
                upsert_started.set()
                overlapped = second_embed_started.wait(timeout=5.0)
            super().upsert_records(records)

    class _CountingEmbedder(_Embedder):
        def __init__(self) -> None:
            super().__init__()
            self.describe_calls = 0
            self.embed_calls = 0

        def describe(self):
            self.describe_calls += 1
            return super().describe()

        def embed_images(self, payloads):
            self.embed_calls += 1
            if self.embed_calls == 2:
                assert upsert_started.wait(timeout=5.0)
                second_embed_started.set()
            return super().embed_images(payloads)

    pending_count_calls = 0
    real_pending_count = image_search_index_service._pending_image_count

    def spy_pending_count() -> int:
        nonlocal pending_count_calls
        pending_count_calls += 1
        return real_pending_count()

    monkeypatch.setattr(
        image_search_index_service, "_pending_image_count", spy_pending_count
    )

    store = _BlockingUpsertStore("thumbnail")
    embedder = _CountingEmbedder()
    progress: list[dict] = []

    stats = image_search_index_service.index_pending_images(
        store=store,
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=embedder,
        progress_callback=progress.append,
    )

    assert overlapped is True
    assert embedder.describe_calls == 1
    # 仅任务开始和结束各统计一次全表 pending，运行中不重复全表 COUNT(*)。
    assert pending_count_calls == 2
    assert (stats["processed"], stats["succeeded"], stats["pending"]) == (4, 4, 0)
    assert all(
        MediaThumbnail.get_by_id(t.id).image_search_index_status
        == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        for t in thumbnails
    )


def test_index_pipeline_enables_two_in_flight_chunks_and_isolates_later_upsert_failure(
    test_db, monkeypatch, tmp_path
):
    thumbnails, _, _, paths = _prepare_images(tmp_path, thumbnail_count=6, plot_count=0)
    _patch_image_files(monkeypatch, paths)
    monkeypatch.setattr("src.config.config.settings.image_search.index_upsert_batch_size", 2)
    monkeypatch.setattr("src.config.config.settings.image_search.inference_batch_size", 1)

    lock = threading.Lock()
    active_calls = 0
    peak_active_calls = 0
    call_index = 0
    second_chunk_entered = threading.Event()
    third_chunk_entered = threading.Event()

    class _ConcurrentEmbedder(_Embedder):
        def embed_images(self, payloads):
            nonlocal active_calls, peak_active_calls, call_index
            with lock:
                call_index += 1
                my_index = call_index
                active_calls += 1
                peak_active_calls = max(peak_active_calls, active_calls)
            try:
                # 第 1 块快速返回以触发自适应 2 in-flight；第 2/3 块同步握手验证并发执行。
                if my_index == 2:
                    second_chunk_entered.set()
                    assert third_chunk_entered.wait(timeout=5.0)
                elif my_index == 3:
                    assert second_chunk_entered.wait(timeout=5.0)
                    third_chunk_entered.set()
                return super().embed_images(payloads)
            finally:
                with lock:
                    active_calls -= 1

    class _FailSecondUpsertStore(_Store):
        def upsert_records(self, records) -> None:
            if len(self.batches) == 1:
                raise RuntimeError("second batch qdrant failed")
            super().upsert_records(records)

    store = _FailSecondUpsertStore("thumbnail")
    with pytest.raises(RuntimeError, match="second batch qdrant failed"):
        image_search_index_service.index_pending_images(
            store=store,
            plot_store=_Store("plot"),
            cover_store=_Store("cover"),
            embedder=_ConcurrentEmbedder(),
        )

    assert peak_active_calls == 2
    # 第 1 批（已成功写入 Qdrant）提交为 SUCCESS；失败的第 2 批及后续批次保持 PENDING。
    statuses = [
        MediaThumbnail.get_by_id(t.id).image_search_index_status for t in thumbnails
    ]
    assert statuses[:2] == [MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS] * 2
    assert statuses[2:] == [MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING] * 4


def test_index_pipeline_reads_packed_thumbnails_opening_zip_once(
    test_db, monkeypatch, tmp_path
):
    image_root = tmp_path / "assets"
    image_root.mkdir()
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr("src.config.config.settings.image_search.index_upsert_batch_size", 10)
    monkeypatch.setattr("src.config.config.settings.image_search.inference_batch_size", 4)

    movie = Movie.create(movie_number="PACK-001", title="packed")
    library = MediaLibrary.create(
        name="pack-library", provider_key="test", provider_config={}
    )
    media = Media.create(movie=movie, library=library, file_name="pack.mp4")

    pack_path = image_root / "movies" / "aa" / "PACK-001" / "media" / "1" / "thumbnails.zip"
    pack_path.parent.mkdir(parents=True)
    thumbnails = []
    with zipfile.ZipFile(pack_path, "w", zipfile.ZIP_STORED) as archive:
        for offset in range(4):
            buf = BytesIO()
            PillowImage.new("RGB", (12, 8), (offset * 40, 60, 90)).save(buf, format="JPEG")
            archive.writestr(f"{offset}.jpg", buf.getvalue())
            origin = f"movies/aa/PACK-001/media/1/thumbnails/{offset}.jpg"
            thumbnails.append(
                MediaThumbnail.create(
                    media=media,
                    image=Image.create(origin=origin),
                    offset=offset,
                )
            )

    opened_packs: list[Path] = []
    real_zip_file = zipfile.ZipFile

    def spy_zip_file(file, *args, **kwargs):
        opened_packs.append(Path(file))
        return real_zip_file(file, *args, **kwargs)

    monkeypatch.setattr(zipfile, "ZipFile", spy_zip_file)

    stats = image_search_index_service.index_pending_images(
        store=_Store("thumbnail"),
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=_Embedder(),
    )

    assert opened_packs.count(pack_path) == 1
    assert (stats["processed_thumbnails"], stats["successful_thumbnails"], stats["failed_thumbnails"]) == (4, 4, 0)
    assert all(
        MediaThumbnail.get_by_id(t.id).image_search_index_status
        == MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
        for t in thumbnails
    )


def test_pending_image_count_avoids_joining_image_table_and_excludes_non_jav_thumbnails(
    test_db, monkeypatch, tmp_path
):
    from src.model import VideoItem

    _prepare_images(tmp_path, thumbnail_count=2, plot_count=3, cover_count=1)
    library = MediaLibrary.select().first()
    # 非 JAV 媒体即便残留 PENDING 缩略图也不计入图搜待索引数。
    non_jav_media = Media.create(
        video_item=VideoItem.create(title="non-jav"),
        library=library,
        file_name="non-jav.mp4",
    )
    MediaThumbnail.create(
        media=non_jav_media,
        image=Image.create(origin="videos/thumb-0.jpg"),
        offset=0,
        image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_PENDING,
    )
    # 已完成的剧情图与无封面的影片不计入。
    movie = Movie.create(movie_number="NOCOV-001", title="no cover")
    MoviePlotImage.create(
        movie=movie,
        image=Image.create(origin="movies/plot-done.jpg"),
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )

    executed_sql: list[str] = []
    real_execute_sql = test_db.execute_sql

    def spy_execute_sql(sql, *args, **kwargs):
        executed_sql.append(str(sql))
        return real_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(test_db, "execute_sql", spy_execute_sql)

    assert image_search_index_service._pending_image_count() == 6
    assert len(executed_sql) == 3
    assert all('"image"' not in sql.lower() for sql in executed_sql)


def test_reset_index_enables_and_restores_bulk_indexing_mode(
    test_db, monkeypatch, tmp_path
):
    class _BulkStore(_Store):
        def __init__(self, name: str) -> None:
            super().__init__(name)
            self.bulk_toggles: list[bool] = []

        def set_bulk_indexing_mode(self, enabled: bool) -> None:
            self.bulk_toggles.append(enabled)

    _thumbnails, _plots, _covers, paths = _prepare_images(
        tmp_path,
        thumbnail_count=1,
        plot_count=1,
        cover_count=1,
        status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS,
    )
    monkeypatch.setattr(
        image_search_index_service,
        "read_image_bytes",
        lambda origin: paths[origin].read_bytes(),
    )
    thumb_store = _BulkStore("thumb")
    plot_store = _BulkStore("plot")
    cover_store = _BulkStore("cover")

    stats = image_search_index_service.index_pending_images(
        reset=True,
        store=thumb_store,
        plot_store=plot_store,
        cover_store=cover_store,
        embedder=_Embedder(),
    )

    assert stats["succeeded"] == 3
    assert thumb_store.bulk_toggles == [True, False]
    assert plot_store.bulk_toggles == [True, False]
    assert cover_store.bulk_toggles == [True, False]


def test_has_pending_images_and_idle_run_short_circuits_without_progress_writes(
    test_db, tmp_path
):
    assert image_search_index_service.has_pending_images() is False

    progress: list[dict] = []
    stats = image_search_index_service.index_pending_images(
        store=_Store("thumbnail"),
        plot_store=_Store("plot"),
        cover_store=_Store("cover"),
        embedder=_Embedder(),
        progress_callback=progress.append,
    )
    assert stats["processed"] == 0 and stats["pending"] == 0
    assert progress == []

    _prepare_images(tmp_path, thumbnail_count=0, plot_count=0, cover_count=1)
    assert image_search_index_service.has_pending_images() is True


def test_reset_for_rebuild_interrupted_mid_batch_requires_rebuild(
    test_db, monkeypatch, tmp_path
):
    from src.model import ImageSearchIndexState

    _prepare_images(tmp_path, thumbnail_count=1, plot_count=1, cover_count=1)
    MediaThumbnail.update(
        image_search_index_status=MediaThumbnail.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    ).execute()
    MoviePlotImage.update(
        image_search_index_status=MoviePlotImage.IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    ).execute()
    Movie.update(
        cover_image_search_index_status=Movie.COVER_IMAGE_SEARCH_INDEX_STATUS_SUCCESS
    ).execute()
    ImageSearchIndexState.create(id=1, indexed_space_id="space-v1")

    call_count = 0
    real_batched_reset = image_search_index_service._batched_reset_by_id_range

    def flaky_batched_reset(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("db connection lost mid-reset")
        return real_batched_reset(*args, **kwargs)

    monkeypatch.setattr(
        image_search_index_service, "_batched_reset_by_id_range", flaky_batched_reset
    )

    with pytest.raises(RuntimeError, match="db connection lost mid-reset"):
        image_search_index_service._reset_for_rebuild(
            store=_Store("thumbnail"),
            plot_store=_Store("plot"),
            cover_store=_Store("cover"),
            embedder=_Embedder(),
        )

    status = image_search_index_service.get_index_space_status("space-v1")
    assert status.state == image_search_index_service.INDEX_SPACE_STATE_REBUILD_REQUIRED
    assert status.indexed_space_id is None


def test_idle_image_search_index_restores_qdrant_runtime_config(test_db):
    class _RestorableStore(_Store):
        def __init__(self, name: str):
            super().__init__(name)
            self.restore_calls = 0

        def restore_runtime_config(self) -> None:
            self.restore_calls += 1

    thumb_store = _RestorableStore("thumbnail")
    plot_store = _RestorableStore("plot")
    cover_store = _RestorableStore("cover")

    stats = image_search_index_service.index_pending_images(
        store=thumb_store,
        plot_store=plot_store,
        cover_store=cover_store,
        embedder=_Embedder(),
    )

    assert stats["processed"] == 0
    assert thumb_store.restore_calls == 1
    assert plot_store.restore_calls == 1
    assert cover_store.restore_calls == 1
