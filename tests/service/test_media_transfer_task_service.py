from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest

from src.config.config import settings
from src.model import (
    BackgroundTaskRun,
    Image,
    Media,
    MediaClip,
    MediaLibrary,
    MediaPoint,
    MediaProgress,
    MediaThumbnail,
    Movie,
    Subtitle,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MediaTransferSourceInfo,
    ProviderOperationError,
    StagedMediaTransfer,
)
from src.schema.transfers.media_transfer import (
    MediaStorageTransferCandidatesRequest,
    MediaStorageTransferRequest,
)
from src.service.transfers import media_transfer_service as Service

TRANSFER_MD5 = "49be0b0bc9c65a0f105a4d14bf812e5d"
TRANSFER_SHA1 = "1a6d82802710806673c06581472421b5d88b09bd"
TRANSFER_GCID = "A" * 40


class Source:
    info = MediaTransferSourceInfo(
        file_name="source.mp4",
        size_bytes=10,
        content_md5=TRANSFER_MD5,
        content_sha1=TRANSFER_SHA1,
        content_gcid=TRANSFER_GCID.lower(),
    )
    changed = False
    opened = False
    cleaned = False
    cleanup_error = False

    @contextmanager
    def open_transfer_source(self, *, media):
        self.original = media
        self.opened = True
        try:
            yield self
        finally:
            self.opened = False

    @contextmanager
    def open_reader(self):
        yield BytesIO(b"test-bytes")

    def assert_unchanged(self):
        if self.changed:
            raise RuntimeError("SECRET_SENTINEL source changed")

    def cleanup_transfer_source(self, *, media, source):
        assert self.opened and source is self and media == self.original
        self.assert_unchanged()
        if self.cleanup_error:
            raise RuntimeError("SECRET_SENTINEL cleanup failed")
        self.cleaned = True


class Target:
    missed = False
    error = False

    def __init__(self):
        self.staged = 0
        self.finalized = 0
        self.aborted = 0

    def stage_transfer(self, *, source, placement, operation_key):
        assert source.opened
        self.staged += 1
        if self.missed:
            return StagedMediaTransfer(status="not_available")
        return StagedMediaTransfer(
            status="staged",
            storage_ref={"fid": operation_key},
            receipt={"fid": operation_key},
            file_name=source.info.file_name,
            size_bytes=source.info.size_bytes,
        )

    def finalize_transfer(self, *, receipt):
        self.finalized += 1
        if self.error:
            raise RuntimeError("SECRET_SENTINEL target unavailable")

    def abort_transfer(self, *, receipt):
        self.aborted += 1


@pytest.fixture
def move(test_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.plugins, "root_dir", str(tmp_path / "plugins"))
    source_lib = MediaLibrary.create(
        name="source", provider_key="local", provider_config={}
    )
    target_lib = MediaLibrary.create(
        name="target", provider_key="cloud115", provider_config={}
    )
    video = VideoItem.create(title="source")
    media = Media.create(
        library=source_lib,
        video_item=video,
        storage_ref={"path": "source.mp4"},
        file_name="source.mp4",
        file_size_bytes=10,
        duration_seconds=123,
        resolution="1920x1080",
        video_info={"codec": "h264"},
        file_hash="f" * 64,
        import_source_identity="original",
    )
    source, target = Source(), Target()
    monkeypatch.setattr(
        Service,
        "_storage_for",
        lambda lib: source if lib.id == source_lib.id else target,
    )
    return SimpleNamespace(
        source=source,
        target=target,
        media=media,
        source_lib=source_lib,
        target_lib=target_lib,
    )


def enqueue(move, media_ids=None):
    accepted = Service.enqueue(
        MediaStorageTransferRequest(
            media_ids=media_ids or [move.media.id], target_library_id=move.target_lib.id
        )
    )
    run = BackgroundTaskRun.get_by_id(accepted.task_run_id)
    run.state = "running"
    run.save(only=[BackgroundTaskRun.state])
    return run


def add_following_media(move):
    return Media.create(
        library=move.source_lib,
        video_item=move.media.video_item_id,
        storage_ref={"path": "source.mp4"},
        file_name="source.mp4",
        file_size_bytes=10,
        duration_seconds=123,
        resolution="1920x1080",
        video_info={"codec": "h264"},
        file_hash="e" * 64,
        import_source_identity="following",
    )


def execute(run):
    return Service.execute(SimpleNamespace(task_run_id=run.id, summary={}), run.params)


def test_move_preserves_original_id_and_related_assets(move):
    media = move.media
    image = Image.create(origin="a")
    thumbnail = MediaThumbnail.create(media=media, image=image, offset=10)
    point = MediaPoint.create(
        media=media,
        thumbnail=thumbnail,
        image=image,
        movie_number=media.movie_number,
        video_item_id=media.video_item_id,
        offset_seconds=10,
    )
    progress = MediaProgress.create(media=media, position_seconds=42)
    clip = MediaClip.create(
        media=media,
        start_offset_seconds=1,
        end_offset_seconds=3,
        file_path="old-clip.mp4",
    )
    before = {
        type(row): (row.id, dict(type(row).get_by_id(row.id).__data__))
        for row in (thumbnail, point, progress, clip)
    }

    run = enqueue(move)
    result = execute(run)

    changed = Media.get_by_id(media.id)
    assert Media.select().count() == 1
    assert changed.library_id == move.target_lib.id
    assert changed.video_item_id == media.video_item_id
    for field in ("file_hash", "duration_seconds", "resolution", "video_info", "valid"):
        assert getattr(changed, field) == getattr(media, field)
    assert (changed.content_md5, changed.content_sha1, changed.content_gcid) == (
        TRANSFER_MD5,
        TRANSFER_SHA1,
        TRANSFER_GCID,
    )
    assert changed.import_source_identity is None
    for model, (row_id, fields) in before.items():
        assert model.get_by_id(row_id).__data__ == fields
    assert move.source.cleaned and not move.source.opened
    assert move.target.finalized == 1 and move.target.aborted == 0
    assert result["transferred_count"] == 1 and result["unexecuted_media_ids"] == []
    assert result["files"] == [
        {
            "media_id": media.id,
            "file_name": "source.mp4",
            "movie_number": None,
            "size_bytes": 10,
            "status": "transferred",
            "reason_code": None,
            "target_committed": True,
        }
    ]
    assert Service.list_files(run.id)[0].status == "transferred"
    assert "_current_item" not in BackgroundTaskRun.get_by_id(run.id).params


def test_not_hit_persists_hashes_before_stage_and_reuses_on_retry(move):
    move.target.missed = True
    original_updated_at = move.media.updated_at
    stage = move.target.stage_transfer
    persisted_before_stage = []

    def inspect_stage(**kwargs):
        row = Media.get_by_id(move.media.id)
        persisted_before_stage.append(
            (row.content_md5, row.content_sha1, row.content_gcid)
        )
        return stage(**kwargs)

    move.target.stage_transfer = inspect_stage
    first = enqueue(move)
    result = execute(first)

    assert persisted_before_stage == [(TRANSFER_MD5, TRANSFER_SHA1, TRANSFER_GCID)]
    assert result["skipped_count"] == 1
    changed = Media.get_by_id(move.media.id)
    assert changed.library_id == move.source_lib.id
    assert changed.updated_at == original_updated_at
    assert not move.source.cleaned
    assert move.target.finalized == move.target.aborted == 0
    assert result["files"][0]["status"] == "skipped"
    assert result["files"][0]["reason_code"] == "target_not_available"
    assert result["files"][0]["target_committed"] is False

    BackgroundTaskRun.update(state="completed", mutex_key=None).where(
        BackgroundTaskRun.id == first.id
    ).execute()
    received = []
    open_source = move.source.open_transfer_source

    def capture_source_handle(*, media):
        received.append((media.content_md5, media.content_sha1, media.content_gcid))
        return open_source(media=media)

    move.source.open_transfer_source = capture_source_handle
    assert execute(enqueue(move))["skipped_count"] == 1
    assert received == [(TRANSFER_MD5, TRANSFER_SHA1, TRANSFER_GCID)]


@pytest.mark.parametrize(
    ("provider_reason", "expected_reason"),
    [
        ("source_missing_sha1", "source_missing_sha1"),
        ("source_missing_md5", "source_missing_md5"),
        ("unexpected_secret_detail", "target_not_available"),
    ],
)
def test_not_available_preserves_allowed_skip_reason_or_falls_back(
    move, provider_reason, expected_reason
):
    move.target.stage_transfer = lambda **_kwargs: StagedMediaTransfer(
        status="not_available",
        reason_code=provider_reason,
    )

    result = execute(enqueue(move))

    assert result["skipped_count"] == 1
    assert result["files"][0]["status"] == "skipped"
    assert result["files"][0]["reason_code"] == expected_reason
    assert result["files"][0]["target_committed"] is False


def test_stage_transfer_retries_retryable_unavailable(move, monkeypatch):
    monkeypatch.setattr(Service, "STAGE_TRANSFER_RETRY_DELAYS", (0.0, 0.0))
    stage = move.target.stage_transfer
    operation_keys = []

    def flaky(**kwargs):
        operation_keys.append(kwargs["operation_key"])
        if len(operation_keys) < 3:
            raise ProviderOperationError(
                provider_key="test",
                operation="stage_transfer",
                code="unavailable",
                safe_message="transient",
                retryable=True,
            )
        return stage(**kwargs)

    move.target.stage_transfer = flaky
    result = execute(enqueue(move))

    assert len(operation_keys) == 3
    assert len(set(operation_keys)) == 1
    assert result["transferred_count"] == 1
    assert result["issues"] == []


@pytest.mark.parametrize(
    ("code", "retryable", "expected_calls"),
    [
        ("unavailable", True, 4),
        ("invalid_config", False, 2),
    ],
)
def test_stage_failure_continues_next_media(
    move, monkeypatch, code, retryable, expected_calls
):
    monkeypatch.setattr(Service, "STAGE_TRANSFER_RETRY_DELAYS", (0.0, 0.0))
    second = add_following_media(move)
    stage = move.target.stage_transfer
    fail_limit = 3 if retryable else 1
    calls = 0

    def flaky(**kwargs):
        nonlocal calls
        calls += 1
        if calls <= fail_limit:
            raise ProviderOperationError(
                provider_key="test",
                operation="stage_transfer",
                code=code,
                safe_message="stage error",
                retryable=retryable,
            )
        return stage(**kwargs)

    move.target.stage_transfer = flaky
    result = execute(enqueue(move, [move.media.id, second.id]))

    assert calls == expected_calls
    assert result["transferred_count"] == 1
    assert result["failed_count"] == 1
    assert result["unexecuted_media_ids"] == []
    assert result["issues"] == [
        {
            "media_id": move.media.id,
            "reason_code": "stage_failed",
            "target_committed": False,
        }
    ]
    assert [item["status"] for item in result["files"]] == ["failed", "transferred"]


def test_authentication_failure_stops_batch(move):
    second = add_following_media(move)
    calls = []

    def fail_auth(**kwargs):
        calls.append(kwargs["operation_key"])
        raise ProviderOperationError(
            provider_key="test",
            operation="stage_transfer",
            code="authentication_failed",
            safe_message="login expired",
            retryable=False,
        )

    move.target.stage_transfer = fail_auth
    run = enqueue(move, [move.media.id, second.id])

    with pytest.raises(RuntimeError, match="未全部完成"):
        execute(run)

    assert len(calls) == 1
    summary = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert summary["failed_count"] == 1
    assert summary["unexecuted_media_ids"] == [second.id]
    assert [item["status"] for item in summary["files"]] == ["failed", "unexecuted"]
    assert Media.get_by_id(second.id).library_id == move.source_lib.id


def test_all_failed_items_are_processed_before_task_fails(move):
    second = add_following_media(move)
    calls = []

    def fail(**kwargs):
        calls.append(kwargs["operation_key"])
        raise ProviderOperationError(
            provider_key="test",
            operation="stage_transfer",
            code="invalid_config",
            safe_message="bad stage",
            retryable=False,
        )

    move.target.stage_transfer = fail
    run = enqueue(move, [move.media.id, second.id])

    with pytest.raises(RuntimeError, match="未全部完成"):
        execute(run)

    assert len(calls) == 2
    summary = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert summary["failed_count"] == 2
    assert summary["unexecuted_media_ids"] == []
    assert [item["status"] for item in summary["files"]] == ["failed", "failed"]


@pytest.mark.parametrize(
    ("info_kwargs", "expected"),
    [
        ({}, (None, None, None)),
        ({"content_md5": TRANSFER_MD5}, (TRANSFER_MD5, None, None)),
        ({"content_sha1": TRANSFER_SHA1}, (None, TRANSFER_SHA1, None)),
        ({"content_gcid": TRANSFER_GCID.lower()}, (None, None, TRANSFER_GCID)),
    ],
)
def test_source_hashes_are_cached_independently(move, info_kwargs, expected):
    move.source.info = MediaTransferSourceInfo(
        file_name="source.mp4", size_bytes=10, **info_kwargs
    )

    assert execute(enqueue(move))["transferred_count"] == 1

    changed = Media.get_by_id(move.media.id)
    assert (changed.content_md5, changed.content_sha1, changed.content_gcid) == expected


@pytest.mark.parametrize(
    "info_kwargs",
    [
        {"content_md5": "invalid"},
        {"content_gcid": "invalid"},
    ],
)
def test_invalid_source_hash_stops_before_stage(move, info_kwargs):
    move.source.info = MediaTransferSourceInfo(
        file_name="source.mp4", size_bytes=10, **info_kwargs
    )
    run = enqueue(move)

    with pytest.raises(RuntimeError):
        execute(run)

    assert move.target.staged == 0
    changed = Media.get_by_id(move.media.id)
    assert (changed.content_md5, changed.content_sha1, changed.content_gcid) == (
        None,
        None,
        None,
    )


def test_changed_source_only_aborts_before_switch(move):
    move.source.changed = True
    run = enqueue(move)
    with pytest.raises(RuntimeError, match="未全部完成"):
        execute(run)
    assert move.target.aborted == 1 and not move.source.cleaned
    assert Media.get_by_id(move.media.id).library_id == move.source_lib.id
    assert (
        BackgroundTaskRun.get_by_id(run.id).result_summary["issues"][0]["reason_code"]
        == "source_changed"
    )


@pytest.mark.parametrize("failure", ["target", "cleanup"])
def test_post_switch_failure_retains_target_and_continues_batch(move, failure):
    second = add_following_media(move)
    original_finalize = move.target.finalize_transfer
    original_cleanup = move.source.cleanup_transfer_source
    calls = {"finalize": 0, "cleanup": 0}

    def fail_first_finalize(**kwargs):
        calls["finalize"] += 1
        if calls["finalize"] == 1:
            raise RuntimeError("SECRET_SENTINEL target unavailable")
        original_finalize(**kwargs)

    def fail_first_cleanup(**kwargs):
        calls["cleanup"] += 1
        if calls["cleanup"] == 1:
            raise RuntimeError("SECRET_SENTINEL cleanup failed")
        original_cleanup(**kwargs)

    if failure == "target":
        move.target.finalize_transfer = fail_first_finalize
    else:
        move.source.cleanup_transfer_source = fail_first_cleanup

    result = execute(enqueue(move, [move.media.id, second.id]))
    assert move.target.staged == 2 and move.target.aborted == 0
    assert move.source.cleaned
    assert Media.get_by_id(move.media.id).library_id == move.target_lib.id
    assert Media.get_by_id(second.id).library_id == move.target_lib.id
    assert result["transferred_count"] == 1
    assert result["cleanup_incomplete_count"] == 1
    assert result["unexecuted_media_ids"] == []
    assert [item["status"] for item in result["files"]] == [
        "cleanup_incomplete",
        "transferred",
    ]
    assert result["files"][0]["reason_code"] in {
        "target_verification_failed",
        "source_cleanup_failed",
    }
    assert result["files"][0]["target_committed"] is True
    assert "SECRET_SENTINEL" not in str(result)


def test_crash_after_unlink_is_only_reconciled_never_retried(move):
    cleanup = move.source.cleanup_transfer_source

    def crash(**kwargs):
        cleanup(**kwargs)
        raise SystemExit("simulated process death")

    move.source.cleanup_transfer_source = crash
    run = enqueue(move)
    with pytest.raises(SystemExit):
        execute(run)
    assert move.source.cleaned
    BackgroundTaskRun.update(state="failed", mutex_key=None).where(
        BackgroundTaskRun.id == run.id
    ).execute()
    assert Service.recover_interrupted_transfers() == {"interrupted_runs": 1}
    assert Service.recover_interrupted_transfers() == {"interrupted_runs": 0}
    summary = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert summary["issues"][0]["reason_code"] == "cleanup_unconfirmed"
    assert move.target.staged == move.target.finalized == 1 and move.target.aborted == 0


def test_enqueue_requires_cleanup_capability(move):
    move.source.cleanup_transfer_source = None
    with pytest.raises(Exception, match="不支持迁移"):
        enqueue(move)
    assert BackgroundTaskRun.select().count() == 0


def test_candidates_use_provider_capabilities_and_exclude_unsupported(
    move, monkeypatch
):
    move.source_lib.provider_key = "source-provider"
    move.source_lib.save()
    move.target_lib.provider_key = "target-provider"
    move.target_lib.save()
    unsupported = MediaLibrary.create(
        name="unsupported", provider_key="readonly", provider_config={}
    )
    monkeypatch.setattr(
        Service,
        "_storage_for",
        lambda library: (
            move.source
            if library.id == move.source_lib.id
            else move.target
            if library.id == move.target_lib.id
            else SimpleNamespace()
        ),
    )

    candidates = Service.list_candidates(
        MediaStorageTransferCandidatesRequest(media_ids=[move.media.id])
    )

    assert candidates.source_library.id == move.source_lib.id
    assert [target.id for target in candidates.targets] == [move.target_lib.id]
    assert unsupported.id not in [target.id for target in candidates.targets]
    assert execute(enqueue(move))["transferred_count"] == 1


def test_enqueue_queues_behind_existing_target_import(move):
    first = enqueue(move)
    assert first.scope_key == f"library_import:{move.target_lib.id}"

    accepted = Service.enqueue(
        MediaStorageTransferRequest(
            media_ids=[move.media.id],
            target_library_id=move.target_lib.id,
        )
    )
    queued = BackgroundTaskRun.get_by_id(accepted.task_run_id)
    assert queued.state == "pending"
    assert queued.scope_key == first.scope_key


def test_movie_and_external_subtitle_remain_attached(move, tmp_path):
    movie = Movie.create(movie_number="MOVE-001", title="movie")
    subtitle_path = tmp_path / "movie.srt"
    subtitle_path.write_text("original subtitle", encoding="utf-8")
    subtitle = Subtitle.create(movie=movie, file_path=str(subtitle_path))
    Media.update(movie_number=movie.movie_number, video_item=None).where(
        Media.id == move.media.id
    ).execute()

    assert execute(enqueue(move))["transferred_count"] == 1
    assert Media.get_by_id(move.media.id).movie_number == movie.movie_number
    assert Subtitle.get_by_id(subtitle.id).movie_id == movie.id
    assert subtitle_path.read_text(encoding="utf-8") == "original subtitle"


def test_busy_library_prevents_provider_work(move):
    from src.service.playback.operation_locks import LIBRARY_LOCK
    from tests.service.test_media_operation_locks import other_session_lock

    run = enqueue(move)
    with (
        other_session_lock(LIBRARY_LOCK, move.source_lib.id),
        pytest.raises(RuntimeError),
    ):
        execute(run)
    assert move.target.staged == 0 and not move.source.opened
    summary = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert summary["reason_code"] == "media_busy"
    assert summary["unexecuted_media_ids"] == [move.media.id]
    assert summary["files"][0]["status"] == "unexecuted"


def test_busy_media_is_skipped_and_batch_continues(move):
    from src.service.playback.operation_locks import MEDIA_LOCK
    from tests.service.test_media_operation_locks import other_session_lock

    busy = move.media
    following = add_following_media(move)
    run = enqueue(move, [busy.id, following.id])
    with other_session_lock(MEDIA_LOCK, busy.id):
        result = execute(run)

    assert result["transferred_count"] == 1
    assert result["failed_count"] == 1
    assert result["unexecuted_media_ids"] == []
    assert result["reason_code"] == "media_busy"
    assert result["issues"] == [
        {"media_id": busy.id, "reason_code": "media_busy", "target_committed": False}
    ]
    assert [item["status"] for item in result["files"]] == ["failed", "transferred"]
    assert Media.get_by_id(busy.id).library_id == move.source_lib.id
    assert Media.get_by_id(following.id).library_id == move.target_lib.id
    persisted = BackgroundTaskRun.get_by_id(run.id)
    assert (persisted.progress_current, persisted.progress_total) == (2, 2)


@pytest.mark.parametrize("with_following", [False, True])
def test_changed_media_is_recorded_as_failed_item(move, with_following):
    ids = [move.media.id]
    if with_following:
        ids.append(add_following_media(move).id)
    run = enqueue(move, ids)
    Media.update(library=move.target_lib.id).where(Media.id == move.media.id).execute()

    if with_following:
        summary = execute(run)
        assert summary["transferred_count"] == 1
        assert [item["status"] for item in summary["files"]] == ["failed", "transferred"]
    else:
        with pytest.raises(RuntimeError, match="未全部完成"):
            execute(run)
        summary = BackgroundTaskRun.get_by_id(run.id).result_summary

    assert summary["failed_count"] == 1
    assert summary["unexecuted_media_ids"] == []
    assert summary["issues"] == [
        {
            "media_id": move.media.id,
            "reason_code": "media_unavailable",
            "target_committed": False,
        }
    ]


def test_enqueue_rolls_back_task_run_if_initial_summary_save_fails(move, monkeypatch):
    def fail_save(self, *args, **kwargs):
        raise RuntimeError("summary save failed")

    monkeypatch.setattr(BackgroundTaskRun, "save", fail_save)

    with pytest.raises(RuntimeError, match="summary save failed"):
        Service.enqueue(
            MediaStorageTransferRequest(
                media_ids=[move.media.id], target_library_id=move.target_lib.id
            )
        )

    assert BackgroundTaskRun.select().count() == 0


def test_post_cleanup_progress_error_preserves_completed_items(move, monkeypatch):
    second = add_following_media(move)
    run = enqueue(move, [move.media.id, second.id])

    real_save = Service._save_progress
    save_calls = 0

    def fail_on_second_save(task_id, summary, *, completed, reporter):
        nonlocal save_calls
        save_calls += 1
        # 第 2 次是第 2 项清理完毕后的进度落盘；第 3 次是外层 except 的兜底落盘。
        if save_calls == 2:
            raise RuntimeError("db progress write lost")
        real_save(task_id, summary, completed=completed, reporter=reporter)

    monkeypatch.setattr(Service, "_save_progress", fail_on_second_save)

    with pytest.raises(RuntimeError, match="未全部完成"):
        execute(run)

    # 2 个媒体都已经成功切换并清理，不应把已完成项回退成 unexecuted，也不应误记 cleanup_incomplete。
    assert Media.get_by_id(move.media.id).library_id == move.target_lib.id
    assert Media.get_by_id(second.id).library_id == move.target_lib.id
    persisted = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert persisted["transferred_count"] == 2
    assert persisted["cleanup_incomplete_count"] == 0
    assert persisted["unexecuted_media_ids"] == []
    assert [item["status"] for item in persisted["files"]] == [
        "transferred",
        "transferred",
    ]


def test_recover_interrupted_transfers_advances_across_throttled_switched_items(move):
    second = add_following_media(move)
    third = add_following_media(move)
    run = enqueue(move, [move.media.id, second.id, third.id])
    # 模拟第 1、2 项已切到目标库，但进度节流尚未把两者状态落盘前进程异常中止。
    Media.update(library=move.target_lib.id).where(
        Media.id.in_([move.media.id, second.id])
    ).execute()
    BackgroundTaskRun.update(state="failed").where(BackgroundTaskRun.id == run.id).execute()

    result = Service.recover_interrupted_transfers()
    assert result == {"interrupted_runs": 1}

    persisted = BackgroundTaskRun.get_by_id(run.id).result_summary
    assert persisted["transferred_count"] == 1
    assert persisted["cleanup_incomplete_count"] == 1
    assert persisted["unexecuted_media_ids"] == [third.id]
    assert [item["status"] for item in persisted["files"]] == [
        "transferred",
        "cleanup_incomplete",
        "unexecuted",
    ]


def test_same_provider_cross_account_transfer_persists_hashes_and_switches_library(
    test_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings.plugins, "root_dir", str(tmp_path / "plugins"))
    lib_a = MediaLibrary.create(
        name="网盘账号 A",
        provider_key="guangyapan",
        provider_config={},
        account_key="acc-a",
    )
    lib_b = MediaLibrary.create(
        name="网盘账号 B",
        provider_key="guangyapan",
        provider_config={},
        account_key="acc-b",
    )
    video = VideoItem.create(title="cross-account")
    media = Media.create(
        library=lib_a,
        video_item=video,
        storage_ref={"file_id": "src-1"},
        file_name="source.mp4",
        file_size_bytes=10,
        duration_seconds=60,
        file_hash="f" * 64,
    )
    source = Source()
    target = Target()
    monkeypatch.setattr(
        Service,
        "_storage_for",
        lambda lib: source if lib.id == lib_a.id else target,
    )

    candidates = Service.list_candidates(
        MediaStorageTransferCandidatesRequest(media_ids=[media.id])
    )
    assert [t.id for t in candidates.targets] == [lib_b.id]

    accepted = Service.enqueue(
        MediaStorageTransferRequest(media_ids=[media.id], target_library_id=lib_b.id)
    )
    run = BackgroundTaskRun.get_by_id(accepted.task_run_id)
    run.state = "running"
    run.save(only=[BackgroundTaskRun.state])

    result = execute(run)
    assert result["transferred_count"] == 1
    assert source.cleaned is True
    assert target.finalized == 1

    updated = Media.get_by_id(media.id)
    assert updated.library_id == lib_b.id
    assert updated.content_md5 == TRANSFER_MD5
    assert updated.content_sha1 == TRANSFER_SHA1
    assert updated.content_gcid == TRANSFER_GCID
