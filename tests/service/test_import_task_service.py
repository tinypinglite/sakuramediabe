from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from src.api.exception.errors import ApiError
from src.common.media_import_status import (
    IMPORT_STATUS_COMPLETED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_SKIPPED,
)
from src.i18n.locale import LanguageState, reset_language_state, set_language_state
from src.model import (
    BackgroundTaskRun,
    DownloadClient,
    DownloadTask,
    MediaLibrary,
    SystemNotification,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ProviderOperationError,
    ProviderUnavailableError,
)
from src.schema.transfers.media_import import (
    ImportMetadataSearchResponse,
    ImportRequest,
    ImportResult,
)
from src.service.system import task_queue_service
from src.service.transfers.imports import task_service as import_task_service


@contextmanager
def _language(locale: str):
    token = set_language_state(LanguageState(header_language=locale))
    try:
        yield
    finally:
        reset_language_state(token)


def _make_download_task(
    *,
    library: MediaLibrary | None = None,
    client: DownloadClient | None = None,
    movie: str = "TEST-001",
    remote_id: str = "remote-1",
    import_status: str = "running",
    source_ref: dict | None = None,
) -> tuple[MediaLibrary, DownloadClient, DownloadTask]:
    if library is None:
        library = MediaLibrary.create(
            name=f"lib-{remote_id}", provider_key="test", provider_config={}
        )
    if client is None:
        client = DownloadClient.create(
            name=f"client-{remote_id}", library=library, provider_config={}
        )
    task = DownloadTask.create(
        client=client,
        name=movie,
        movie=movie,
        remote_id=remote_id,
        state="completed",
        completed_source_ref=source_ref or {"source": movie},
        import_status=import_status,
    )
    return library, client, task


def _failure_item(library_id: int, item_id: str = "failure-1", **overrides) -> dict:
    item = {
        "id": item_id,
        "path": "release/no-number.mp4",
        "name": "no-number.mp4",
        "relative_path": "release/no-number.mp4",
        "size_bytes": 100,
        "is_video": True,
        "reason": "movie_number_not_found",
        "detail": "无法从文件名识别番号",
        "kind": "file",
        "source_ref": {"file": "opaque-file-ref"},
        "library_id": library_id,
        "media_kind": "jav",
        "source_disposition": "keep",
        "state": "pending",
        "retry_task_run_id": None,
        "resolved_movie_id": None,
        "resolved_media_id": None,
        "last_retry_error": None,
    }
    item.update(overrides)
    return item


@pytest.mark.parametrize(
    ("import_result", "expected_status", "expect_notice"),
    [
        (
            ImportResult(
                imported_count=1,
                failed_count=1,
                new_playable_movies=[{"movie_id": 1, "movie_number": "TEST-001"}],
            ),
            "failed",
            True,
        ),
        (ImportResult(imported_count=0, skipped_count=2, failed_count=0), IMPORT_STATUS_SKIPPED, False),
        (ImportResult(imported_count=1, failed_count=0), IMPORT_STATUS_COMPLETED, False),
    ],
)
def test_execute_single_updates_download_status_and_notifies(
    test_db, monkeypatch, import_result, expected_status, expect_notice
):
    library, _, task = _make_download_task()
    task_run = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="import",
        trigger_type="internal",
        state="running",
    )
    monkeypatch.setattr(
        "src.service.transfers.imports.import_service.MediaImportService.import_from_source",
        lambda *_a, **_k: import_result,
    )

    summary = import_task_service.execute(
        SimpleNamespace(progress_callback=None, task_run_id=task_run.id),
        {
            "media_kind": "jav",
            "library_id": library.id,
            "source_ref": {"source": "TEST-001"},
            "download_task_id": task.id,
        },
    )

    assert summary["failed_count"] == import_result.failed_count
    assert summary["skipped_count"] == import_result.skipped_count
    assert DownloadTask.get_by_id(task.id).import_status == expected_status
    notices = list(SystemNotification.select())
    assert len(notices) == (1 if expect_notice else 0)
    if expect_notice:
        assert notices[0].related_task_run_id == task_run.id


@pytest.mark.parametrize("has_new_movies", [False, True])
def test_execute_batch_isolates_failures_tracks_progress_and_dedupes_notice(
    test_db, monkeypatch, has_new_movies
):
    library = MediaLibrary.create(name="batch", provider_key="test", provider_config={})
    client = DownloadClient.create(name="client", library=library, provider_config={})
    tasks = [
        _make_download_task(
            library=library,
            client=client,
            movie=f"TEST-00{idx}",
            remote_id=f"batch-{idx}",
            import_status="pending",
            source_ref={"id": idx},
        )[2]
        for idx in (1, 2, 3)
    ]
    task_run = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="batch",
        trigger_type="internal",
        state="running",
    )
    progress = []

    def import_source(_self, source_ref, *_args, **_kwargs):
        idx = source_ref["id"]
        if idx == 2:
            raise RuntimeError("one_task_failed")
        movies = (
            [{"movie_number": "TEST-001"}, {"movie_number": f"TEST-{idx + 1:03d}"}]
            if has_new_movies
            else []
        )
        return ImportResult(imported_count=2 if has_new_movies else 1, new_playable_movies=movies)

    monkeypatch.setattr(
        "src.service.transfers.imports.import_service.MediaImportService.import_from_source",
        import_source,
    )

    summary = import_task_service.execute(
        SimpleNamespace(
            task_run_id=task_run.id,
            progress_callback=None,
            emit=lambda **payload: progress.append(payload),
        ),
        {
            "library_id": library.id,
            "download_tasks": [
                {
                    "download_task_id": t.id,
                    "media_kind": "jav",
                    "library_id": library.id,
                    "source_ref": t.completed_source_ref,
                    "source_disposition": "keep",
                }
                for t in tasks
            ],
        },
    )

    assert [item["current"] for item in progress] == [0, 1, 2, 3]
    assert (summary["download_task_count"], summary["processed_download_task_count"], summary["failed_download_task_count"]) == (3, 3, 1)
    assert [DownloadTask.get_by_id(t.id).import_status for t in tasks] == [
        IMPORT_STATUS_COMPLETED,
        "failed",
        IMPORT_STATUS_COMPLETED,
    ]
    notices = list(SystemNotification.select())
    if has_new_movies:
        assert len(notices) == 1 and "3" in notices[0].content
        assert notices[0].related_task_run_id == task_run.id
    else:
        assert notices == []


def test_new_media_reminder_reads_id_key_and_follows_language(test_db):
    with _language("en"):
        english = import_task_service.create_new_media_reminder(
            movie_items=[{"id": 42, "movie_number": "ABC-002", "title": "demo"}]
        )
    assert english is not None
    assert (english.related_resource_type, english.related_resource_id) == ("movie", 42)
    assert english.title == "New movies are ready to play"
    assert english.content == "1 new movie added"


def test_recover_interrupted_downloads_resets_running_downloads_and_interrupted_retries(
    test_db,
):
    library = MediaLibrary.create(name="recovery", provider_key="test", provider_config={})
    client = DownloadClient.create(name="client", library=library, provider_config={})
    expected = {}
    for index, (task_key, run_state, import_status) in enumerate(
        [
            ("library_import", "failed", "running"),
            ("library_import", "failed", "completed"),
            ("library_import", "failed", "failed"),
            ("library_import", "failed", "skipped"),
            ("library_import", "running", "running"),
            ("library_import", "pending", "running"),
            ("library_import", "completed", "running"),
            ("other_task", "failed", "running"),
        ]
    ):
        run = BackgroundTaskRun.create(
            task_key=task_key, task_name="import", trigger_type="internal", state=run_state
        )
        task = DownloadTask.create(
            client=client, name=str(index), remote_id=str(index), movie="TEST-001",
            state="completed", import_status=import_status, import_task_run=run,
        )
        expected[task.id] = "pending" if index == 0 else import_status

    # 同时验证仅恢复因重启中断的失败项重试，不动仍在排队的重试项。
    failed_item_1 = _failure_item(library.id, "failure-1")
    failed_item_2 = _failure_item(library.id, "failure-2")
    parent_run = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="import",
        trigger_type="manual",
        state="failed",
        result_summary={"failed_files": [failed_item_1, failed_item_2]},
    )
    interrupted_retry = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="retry",
        trigger_type="manual",
        state="failed",
        error_message="任务执行进程重启，执行已中断",
        params={"mode": "retry_failed_file", "original_task_run_id": parent_run.id, "failure_item_id": "failure-1"},
    )
    active_retry = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="retry",
        trigger_type="manual",
        state="pending",
        params={"mode": "retry_failed_file", "original_task_run_id": parent_run.id, "failure_item_id": "failure-2"},
    )
    failed_item_1.update({"state": "queued", "retry_task_run_id": interrupted_retry.id})
    failed_item_2.update({"state": "queued", "retry_task_run_id": active_retry.id})
    parent_run.result_summary = {"failed_files": [failed_item_1, failed_item_2]}
    parent_run.save(only=[BackgroundTaskRun.result_summary])

    assert import_task_service.recover_interrupted_downloads() == 1
    assert {task.id: task.import_status for task in DownloadTask.select()} == expected
    restored = {
        c["id"]: c for c in BackgroundTaskRun.get_by_id(parent_run.id).result_summary["failed_files"]
    }
    assert restored["failure-1"]["state"] == "pending"
    assert restored["failure-1"]["last_retry_error"] == "任务执行进程重启，执行已中断"
    assert restored["failure-2"]["state"] == "queued"
    assert import_task_service.recover_interrupted_downloads() == 0


def test_enqueue_queues_same_library_and_rejects_busy_download_task(test_db):
    library, _, task = _make_download_task(
        remote_id="busy-import",
        import_status=IMPORT_STATUS_PENDING,
        source_ref={"version": 1, "kind": "cloud115_dir", "cid": "1"},
    )
    dl_req = ImportRequest(media_kind="jav", library_id=library.id, source_ref=task.completed_source_ref)
    first = import_task_service.enqueue(
        dl_req, download_task_id=task.id, allowed_download_statuses={IMPORT_STATUS_PENDING}
    )
    second = import_task_service.enqueue(
        ImportRequest(media_kind="video", library_id=library.id, source_ref={"relative_path": "b.mp4"})
    )

    assert first.state == second.state == "pending"
    claimed = task_queue_service.claim_next(include_task_keys={import_task_service.IMPORT_TASK_KEY})
    assert claimed is not None and claimed.id == first.task_run_id
    assert task_queue_service.claim_next(include_task_keys={import_task_service.IMPORT_TASK_KEY}) is None

    with pytest.raises(ApiError) as caught:
        import_task_service.enqueue(
            dl_req, download_task_id=task.id, allowed_download_statuses={IMPORT_STATUS_PENDING}
        )
    assert caught.value.status_code == 409
    assert caught.value.code == "download_task_import_conflict"
    assert DownloadTask.get_by_id(task.id).import_status == "running"


class _OverlapStorage:
    def validate_import_source(self, *, source_ref, source_disposition):
        raise ProviderOperationError(
            provider_key="local",
            operation="validate_import_source",
            code="invalid_config",
            safe_message="导入源与媒体库目录重叠",
            retryable=False,
        )


@pytest.mark.parametrize(("mode", "with_download_task"), [("overlap", False), ("overlap", True), ("build_error", False)])
def test_enqueue_validation_rejections_leave_no_task_run(
    test_db, monkeypatch, mode, with_download_task
):
    def factory(_handle):
        if mode == "overlap":
            return _OverlapStorage()
        raise ProviderOperationError(
            provider_key="test", operation="build_storage", code="invalid_config",
            safe_message="配置无效", retryable=False,
        )

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", factory)
    source_ref = {"kind": "manual_source", "relative_path": "media"}
    if with_download_task:
        library, _, task = _make_download_task(
            remote_id="overlap-dl", import_status=IMPORT_STATUS_PENDING, source_ref=source_ref
        )
        kwargs = {"download_task_id": task.id, "allowed_download_statuses": {IMPORT_STATUS_PENDING}}
        media_kind = "jav"
    else:
        library = MediaLibrary.create(name=f"reject-{mode}", provider_key="test", provider_config={})
        task, kwargs, media_kind = None, {}, "video"

    with pytest.raises(ApiError) as caught:
        import_task_service.enqueue(
            ImportRequest(media_kind=media_kind, library_id=library.id, source_ref=source_ref),
            **kwargs,
        )
    assert caught.value.status_code == 422 and caught.value.code == "provider_invalid_config"
    assert BackgroundTaskRun.select().count() == 0
    if task is not None:
        assert DownloadTask.get_by_id(task.id).import_status == IMPORT_STATUS_PENDING


@pytest.mark.parametrize("mode", ["no_capability", "provider_unavailable"])
def test_enqueue_allows_provider_without_validation_or_uninstalled(test_db, monkeypatch, mode):
    library = MediaLibrary.create(name=f"allow-{mode}", provider_key="test", provider_config={})
    if mode == "no_capability":
        monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: SimpleNamespace())
    else:
        def unavailable(_handle):
            raise ProviderUnavailableError("test")

        monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", unavailable)

    response = import_task_service.enqueue(
        ImportRequest(media_kind="video", library_id=library.id, source_ref={"relative_path": "video.mp4"})
    )
    assert response.state == "pending" and BackgroundTaskRun.select().count() == 1


def test_failed_items_list_search_and_retry_execution(test_db, monkeypatch):
    library = MediaLibrary.create(name="failed-items", provider_key="test", provider_config={})
    searchable = _failure_item(library.id, "failure-1")
    skipped = _failure_item(library.id, "failure-2", reason="file_too_small", kind="skipped")
    task = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="JAV媒体库导入",
        trigger_type="manual",
        state="failed",
        result_summary={"failed_files": [searchable, skipped]},
    )

    resources = import_task_service.list_failed_items(task.id)
    assert [r.id for r in resources] == ["failure-1", "failure-2"]
    assert [r.can_manual_search for r in resources] == [True, False]
    assert "source_ref" not in resources[0].model_dump()

    with pytest.raises(ApiError) as exc_info:
        import_task_service.search_failed_item(task.id, "failure-2", "ABC-001")
    assert exc_info.value.code == "failed_item_search_unavailable"

    expected_search = ImportMetadataSearchResponse(movie_number="ABC-001")
    seen_numbers = []
    monkeypatch.setattr(
        "src.service.transfers.imports.metadata_search_service.search_by_number",
        lambda num: (seen_numbers.append(num) or expected_search),
    )
    assert import_task_service.search_failed_item(task.id, "failure-1", "ABC-001") is expected_search
    assert seen_numbers == ["ABC-001"]

    retry_calls = []

    def retry_failed_file(_service, failure_item, candidate_id, *, operation_key):
        retry_calls.append((failure_item, candidate_id, operation_key))
        return {
            "imported_count": 1, "skipped_count": 0, "failed_count": 0,
            "new_playable_movies": [], "created_video_ids": [33], "movie_id": 11, "media_id": 22,
        }

    monkeypatch.setattr(
        "src.service.transfers.imports.import_service.MediaImportService.retry_failed_file",
        retry_failed_file,
    )
    monkeypatch.setattr(
        "src.service.catalog.plugin_sources.MetadataSourceService.is_plugin_enabled",
        lambda _plugin_id: True,
    )

    accepted = import_task_service.enqueue_failed_item_retry(task.id, "failure-1", "plugin:demo:ABC-001")
    retry_run = BackgroundTaskRun.get_by_id(accepted.task_run_id)
    assert retry_run.params["mode"] == "retry_failed_file"
    assert retry_run.params["failure_item"]["source_ref"] == {"file": "opaque-file-ref"}
    assert BackgroundTaskRun.get_by_id(task.id).result_summary["failed_files"][0]["state"] == "queued"

    result = import_task_service.execute(
        SimpleNamespace(task_run_id=retry_run.id, emit=lambda **_kwargs: None),
        retry_run.params,
    )
    assert result["movie_id"] == 11 and len(retry_calls) == 1
    assert retry_calls[0][2].startswith(f"task:{retry_run.id}:")
    resolved = BackgroundTaskRun.get_by_id(task.id).result_summary["failed_files"][0]
    assert (resolved["state"], resolved["resolved_movie_id"], resolved["resolved_media_id"]) == ("resolved", 11, 22)
