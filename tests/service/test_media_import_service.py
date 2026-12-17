from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from src.api.exception.errors import ApiError
from src.config.config import settings
from src.model import (
    DownloadClient,
    DownloadSubmissionRecord,
    DownloadTask,
    Media,
    MediaLibrary,
    MediaMediaTag,
    MediaTag,
    Movie,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    BrowseEntry,
    BrowsePage,
    ImportFile,
    ProviderOperationError,
    StagedMedia,
)
from src.schema.transfers.media_import import ImportBrowseRequest
from src.service.transfers.imports import provider_browse_service
from src.service.transfers.imports.import_service import (
    MediaImportService,
    MetadataImportResult,
)

SUBMISSION_HASH = "0123456789abcdef0123456789abcdef01234567"


def _source(
    name: str = "video.mp4",
    *,
    relative_path: str | None = None,
    size_bytes: int = 100,
    is_video: bool = True,
    source_ref: dict | None = None,
) -> ImportFile:
    return ImportFile(
        source_ref=source_ref or {"source": name},
        name=name,
        relative_path=relative_path or name,
        size_bytes=size_bytes,
        is_video=is_video,
    )


def _staged(**overrides) -> StagedMedia:
    defaults = {
        "storage_ref": {"target": "video.mp4"},
        "receipt": {"receipt": "video"},
        "size_bytes": 100,
        "duration_seconds": 60,
        "video_info": None,
        "resolution": None,
    }
    defaults.update(overrides)
    return StagedMedia(**defaults)


def _library(name: str = "import-library") -> MediaLibrary:
    return MediaLibrary.create(name=name, provider_key="test", provider_config={})


class _FakeStorage:
    """可组合假存储：按需注入回调，不依赖真实磁盘/插件 I/O。"""

    def __init__(
        self,
        sources: tuple[ImportFile, ...] = (),
        *,
        staged: StagedMedia | None = None,
        file_hash: str = "f" * 64,
        on_stage=None,
        on_finalize=None,
        on_abort=None,
        on_hash=None,
    ) -> None:
        self.sources = sources
        self.staged = staged or _staged()
        self.file_hash = file_hash
        self._on_stage = on_stage
        self._on_finalize = on_finalize
        self._on_abort = on_abort
        self._on_hash = on_hash
        self.staged_calls: list[dict] = []

    def scan_import_source(self, *, source_ref, progress_callback=None):
        return self.sources

    def stage_import_file(self, *, source, placement, source_disposition, operation_key):
        call = {
            "source": source,
            "placement": placement,
            "source_disposition": source_disposition,
            "operation_key": operation_key,
        }
        self.staged_calls.append(call)
        return self._on_stage(**call) if self._on_stage else self.staged

    def finalize_import(self, *, receipt):
        if self._on_finalize:
            self._on_finalize(receipt=receipt)

    def abort_import(self, *, receipt):
        if self._on_abort:
            self._on_abort(receipt=receipt)

    def compute_file_hash(self, *, media):
        return self._on_hash(media=media) if self._on_hash else self.file_hash


def _stub_metadata_batch(monkeypatch, movie_map: dict[str, Movie], requested=None):
    @contextmanager
    def _batch(_self, movie_numbers, *, thread_name_prefix="import-metadata"):
        if requested is not None:
            requested.extend(movie_numbers)
        yield {
            n: SimpleNamespace(
                result=lambda number=n: MetadataImportResult(
                    movie_number=number, movie_id=movie_map[number].id
                )
            )
            for n in movie_numbers
            if n in movie_map
        }

    monkeypatch.setattr(MediaImportService, "metadata_import_batch", _batch)


def _download_source(library: MediaLibrary, movie_number: str = "SNAP-001") -> DownloadTask:
    client = DownloadClient.create(
        name=f"{library.name}-client", library=library, provider_config={}
    )
    task = DownloadTask.create(
        client=client, name="download task", movie=movie_number,
        remote_id=f"task-{library.id}", state="completed",
        completed_source_ref={"source": "completed"},
    )
    DownloadSubmissionRecord.create(
        client_id=client.id, task_id=task.id, movie_number=movie_number,
        indexer_name="indexer-a", title="SNAP-001 1080p 中文字幕",
        release_title="SNAP-001 1080p", description="中文字幕 资源简介",
        source_uri=f"magnet:?xt=urn:btih:{SUBMISSION_HASH}",
        info_hash=SUBMISSION_HASH, state="submitted",
    )
    return task


def _overlap_error() -> ProviderOperationError:
    return ProviderOperationError(
        provider_key="local", operation="validate_import_source",
        code="invalid_config", safe_message="导入源与媒体库目录重叠", retryable=False,
    )


def test_import_empty_and_filtered_sources_never_stage(test_db, monkeypatch):
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 100)
    library = _library("filtered")

    empty = MediaImportService(
        provider=_FakeStorage(()), catalog_import_service=object()
    ).import_from_source({"source": "empty"}, library.id)
    assert (empty.imported_count, empty.skipped_count, empty.failed_count) == (0, 0, 0)

    storage = _FakeStorage(
        (
            _source("ABP-001.mp4", size_bytes=99, is_video=True),
            _source("readme.txt", size_bytes=4096, is_video=False),
            _source("SMBD-110.iso", size_bytes=4096, is_video=True),
        ),
        on_stage=lambda **_k: pytest.fail("filtered files must not be staged"),
    )
    filtered = MediaImportService(
        provider=storage, catalog_import_service=object()
    ).import_from_source({"source": "filtered"}, library.id)
    assert (filtered.imported_count, filtered.skipped_count, filtered.failed_count) == (0, 3, 0)
    assert [i["reason"] for i in filtered.failed_files] == [
        "file_too_small", "unsupported_format", "unsupported_format"
    ]
    assert all(i["kind"] == "skipped" for i in filtered.failed_files)

    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    unparseable = _source(
        "release-without-number.mp4",
        relative_path="release/release-without-number.mp4",
        source_ref={"id": "opaque-file"},
    )
    failed = MediaImportService(
        provider=_FakeStorage((unparseable,), on_stage=lambda **_k: pytest.fail("must not stage")),
        catalog_import_service=object(),
    ).import_from_source({"id": "dir"}, library.id, media_kind="jav")
    assert failed.failed_count == 1
    assert failed.failed_files[0]["source_ref"] == {"id": "opaque-file"}
    assert failed.failed_files[0]["reason"] == "movie_number_not_found"


@pytest.mark.parametrize(
    ("scanned_files", "expected_mismatched"),
    [
        ((_source("QR-1024.jpg", is_video=False), _source("TEST-001.mp4"), _source("TEST-002.mp4")), ["TEST-002.mp4"]),
        ((_source("sample video no number.mp4"),), []),
    ],
)
def test_jav_target_movie_number_filters_mismatch_and_falls_back(
    test_db, monkeypatch, scanned_files, expected_mismatched
):
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    library = _library("target-movie")
    movie = Movie.create(movie_number="TEST-001", title="target")
    requested, events = [], []
    _stub_metadata_batch(monkeypatch, {"TEST-001": movie}, requested=requested)

    result = MediaImportService(
        provider=_FakeStorage(scanned_files), catalog_import_service=object()
    ).import_from_source(
        {"source": "dir"}, library.id, media_kind="jav",
        target_movie_number="TEST-001", progress_callback=events.append,
    )

    assert requested == ["TEST-001"]
    assert (result.imported_count, result.failed_count) == (1, 0)
    assert [
        i["relative_path"] for i in result.failed_files if i["reason"] == "target_movie_number_mismatch"
    ] == expected_mismatched
    if expected_mismatched:
        scan_event = next(e for e in events if e.get("event") == "scan_complete")
        assert scan_event["summary_patch"]["skipped_count"] == len(expected_mismatched)


def test_jav_target_movie_number_preserves_numeric_prefix_on_import(
    test_db, monkeypatch
):
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    library = _library("target-prefixed")
    movie = Movie.create(movie_number="300MIUM-1482", title="prefixed target")
    requested: list[str] = []
    _stub_metadata_batch(monkeypatch, {"300MIUM-1482": movie}, requested=requested)

    result = MediaImportService(
        provider=_FakeStorage((_source("300MIUM-1482.mp4"),)),
        catalog_import_service=object(),
    ).import_from_source(
        {"source": "dir"},
        library.id,
        media_kind="jav",
        target_movie_number="300MIUM-1482",
    )

    assert requested == ["300MIUM-1482"]
    assert (result.imported_count, result.failed_count) == (1, 0)
    assert Media.select().get().movie.movie_number == "300MIUM-1482"


def test_import_source_identity_dedupe_persistence_and_fallback(test_db):
    library = _library("identity")
    observed_during_finalize: list[str | None] = []

    class IdentityStorage(_FakeStorage):
        def get_import_source_identity(self, *, source):
            return "provider-origin-v1"

    # 首次导入：source_identity 只在 finalize 完成后才写库。
    first = MediaImportService(
        provider=IdentityStorage(
            (_source(),),
            on_finalize=lambda *, receipt: observed_during_finalize.append(
                Media.select().get().import_source_identity
            ),
        ),
        catalog_import_service=object(),
    ).import_from_source({"source": "dir"}, library.id, media_kind="video")
    assert first.imported_count == 1
    assert observed_during_finalize == [None]
    assert Media.select().get().import_source_identity == "provider-origin-v1"

    # 重复导入同 source_identity：在 stage 前直接跳过。
    skipped = MediaImportService(
        provider=IdentityStorage((_source(),), on_stage=lambda **_k: pytest.fail("must not stage")),
        catalog_import_service=object(),
    ).import_from_source({"source": "dir"}, library.id, media_kind="video")
    assert (skipped.imported_count, skipped.skipped_count, skipped.failed_count) == (0, 1, 0)
    assert [(i["reason"], i["kind"]) for i in skipped.failed_files] == [("already_indexed_path", "skipped")]

    # 无 source_identity 能力的存储照常导入。
    no_cap = MediaImportService(
        provider=_FakeStorage((_source("second.mp4"),)), catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, media_kind="video")
    assert no_cap.imported_count == 1 and Media.select().count() == 2

    # source_identity 查询异常时回落到逐文件处理，不阻塞其它文件。
    missing, available = _source("missing.mp4"), _source("available.mp4")

    class FlakyIdentityStorage(_FakeStorage):
        def get_import_source_identity(self, *, source):
            if source == missing:
                raise ProviderOperationError(
                    provider_key="test", operation="get_import_source_identity",
                    code="source_not_found", safe_message="missing",
                )
            return "provider-available-v1"

    def stage_or_fail(*, source, **_k):
        if source == missing:
            raise ProviderOperationError(
                provider_key="test", operation="stage_import_file",
                code="source_not_found", safe_message="missing",
            )
        return _staged()

    flaky = FlakyIdentityStorage((missing, available), on_stage=stage_or_fail)
    fallback = MediaImportService(
        provider=flaky, catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, media_kind="video")
    assert [c["source"] for c in flaky.staged_calls] == [missing, available]
    assert (fallback.imported_count, fallback.failed_count) == (1, 1)


@pytest.mark.parametrize("media_kind", ["jav", "video"])
@pytest.mark.parametrize("failure_at", [None, "write", "finalize"])
def test_import_preserves_finalize_and_abort_contract(
    test_db, monkeypatch, media_kind, failure_at
):
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    library = _library("lifecycle")
    movie = Movie.create(movie_number="TEST-001", title="test")
    _stub_metadata_batch(monkeypatch, {"TEST-001": movie})
    events, finalize_subscribed, staged = [], [], _staged()

    def on_stage(**kwargs):
        assert kwargs["source_disposition"] == "keep"
        events.append("stage")
        return staged

    def on_hash(*, media):
        events.append("write")
        if failure_at == "write":
            raise RuntimeError("write_failed")
        return "f" * 64

    def on_finalize(*, receipt):
        assert receipt == staged.receipt and Media.select().count() == 1
        events.append("finalize")
        finalize_subscribed.append(Movie.get_by_id(movie.id).is_subscribed)
        if failure_at == "finalize":
            raise RuntimeError("finalize_failed")

    def on_abort(*, receipt):
        assert receipt == staged.receipt
        assert Media.select().count() == 0 and VideoItem.select().count() == 0
        events.append("abort")

    storage = _FakeStorage(
        (_source("TEST-001.mp4"),), staged=staged,
        on_stage=on_stage, on_hash=on_hash, on_finalize=on_finalize, on_abort=on_abort,
    )
    service = MediaImportService(provider=storage, catalog_import_service=object())
    if failure_at == "finalize":
        with pytest.raises(RuntimeError, match="finalize_failed"):
            service.import_from_source({"source": "dir"}, library.id, media_kind=media_kind)
        assert events == ["stage", "write", "finalize"] and Media.select().count() == 1
    else:
        result = service.import_from_source({"source": "dir"}, library.id, media_kind=media_kind)
        if failure_at == "write":
            assert (result.imported_count, result.failed_count) == (0, 1)
            assert events == ["stage", "write", "abort"]
        else:
            assert (result.imported_count, result.failed_count) == (1, 0)
            assert events == ["stage", "write", "finalize"]

    stored = Movie.get_by_id(movie.id)
    if media_kind == "jav" and failure_at is None:
        assert finalize_subscribed == [False]
        assert stored.is_subscribed is True and stored.subscribed_at is not None
    else:
        assert stored.is_subscribed is False


def test_import_survives_subscription_failure_for_blacklisted_movie(test_db, monkeypatch):
    from src.service.catalog import movie_subscription_service

    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    library = _library("blacklisted-sub")
    movie = Movie.create(movie_number="TEST-001", title="test", is_blacklisted=True)
    _stub_metadata_batch(monkeypatch, {"TEST-001": movie})
    monkeypatch.setattr(
        movie_subscription_service, "set_subscription",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("subscribe failed")),
    )

    result = MediaImportService(
        provider=_FakeStorage((_source("TEST-001.mp4"),)), catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, media_kind="jav")
    assert (result.imported_count, result.failed_count) == (1, 0)
    assert Media.select().count() == 1 and Movie.get_by_id(movie.id).is_subscribed is False


@pytest.mark.parametrize("mode", ["import", "retry"])
def test_source_validation_runs_before_scan_or_staging(test_db, mode):
    library = _library(f"validate-{mode}")
    calls: list[str] = []

    class ValidatingStorage(_FakeStorage):
        def validate_import_source(self, *, source_ref, source_disposition):
            calls.append(f"validate:{source_disposition}")
            raise _overlap_error()

        def scan_import_source(self, *, source_ref, progress_callback=None):
            calls.append("scan")
            return (_source(),)

    service = MediaImportService(
        provider=ValidatingStorage(on_stage=lambda **_k: calls.append("stage")),
        catalog_import_service=object(),
    )
    with pytest.raises(ApiError) as caught:
        if mode == "import":
            service.import_from_source({"kind": "overlap"}, library.id, media_kind="video")
        else:
            service.retry_failed_file(
                {
                    "source_ref": {"kind": "overlap"}, "name": "ABC-001.mp4",
                    "relative_path": "release/ABC-001.mp4", "size_bytes": 100,
                    "is_video": True, "media_kind": "jav", "library_id": library.id,
                    "source_disposition": "keep",
                },
                "plugin:demo:ABC-001", operation_key="retry-operation",
            )
    assert caught.value.status_code == 422 and caught.value.code == "provider_invalid_config"
    assert calls == ["validate:keep"]


def test_in_place_import_passes_disposition_and_checks_capability(test_db, monkeypatch):
    library = _library("in-place")

    class InPlaceStorage(_FakeStorage):
        supports_in_place_import = True

        def get_import_source_identity(self, *, source):
            return "in-place-origin-v1"

    storage = InPlaceStorage((_source(),))
    result = MediaImportService(
        provider=storage, catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, media_kind="video", source_disposition="in_place")
    assert result.imported_count == 1
    assert storage.staged_calls[0]["source_disposition"] == "in_place"
    assert Media.select().get().import_source_identity == "in-place-origin-v1"

    with pytest.raises(ApiError) as caught:
        MediaImportService(
            provider=_FakeStorage((_source("other.mp4"),)), catalog_import_service=object()
        ).import_from_source({"source": "dir"}, library.id, media_kind="video", source_disposition="in_place")
    assert caught.value.status_code == 422 and caught.value.code == "in_place_import_unsupported"

    bundle_storage = _FakeStorage((_source("bundle.mp4"),))
    monkeypatch.setattr(MediaImportService, "_storage", lambda self, _lib: bundle_storage)
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "supports_in_place_import", lambda _key: True)
    bundle_result = MediaImportService(catalog_import_service=object()).import_from_source(
        {"source": "dir"}, library.id, media_kind="video", source_disposition="in_place"
    )
    assert bundle_result.imported_count == 1
    assert bundle_storage.staged_calls[0]["source_disposition"] == "in_place"


@pytest.mark.parametrize(("provider_resolution", "expected_resolution"), [("720X1280", "720x1280"), ("not-a-resolution", None), (None, None)])
def test_import_persists_file_hash_video_info_resolution_and_empty_manual_snapshot(
    test_db, provider_resolution, expected_resolution
):
    library = _library("hash-res")
    video_info = {"video": {"codec_name": "hevc", "bit_rate": 9000000}}
    staged = _staged(size_bytes=123, video_info=video_info, resolution=provider_resolution)
    file_hash = "media-file-hash-v1:" + "a" * 40
    seen_handles = []
    storage = _FakeStorage(
        (_source("clip.mp4", size_bytes=123),), staged=staged,
        on_hash=lambda *, media: (seen_handles.append(media), file_hash)[1],
    )

    result = MediaImportService(
        provider=storage, catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, media_kind="video")

    assert result.imported_count == 1
    persisted = Media.select().get()
    assert (persisted.file_hash, persisted.video_info, persisted.resolution) == (file_hash, video_info, expected_resolution)
    assert seen_handles[0].media_id == persisted.id and seen_handles[0].storage_ref == staged.storage_ref
    assert (persisted.release_title, persisted.release_description, persisted.source_indexer, persisted.info_hash, persisted.download_task_id) == (None, None, None, None, None)
    assert not MediaMediaTag.select().exists()


def test_download_task_import_persists_source_snapshot_and_tags(test_db, monkeypatch):
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 0)
    library = _library("snapshot-dl")
    movie = Movie.create(movie_number="SNAP-001", title="snapshot")
    task = _download_source(library, "SNAP-001")
    MediaTag.create(name="中文字幕", include_terms=["中文字幕"], exclude_terms=[], enabled=True)
    _stub_metadata_batch(monkeypatch, {"SNAP-001": movie})

    result = MediaImportService(
        provider=_FakeStorage((_source("SNAP-001.mp4"),)), catalog_import_service=object()
    ).import_from_source({"source": "dir"}, library.id, download_task_id=task.id)

    assert result.imported_count == 1
    media = Media.get()
    assert (media.release_title, media.release_description, media.source_indexer, media.info_hash, media.download_task_id) == (
        "SNAP-001 1080p", "中文字幕 资源简介", "indexer-a", SUBMISSION_HASH, task.id
    )
    assert MediaMediaTag.get().tag.name == "中文字幕"


def test_retry_failed_file_restores_snapshot_places_media_and_checks_in_place(test_db, monkeypatch):
    library = _library("retry")
    movie = Movie.create(movie_number="ABC-001", title="selected movie")
    task = _download_source(library, "ABC-001")
    events, finalize_subscribed = [], []
    staged = _staged(storage_ref={"stored": "media"}, receipt={"receipt": "retry"})
    storage = _FakeStorage(
        staged=staged,
        on_stage=lambda **_k: (events.append("stage"), staged)[1],
        on_hash=lambda **_k: (events.append("write"), "f" * 64)[1],
        on_finalize=lambda *, receipt: (
            events.append("finalize"),
            finalize_subscribed.append(Movie.get_by_id(movie.id).is_subscribed),
        ),
    )
    monkeypatch.setattr(
        "src.service.transfers.imports.metadata_search_service.fetch_candidate",
        lambda _cid: nullcontext((SimpleNamespace(movie_number="ABC-001"), {"plugin_id": "demo"})),
    )
    captured_force: list[bool] = []
    failure_item = {
        "source_ref": {"file": "opaque-file"}, "name": "ABC-001.mp4",
        "relative_path": "release/ABC-001.mp4", "size_bytes": 100,
        "is_video": True, "media_kind": "jav", "library_id": library.id,
        "source_disposition": "keep", "download_task_id": task.id,
    }

    result = MediaImportService(
        provider=storage,
        catalog_import_service=SimpleNamespace(
            import_movie=lambda _d, _s, force_subscribed=False: (captured_force.append(force_subscribed), (movie, False))[1]
        ),
    ).retry_failed_file(failure_item, "plugin:demo:ABC-001", operation_key="retry-operation")

    media = Media.get_by_id(result["media_id"])
    assert result["movie_id"] == movie.id and events == ["stage", "write", "finalize"]
    assert storage.staged_calls[0]["placement"].relative_path == "jav/ABC-001/ABC-001.mp4"
    assert storage.staged_calls[0]["operation_key"] == "retry-operation"
    assert captured_force == [False] and finalize_subscribed == [False]
    assert Movie.get_by_id(movie.id).is_subscribed is True
    assert (media.release_title, media.source_indexer, media.info_hash, media.download_task_id) == (
        "SNAP-001 1080p", "indexer-a", SUBMISSION_HASH, task.id
    )

    with pytest.raises(ApiError) as exc:
        MediaImportService(provider=_FakeStorage(), catalog_import_service=object()).retry_failed_file(
            {**failure_item, "source_disposition": "in_place"},
            "plugin:demo:ABC-001", operation_key="retry-in-place",
        )
    assert exc.value.code == "in_place_import_unsupported"


def test_provider_browse_uses_host_video_extension_whitelist(test_db, monkeypatch):
    library = _library("browse")
    page = BrowsePage(
        entries=(
            BrowseEntry({}, "video.mp4", "file", 1, None, False),
            BrowseEntry({}, "disc.iso", "file", 1, None, True),
        ),
        next_cursor=None,
    )
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _lib: SimpleNamespace(browse=lambda **_k: page)
    )

    result = provider_browse_service.browse(ImportBrowseRequest(library_id=library.id))
    assert [entry.is_video for entry in result.entries] == [True, False]


def test_import_from_source_flushes_failed_files_on_unexpected_mid_loop_exception(
    test_db, monkeypatch
):
    from src.config.config import settings

    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 10)
    library = _library("mid-loop-crash")
    storage = _FakeStorage(
        sources=(
            _source("unknown-video.mp4", size_bytes=100),
            _source("ABC-001.mp4", size_bytes=100),
        )
    )
    service = MediaImportService(provider=storage, catalog_import_service=object())
    monkeypatch.setattr(
        service,
        "_import_single_video",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("unexpected crash")),
    )
    progress_events: list[dict] = []

    with pytest.raises(RuntimeError, match="unexpected crash"):
        service.import_from_source(
            {"path": "/src"},
            library.id,
            progress_callback=progress_events.append,
        )

    assert progress_events[-1]["event"] == "import_failed"
    assert progress_events[-1]["force"] is True
    failed_files = progress_events[-1]["summary_patch"]["failed_files"]
    assert len(failed_files) == 1
    assert failed_files[0]["name"] == "unknown-video.mp4"


def test_import_persists_normalized_staged_content_hashes(test_db, monkeypatch):
    from src.config.config import settings

    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 10)
    library = _library("staged-hashes")
    movie = Movie.create(movie_number="HASH-001", title="HASH-001")
    _stub_metadata_batch(monkeypatch, {"HASH-001": movie})

    storage = _FakeStorage(
        sources=(_source("HASH-001.mp4", size_bytes=100),),
        staged=_staged(
            content_md5="ABCDEF0123456789ABCDEF0123456789",
            content_sha1="1234567890ABCDEF1234567890ABCDEF12345678",
            content_gcid="abcdef0123456789abcdef0123456789abcdef01",
        ),
    )
    result = MediaImportService(provider=storage, catalog_import_service=object()).import_from_source(
        {"path": "/src"}, library.id
    )

    assert result.imported_count == 1
    media = Media.get(Media.movie == movie.movie_number)
    assert media.content_md5 == "abcdef0123456789abcdef0123456789"
    assert media.content_sha1 == "1234567890abcdef1234567890abcdef12345678"
    assert media.content_gcid == "ABCDEF0123456789ABCDEF0123456789ABCDEF01"

