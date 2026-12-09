from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.api.exception.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.model import (
    DownloadClient,
    DownloadSubmissionRecord,
    DownloadTask,
    Indexer,
    IndexerDownloadClient,
    MediaLibrary,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ConfigField,
    ImportFile,
    ProviderDiagnosticCheck,
    ProviderDiagnosticReport,
    RemoteDownloadTask,
)
from src.schema.transfers.downloads import (
    DownloadClientCreateRequest,
    DownloadClientTestRequest,
    DownloadClientUpdateRequest,
    DownloadRequestCreateRequest,
)
from src.service.transfers.downloads import (
    client_config_service,
    request_service,
    sync_service,
    task_service,
)
from src.service.transfers.downloads.common import validate_remote_download_task
from src.service.transfers.downloads.sync_service import (
    PROGRESS_PERSIST_MIN_DELTA,
    REMOTE_MISS_CONFIRM_SECONDS,
    TASK_TIMEOUT_SECONDS,
)
from src.service.transfers.imports import import_service


@pytest.fixture(autouse=True)
def _reset_sync_miss_tracker():
    sync_service.reset_remote_miss_tracker()
    yield
    sync_service.reset_remote_miss_tracker()


def _make_library_and_client(
    *,
    library_name: str = "library",
    client_name: str = "client",
    provider_key: str = "demo",
    provider_config: dict | None = None,
) -> tuple[MediaLibrary, DownloadClient]:
    library = MediaLibrary.create(
        name=library_name, provider_key=provider_key, provider_config={}
    )
    client = DownloadClient.create(
        name=client_name, library=library, provider_config=provider_config or {}
    )
    return library, client


def _task(
    client: DownloadClient,
    remote_id: str,
    *,
    state: str = "downloading",
    progress: float = 0,
    import_status: str = "pending",
    **overrides,
) -> DownloadTask:
    values = {
        "client": client,
        "remote_id": remote_id,
        "name": remote_id,
        "state": state,
        "progress": progress,
        "import_status": import_status,
    }
    values.update(overrides)
    return DownloadTask.create(**values)


def _remote(
    remote_id: str,
    *,
    state: str = "downloading",
    progress: float = 0.5,
    completed_source_ref: dict | None = None,
    name: str | None = None,
) -> RemoteDownloadTask:
    return RemoteDownloadTask(
        remote_id=remote_id,
        name=name or remote_id,
        state=state,
        progress=progress,
        completed_source_ref=completed_source_ref,
    )


def _sync(client_id: int, tasks: tuple[RemoteDownloadTask, ...]):
    return sync_service.sync_client(
        client_id,
        provider_factory=lambda _client: SimpleNamespace(list_tasks=lambda: tasks),
    )


def test_download_request_requires_indexer_and_rejects_unbound_client(test_db):
    with pytest.raises(ValidationError):
        DownloadRequestCreateRequest(
            movie_number="ABC-001",
            candidate={
                "source_uri": "https://example.test/item",
                "title": "ABC-001",
                "size_bytes": 1,
                "seeders": 1,
            },
        )

    library, bound = _make_library_and_client(client_name="bound")
    unbound = DownloadClient.create(name="unbound", library=library, provider_config={})
    indexer = Indexer.create(name="indexer", url="https://indexer.test/api", kind="pt")
    IndexerDownloadClient.create(indexer=indexer, download_client=bound)

    payload = DownloadRequestCreateRequest(
        client_id=unbound.id,
        movie_number="ABC-001",
        candidate={
            "source_uri": "https://example.test/item",
            "indexer_name": "indexer",
            "title": "ABC-001",
            "size_bytes": 1,
            "seeders": 1,
        },
    )
    with pytest.raises(ApiError) as error:
        request_service.create_request(payload)
    assert error.value.code == "download_request_client_not_bound_to_indexer"


def test_validate_remote_download_task_rejects_invalid_and_empty_completed_ref():
    with pytest.raises(ApiError) as error:
        validate_remote_download_task(SimpleNamespace(remote_id="remote"))
    assert error.value.code == "provider_invalid_response"

    task = _remote("remote", state="completed", progress=1, completed_source_ref={"id": "source"})
    task.completed_source_ref.clear()
    with pytest.raises(ApiError) as error:
        validate_remote_download_task(task)
    assert error.value.code == "provider_invalid_response"


@pytest.mark.parametrize(
    ("name", "size_bytes", "is_video"),
    [
        ("", 1, True),
        (".", 1, True),
        ("..", 1, True),
        ("folder/file.mp4", 1, True),
        (r"folder\file.mp4", 1, True),
        ("movie.mp4", -1, True),
        ("movie.mp4", True, True),
        ("movie.mp4", 1, "yes"),
    ],
)
def test_provider_import_file_contract_rejects_unsafe_fields(name, size_bytes, is_video):
    source = ImportFile(
        source_ref={"id": "1"},
        name=name,
        relative_path=name or "opaque",
        size_bytes=size_bytes,
        is_video=is_video,
    )
    with pytest.raises(ApiError) as error:
        import_service._validate_import_file(source)
    assert error.value.code == "provider_invalid_response"


def test_client_config_listing_masks_secrets_and_exposes_source_kinds(test_db, monkeypatch):
    _make_library_and_client(
        library_name="storage-lib", client_name="storage-client",
        provider_key="storage-only", provider_config={"cookie": "secret"},
    )
    _make_library_and_client(
        library_name="cloud-lib", client_name="cloud-client",
        provider_key="cloud", provider_config={"url": "https://cloud.example", "password": "saved"},
    )
    bundles = {
        "storage-only": SimpleNamespace(downloads=None),
        "cloud": SimpleNamespace(
            downloads=SimpleNamespace(
                config_fields=(
                    ConfigField(key="url", label="URL", input="text", required=True),
                    ConfigField(key="password", label="Password", input="secret", required=True),
                )
            )
        ),
    }
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", bundles.__getitem__)
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda key: frozenset({"magnet", "torrent", "ed2k", "http"}) if key == "cloud" else frozenset(),
    )

    by_name = {item.name: item for item in client_config_service.list_clients()}
    assert by_name["storage-client"].provider_config == {}
    assert by_name["storage-client"].supported_source_kinds == []
    assert by_name["cloud-client"].supported_source_kinds == ["ed2k", "http", "magnet", "torrent"]
    assert by_name["cloud-client"].provider_config["url"] == "https://cloud.example"
    assert by_name["cloud-client"].provider_config.get("password") != "saved"


def test_client_config_validates_read_only_and_preserves_secrets_on_test(test_db, monkeypatch):
    prepared_calls: list[dict] = []

    def prepare_client(*, submitted_config, library, previous):
        prepared_calls.append(dict(submitted_config))
        return submitted_config

    def run_test(*, submitted_config, library):
        if submitted_config.get("url") == "https://new.example":
            return ProviderDiagnosticReport(
                status="warning",
                checks=(
                    ProviderDiagnosticCheck(
                        key="hardlink", status="warning", code="hardlink_unavailable", message="硬链接不可用"
                    ),
                ),
            )
        return ProviderDiagnosticReport(status="ok", checks=())

    bundle = SimpleNamespace(
        downloads=SimpleNamespace(
            config_fields=(
                ConfigField(key="url", label="URL", input="text", required=True),
                ConfigField(key="password", label="Password", input="secret", required=True),
                ConfigField(key="token", label="Token", input="text", required=False, read_only=True),
            ),
            prepare_client=prepare_client,
            test_client=run_test,
        )
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
    library, existing = _make_library_and_client(
        provider_config={"url": "https://saved.example", "password": "saved", "token": "ro-token"}
    )

    with pytest.raises(ApiError) as error:
        client_config_service.create_client(
            DownloadClientCreateRequest(
                name="bad-ro", library_id=library.id,
                provider_config={"url": "https://x", "password": "p", "token": "ro"},
            )
        )
    assert error.value.code == "invalid_download_client_provider_config"

    with pytest.raises(ApiError) as error:
        client_config_service.update_client(existing.id, DownloadClientUpdateRequest(provider_config=None))
    assert error.value.status_code == 422 and error.value.code == "invalid_download_client_provider_config"

    warning = client_config_service.test_client(
        DownloadClientTestRequest(client_id=existing.id, library_id=library.id, provider_config={"url": "https://new.example"})
    )
    assert warning.status == "warning" and warning.checks[0].code == "hardlink_unavailable"
    assert warning.elapsed_ms >= 0
    assert prepared_calls[-1] == {"url": "https://new.example", "password": "saved", "token": "ro-token"}

    ok = client_config_service.test_client(
        DownloadClientTestRequest(client_id=existing.id, library_id=library.id, provider_config={})
    )
    assert ok.status == "ok"
    assert prepared_calls[-1] == {"url": "https://saved.example", "password": "saved", "token": "ro-token"}


def test_empty_download_snapshot_does_not_remove_ghost_tasks(test_db):
    _, client = _make_library_and_client()
    _task(client, "ghost", state="failed")
    pending = _task(client, "pending", state="completed", progress=1, completed_source_ref={"id": "p"})
    running = _task(client, "running", state="completed", progress=1, completed_source_ref={"id": "r"}, import_status="running")

    result = _sync(client.id, ())
    assert result.removed_count == 0
    assert DownloadTask.get_or_none(DownloadTask.remote_id == "ghost") is not None
    assert DownloadTask.get_or_none(DownloadTask.id == pending.id) is not None
    assert DownloadTask.get_or_none(DownloadTask.id == running.id) is not None
    assert sync_service._prune_ghost_tasks(client.id, set()) == 0


def test_download_sync_updates_registered_tasks_and_stamps_first_seen_at(test_db):
    _, client = _make_library_and_client()
    long_name = "long-" + "n" * 400
    initial_seen = datetime(2020, 1, 1)
    known = _task(client, "known", movie="ABC-001", name="old", state="queued", remote_seen_at=initial_seen)
    external = _task(client, "external", name="old-ext", state="queued")

    result = _sync(
        client.id,
        (
            _remote("known", name=long_name),
            _remote("external", name="new-ext"),
            _remote("unregistered", state="queued", progress=0),
        ),
    )

    known = DownloadTask.get_by_id(known.id)
    assert known.name == long_name and known.state == "downloading" and known.progress == 0.5
    # 已登记过 remote_seen_at 的任务不再重复刷新，避免常态轮询写盘。
    assert known.remote_seen_at == initial_seen
    external_after = DownloadTask.get_by_id(external.id)
    assert external_after.name == "new-ext"
    assert external_after.remote_seen_at is not None
    assert DownloadTask.get_or_none(DownloadTask.remote_id == "unregistered") is None
    assert (result.created_count, result.updated_count, result.unchanged_count) == (0, 2, 1)


@pytest.mark.parametrize(
    ("initial_state", "age_delta", "import_status", "remote_state", "completed_ref", "expected_state", "expected_updated", "repeat"),
    [
        ("downloading", 60, "pending", "downloading", None, "failed", 1, True),
        ("queued", 60, "pending", "queued", None, "failed", 1, False),
        ("downloading", -60, "pending", "downloading", None, "downloading", 0, False),
        ("downloading", 60, "pending", "completed", {"id": "source"}, "completed", 1, False),
        ("downloading", 60, "running", "downloading", None, "downloading", 0, False),
    ],
)
def test_download_sync_timeout_rules(
    test_db, initial_state, age_delta, import_status, remote_state, completed_ref, expected_state, expected_updated, repeat
):
    _, client = _make_library_and_client()
    progress = 0.4 if initial_state == "downloading" else 0
    task = _task(
        client,
        "timeout-task",
        movie="ABC-020",
        state=initial_state,
        progress=progress,
        import_status=import_status,
        created_at=utc_now_for_db() - timedelta(seconds=TASK_TIMEOUT_SECONDS + age_delta),
    )
    remote = (_remote("timeout-task", state=remote_state, progress=1.0 if remote_state == "completed" else progress, completed_source_ref=completed_ref),)

    first = _sync(client.id, remote)
    refreshed = DownloadTask.get_by_id(task.id)
    assert refreshed.state == expected_state and first.updated_count == expected_updated
    if completed_ref is not None:
        assert refreshed.completed_source_ref == completed_ref
    if repeat:
        assert _sync(client.id, remote).updated_count == 0
        assert DownloadTask.get_by_id(task.id).state == "failed"


@pytest.mark.parametrize("record_state", ["failed", "submitted"])
def test_download_sync_never_readopts_orphan_submission_record(test_db, record_state):
    _, client = _make_library_and_client()
    info_hash = "a" * 40
    DownloadSubmissionRecord.create(
        client_id=client.id, movie_number="ABC-001", indexer_name="indexer",
        title="ABC-001", source_uri=f"magnet:?xt=urn:btih:{info_hash}",
        info_hash=info_hash, state=record_state, remote_id=info_hash,
    )

    result = _sync(client.id, (_remote(info_hash, progress=0.25),))
    assert DownloadTask.get_or_none(DownloadTask.remote_id == info_hash) is None
    assert (result.created_count, result.unchanged_count) == (0, 1)


def test_deleted_task_stays_deleted_when_provider_lags(test_db, monkeypatch):
    _, client = _make_library_and_client()
    info_hash = "c" * 40
    task = _task(client, info_hash, movie="ABC-005", progress=0.1)
    monkeypatch.setattr(
        "src.service.transfers.downloads.task_service.download_provider",
        lambda _client: SimpleNamespace(delete_task=lambda **_kwargs: None),
    )

    task_service.delete_task(task.id, delete_files=False)
    assert DownloadTask.get_or_none(DownloadTask.id == task.id) is None
    assert _sync(client.id, (_remote(info_hash, progress=0.1),)).created_count == 0
    assert DownloadTask.get_or_none(DownloadTask.remote_id == info_hash) is None


def test_prune_ghost_tasks_requires_confirmed_absence(test_db):
    _, client = _make_library_and_client()
    t0 = datetime(2026, 10, 7, 12, 0, 0)

    def make(remote_id, *, seen_at=None, created_at=None, **overrides):
        return _task(client, remote_id, remote_seen_at=seen_at, created_at=created_at or t0, **overrides)

    unseen_old = make("unseen-old", created_at=t0 - timedelta(minutes=30))
    missed_downloading = make("stale-seen", seen_at=t0 - timedelta(hours=2))
    missed_queued = make("queued-stale", state="queued", seen_at=t0 - timedelta(hours=2))
    flickering = make("flickering", seen_at=t0 - timedelta(hours=2))
    done = {"state": "completed", "progress": 1, "completed_source_ref": {"id": "src"}}
    kept = [
        make("unseen-fresh", created_at=t0 - timedelta(minutes=5)),
        make("in-snapshot", seen_at=t0 - timedelta(hours=2)),
        make("running", seen_at=t0 - timedelta(hours=2), import_status="running"),
        make("completed-running", seen_at=t0 - timedelta(hours=2), import_status="running", **done),
        make("importable", seen_at=t0 - timedelta(hours=2), import_status="failed", **done),
        make("skipped", seen_at=t0 - timedelta(hours=2), import_status="skipped", **done),
        make("imported", seen_at=t0 - timedelta(hours=2), import_status="completed", **done),
        make("download-failed", seen_at=t0 - timedelta(hours=2), state="failed"),
    ]

    # 首轮缺席仅记录首次缺席时间，只清理已过注册宽限且从未出现过的任务。
    assert sync_service._prune_ghost_tasks(client.id, {"in-snapshot"}, now=t0) == 1
    assert DownloadTask.get_or_none(DownloadTask.id == unseen_old.id) is None
    assert DownloadTask.get_or_none(DownloadTask.id == missed_downloading.id) is not None
    assert DownloadTask.get_or_none(DownloadTask.id == missed_queued.id) is not None

    # 中途重新出现一次应重置缺席计时器。
    assert (
        sync_service._prune_ghost_tasks(
            client.id,
            {"in-snapshot", "flickering"},
            now=t0 + timedelta(minutes=2),
        )
        == 0
    )
    # 刚好达到确认窗边界（==）时仍保留，不提前删除。
    assert (
        sync_service._prune_ghost_tasks(
            client.id,
            {"in-snapshot"},
            now=t0 + timedelta(seconds=REMOTE_MISS_CONFIRM_SECONDS),
        )
        == 0
    )
    # 超过确认窗（>）后，持续缺席的活跃任务被清理，曾重新出现的任务继续保留。
    assert (
        sync_service._prune_ghost_tasks(
            client.id,
            {"in-snapshot"},
            now=t0 + timedelta(seconds=REMOTE_MISS_CONFIRM_SECONDS + 1),
        )
        == 2
    )
    assert DownloadTask.get_or_none(DownloadTask.id == missed_downloading.id) is None
    assert DownloadTask.get_or_none(DownloadTask.id == missed_queued.id) is None
    assert DownloadTask.get_or_none(DownloadTask.id == flickering.id) is not None
    for task in kept:
        assert DownloadTask.get_or_none(DownloadTask.id == task.id) is not None


def test_auto_import_includes_video_and_skips_unbound_jav(test_db, monkeypatch):
    _, client = _make_library_and_client()
    tracked = _task(client, "tracked", movie="ABC-001", state="completed", progress=1, completed_source_ref={"id": "t"})
    video = _task(client, "video", state="completed", progress=1, completed_source_ref={"id": "v"}, media_kind="video")
    _task(client, "unbound-jav", state="completed", progress=1, completed_source_ref={"id": "u"})
    batches: list[list[int]] = []
    monkeypatch.setattr(
        "src.service.transfers.downloads.sync_service.import_task_service.enqueue_batch",
        lambda tasks, **_kwargs: batches.append([t.id for t in tasks]),
    )

    result = sync_service.enqueue_auto_imports()
    assert batches == [[tracked.id, video.id]] and result["queued_count"] == 2


def test_download_sync_skips_clients_without_active_tasks(test_db):
    library, idle = _make_library_and_client(client_name="idle")
    completed = DownloadClient.create(name="completed", library=library, provider_config={})
    active = DownloadClient.create(name="active", library=library, provider_config={})
    _task(completed, "done", state="completed", progress=1, completed_source_ref={"id": "s"})
    _task(active, "active", state="queued")
    queried: list[int] = []

    result = sync_service.sync_all_clients(
        provider_factory=lambda c: (queried.append(c.id), SimpleNamespace(list_tasks=lambda: ()))[1]
    )
    assert queried == [active.id] and result["total_clients"] == 1
    assert idle.id not in queried and completed.id not in queried


def test_download_sync_writes_remote_seen_once_and_throttles_tiny_progress_deltas(
    test_db, monkeypatch
):
    _, client = _make_library_and_client()
    base_now = datetime(2026, 12, 9, 10, 0, 0)
    old_seen = base_now - timedelta(hours=3)

    completed = _task(
        client,
        "done-task",
        state="completed",
        progress=1.0,
        completed_source_ref={"id": "done"},
        remote_seen_at=old_seen,
    )
    failed = _task(client, "failed-task", state="failed", progress=0.2, remote_seen_at=old_seen)
    steady_active = _task(
        client, "steady-active", state="downloading", progress=0.5, remote_seen_at=old_seen
    )
    tiny_delta_active = _task(
        client, "tiny-delta", state="downloading", progress=0.5, remote_seen_at=old_seen
    )
    first_seen_active = _task(
        client, "first-seen", state="downloading", progress=0.5, remote_seen_at=None
    )
    progressed_active = _task(
        client, "progressed", state="downloading", progress=0.3, remote_seen_at=old_seen
    )

    monkeypatch.setattr(sync_service, "utc_now_for_db", lambda: base_now)

    executed_sql: list[str] = []
    real_execute_sql = test_db.execute_sql

    def spy_execute_sql(sql, *args, **kwargs):
        executed_sql.append(str(sql))
        return real_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(test_db, "execute_sql", spy_execute_sql)

    result = _sync(
        client.id,
        (
            _remote("done-task", state="completed", progress=1.0, completed_source_ref={"id": "done"}),
            _remote("failed-task", state="failed", progress=0.2),
            _remote("steady-active", state="downloading", progress=0.5),
            _remote(
                "tiny-delta",
                state="downloading",
                progress=0.5 + PROGRESS_PERSIST_MIN_DELTA / 4,
            ),
            _remote("first-seen", state="downloading", progress=0.5),
            _remote("progressed", state="downloading", progress=0.35),
        ),
    )
    sync_sql = list(executed_sql)

    assert (result.scanned_count, result.updated_count, result.unchanged_count) == (6, 1, 5)
    # 终态与已见过活跃任务均不重复刷新 remote_seen_at；首次见到的活跃任务补写一次。
    assert DownloadTask.get_by_id(completed.id).remote_seen_at == old_seen
    assert DownloadTask.get_by_id(failed.id).remote_seen_at == old_seen
    assert DownloadTask.get_by_id(steady_active.id).remote_seen_at == old_seen
    assert DownloadTask.get_by_id(tiny_delta_active.id).progress == 0.5
    assert DownloadTask.get_by_id(tiny_delta_active.id).remote_seen_at == old_seen
    assert DownloadTask.get_by_id(first_seen_active.id).remote_seen_at == base_now
    assert DownloadTask.get_by_id(progressed_active.id).progress == 0.35
    assert DownloadTask.get_by_id(progressed_active.id).remote_seen_at == old_seen
    # 批量加载已有任务，不再逐条 SELECT download_task。
    select_download_task_queries = [
        sql for sql in sync_sql if sql.lstrip().upper().startswith("SELECT") and '"download_task"' in sql
    ]
    assert len(select_download_task_queries) == 1


def test_download_sync_empty_snapshot_resets_remote_miss_window(test_db, monkeypatch):
    _, client = _make_library_and_client()
    t0 = datetime(2026, 12, 9, 10, 0, 0)
    ghost = _task(client, "ghost-1", state="downloading", remote_seen_at=t0 - timedelta(minutes=1))
    other = _task(client, "alive-1", state="downloading", remote_seen_at=t0 - timedelta(minutes=1))

    # T0：非空快照中首次缺席，开始计时但不删。
    monkeypatch.setattr(sync_service, "utc_now_for_db", lambda: t0)
    assert _sync(client.id, (_remote(other.remote_id, state="downloading"),)).removed_count == 0

    # T0+3m：provider 异常返回空快照，必须重置缺席计时器。
    monkeypatch.setattr(sync_service, "utc_now_for_db", lambda: t0 + timedelta(minutes=3))
    assert _sync(client.id, ()).removed_count == 0

    # T0+6m：空快照之后首次非空缺席，距重计起点不足确认窗，不得立刻删除。
    monkeypatch.setattr(sync_service, "utc_now_for_db", lambda: t0 + timedelta(minutes=6))
    assert _sync(client.id, (_remote(other.remote_id, state="downloading"),)).removed_count == 0
    assert DownloadTask.get_or_none(DownloadTask.id == ghost.id) is not None

    # T0+12m：连续缺席超过确认窗后才允许删除。
    monkeypatch.setattr(sync_service, "utc_now_for_db", lambda: t0 + timedelta(minutes=12))
    assert _sync(client.id, (_remote(other.remote_id, state="downloading"),)).removed_count == 1
    assert DownloadTask.get_or_none(DownloadTask.id == ghost.id) is None


def test_client_test_syncs_quota_only_for_saved_config_and_library_update_clears_cooldown(
    test_db, monkeypatch
):
    from src.plugins.provider_protocol import PreparedLibrary
    from src.schema.playback.media_libraries import MediaLibraryUpdateRequest
    from src.service.playback import media_library_service

    next_report: list[ProviderDiagnosticReport] = []

    bundle = SimpleNamespace(
        library_config_fields=(
            ConfigField(key="token", label="Token", input="secret", required=False),
        ),
        prepare_library=lambda *, submitted_config, previous: PreparedLibrary(
            provider_config=dict(submitted_config),
            account_key="new-account",
        ),
        downloads=SimpleNamespace(
            config_fields=(
                ConfigField(key="url", label="URL", input="text", required=False),
            ),
            prepare_client=lambda *, submitted_config, library, previous: dict(submitted_config),
            test_client=lambda *, submitted_config, library: next_report[0],
        ),
    )
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
    library, existing = _make_library_and_client(
        provider_config={"url": "https://saved.example"}
    )

    # 1. 未保存的新配置测试报配额用尽，不能污染现存下载器的数据库冷却状态。
    next_report[:] = [
        ProviderDiagnosticReport(
            status="warning",
            checks=(
                ProviderDiagnosticCheck(
                    key="offline_quota",
                    status="warning",
                    code="offline_quota_exhausted",
                    message="配额已用尽",
                    details={"reset_at": "invalid-timestamp"},
                ),
            ),
        )
    ]
    client_config_service.test_client(
        DownloadClientTestRequest(
            client_id=existing.id,
            library_id=library.id,
            provider_config={"url": "https://unsaved.example"},
        )
    )
    assert DownloadClient.get_by_id(existing.id).quota_exhausted_until is None

    # 2. 使用已保存配置测试时同步冷却，且对非法 reset_at 不报 500。
    client_config_service.test_client(
        DownloadClientTestRequest(
            client_id=existing.id,
            library_id=library.id,
            provider_config={},
        )
    )
    assert DownloadClient.get_by_id(existing.id).quota_exhausted_until is not None

    # 3. 更新媒体库凭据时清理关联下载器的冷却状态（115/光鸭凭据存放在媒体库中）。
    media_library_service.update_library(
        library.id,
        MediaLibraryUpdateRequest(provider_config={"token": "rotated"}),
    )
    assert DownloadClient.get_by_id(existing.id).quota_exhausted_until is None

    # 4. 冷却状态下使用已保存配置测试返回 offline_quota_ok，自动解除冷却。
    client_config_service.test_client(
        DownloadClientTestRequest(
            client_id=existing.id,
            library_id=library.id,
            provider_config={},
        )
    )
    assert DownloadClient.get_by_id(existing.id).quota_exhausted_until is not None
    next_report[:] = [
        ProviderDiagnosticReport(
            status="ok",
            checks=(
                ProviderDiagnosticCheck(
                    key="offline_quota",
                    status="ok",
                    code="offline_quota_ok",
                    message="配额充足",
                ),
            ),
        )
    ]
    client_config_service.test_client(
        DownloadClientTestRequest(
            client_id=existing.id,
            library_id=library.id,
            provider_config={},
        )
    )
    assert DownloadClient.get_by_id(existing.id).quota_exhausted_until is None
