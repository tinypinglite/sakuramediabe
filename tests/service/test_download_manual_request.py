from types import SimpleNamespace

import pytest

from src.api.exception.errors import ApiError
from src.model import (
    DownloadClient,
    DownloadSubmissionRecord,
    DownloadTask,
    MediaLibrary,
    Movie,
    VideoCollection,
)
from src.plugins.provider_protocol import RemoteDownloadTask
from src.schema.transfers.downloads import DownloadRequestCreateRequest
from src.service.transfers.downloads import request_service as request_service_module
from src.service.transfers.downloads import source_resolver as download_source_module

HASH = "0123456789abcdef0123456789abcdef01234567"
ED2K_URI = "ed2k://|file|movie.mp4|12345|0123456789abcdef0123456789abcdef|/"


class FakeProvider:
    def __init__(self) -> None:
        self.submissions = []

    def submit(self, *, submission):
        self.submissions.append(submission)
        return RemoteDownloadTask(
            remote_id=HASH,
            name=submission.display_name,
            state="queued",
            progress=0.0,
            completed_source_ref=None,
        )


@pytest.fixture
def manual_context(test_db, monkeypatch):
    library = MediaLibrary.create(
        name="manual-library", provider_key="demo", provider_config={}
    )
    client = DownloadClient.create(
        name="manual-client", library=library, provider_config={}
    )
    provider = FakeProvider()
    monkeypatch.setattr(
        request_service_module, "download_provider", lambda _client: provider
    )
    monkeypatch.setattr(
        request_service_module.MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda _provider_key: True,
    )
    monkeypatch.setattr(
        request_service_module.MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda _provider_key: {"magnet", "torrent", "ed2k", "http"},
    )
    return SimpleNamespace(library=library, client=client, provider=provider)


def test_manual_jav_magnet_creates_task_and_preserves_dn_release_title(manual_context):
    result = request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="jav",
        source_uri=f"magnet:?dn=Clean%20Release&xt=urn:btih:{HASH}",
        movie_number="abc-123",
    )

    task = DownloadTask.get_by_id(result.task.id)
    assert result.created is True
    assert task.media_kind == "jav"
    assert task.movie == "ABC-123"
    assert task.collection_id is None
    assert task.display_name is None
    assert task.name == f"Clean Release-{HASH[:6]}"
    record = DownloadSubmissionRecord.get()
    assert record.indexer_name == "manual"
    assert record.movie_number == "ABC-123"
    assert record.title == "Clean Release"
    assert record.release_title == "Clean Release"
    assert record.description is None
    assert record.source_kind == "magnet"
    assert record.resource_key == f"bt:{HASH}"
    assert manual_context.provider.submissions[0].torrent_bytes is None


def test_indexer_submission_persists_clean_release_fields(manual_context, monkeypatch):
    monkeypatch.setattr(
        request_service_module,
        "_resolve_client",
        lambda _payload, **_kw: manual_context.client,
    )

    request_service_module.create_request(
        DownloadRequestCreateRequest(
            movie_number="ABC-001",
            candidate={
                "source_uri": f"magnet:?xt=urn:btih:{HASH}",
                "indexer_name": "indexer-a",
                "title": "ABC-001 1080p 中文字幕",
                "release_title": "ABC-001 1080p",
                "description": "中文字幕 source description",
                "size_bytes": 1024,
                "seeders": 10,
            },
        )
    )

    record = DownloadSubmissionRecord.get()
    assert record.title == "ABC-001 1080p 中文字幕"
    assert record.release_title == "ABC-001 1080p"
    assert record.description == "中文字幕 source description"
    assert DownloadTask.get_by_id(record.task_id).movie == "ABC-001"


@pytest.mark.parametrize("supports_bytes", [True, False])
def test_manual_video_torrent_bytes_respects_provider_capability(
    manual_context, monkeypatch, supports_bytes
):
    collection = VideoCollection.create(name="PornBox 合集")
    monkeypatch.setattr(
        download_source_module,
        "resolve_torrent_upload",
        lambda _payload: (HASH, "Uploaded Torrent"),
    )
    monkeypatch.setattr(
        request_service_module.MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda _provider_key: supports_bytes,
    )

    result = request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="video",
        torrent_bytes=b"torrent-payload",
        collection_id=collection.id if supports_bytes else None,
        display_name="用户命名" if supports_bytes else None,
        delete_source_after_import=supports_bytes,
    )

    task = DownloadTask.get_by_id(result.task.id)
    submission = manual_context.provider.submissions[0]
    assert task.media_kind == "video" and task.movie is None
    assert submission.source_uri == f"magnet:?xt=urn:btih:{HASH}"
    assert submission.resource_key == f"bt:{HASH}"
    if supports_bytes:
        assert task.collection_id == collection.id
        assert task.display_name == "用户命名"
        assert task.delete_source_after_import is True
        assert submission.source_kind == "torrent"
        assert submission.torrent_bytes == b"torrent-payload"
        assert submission.display_name == f"用户命名-{HASH[:6]}"
        assert DownloadSubmissionRecord.get().movie_number == ""
    else:
        assert submission.torrent_bytes is None
        assert submission.display_name == f"Uploaded Torrent-{HASH[:6]}"


@pytest.mark.parametrize(
    ("kwargs", "supported_kinds", "expected_status", "expected_code"),
    [
        (
            {"source_uri": f"magnet:?xt=urn:btih:{HASH}", "collection_id": 9999},
            None,
            404,
            None,
        ),
        (
            {"source_uri": "ftp://example.test/movie.mp4"},
            None,
            422,
            "invalid_download_source",
        ),
        (
            {"source_uri": f"magnet:?xt=urn:btih:{HASH}", "source_kind": "http"},
            None,
            422,
            "invalid_download_source",
        ),
        (
            {"source_uri": ED2K_URI, "source_kind": "ed2k"},
            {"magnet", "torrent"},
            422,
            "download_source_unsupported",
        ),
    ],
)
def test_manual_request_validation_rejections(
    manual_context, monkeypatch, kwargs, supported_kinds, expected_status, expected_code
):
    if supported_kinds is not None:
        monkeypatch.setattr(
            request_service_module.MEDIA_PROVIDER_REGISTRY,
            "supported_source_kinds",
            lambda _provider_key: supported_kinds,
        )

    with pytest.raises(ApiError) as error:
        request_service_module.create_manual_request(
            client_id=manual_context.client.id, media_kind="video", **kwargs
        )

    assert error.value.status_code == expected_status
    if expected_code is not None:
        assert error.value.code == expected_code
    assert manual_context.provider.submissions == []


def test_manual_accepts_ed2k_and_http_direct_sources(manual_context):
    request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="video",
        source_uri=ED2K_URI,
        source_kind="ed2k",
    )
    ed2k_record = DownloadSubmissionRecord.get(
        DownloadSubmissionRecord.source_kind == "ed2k"
    )
    assert ed2k_record.resource_key == "ed2k:0123456789abcdef0123456789abcdef:12345"
    assert ed2k_record.info_hash == ""
    assert manual_context.provider.submissions[-1].resource_key == ed2k_record.resource_key

    request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="video",
        source_uri="https://cdn.example/movie.mp4?token=secret",
        source_kind="http",
    )
    http_record = DownloadSubmissionRecord.get(
        DownloadSubmissionRecord.source_kind == "http"
    )
    assert http_record.resource_key.startswith("http:")
    assert http_record.info_hash == ""
    assert manual_context.provider.submissions[-1].source_uri.startswith(
        "https://cdn.example/"
    )


def test_manual_resubmit_keeps_previous_display_name(manual_context):
    request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="video",
        source_uri=f"magnet:?xt=urn:btih:{HASH}",
        display_name="用户命名",
    )
    request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="video",
        source_uri=f"magnet:?xt=urn:btih:{HASH}",
    )

    assert DownloadTask.get(DownloadTask.remote_id == HASH).display_name == "用户命名"


@pytest.mark.parametrize("with_submission_record", [True, False])
def test_manual_rejects_already_imported_task(manual_context, with_submission_record):
    task = DownloadTask.create(
        client=manual_context.client,
        remote_id=HASH,
        name="already-imported",
        state="completed",
        progress=1.0,
        completed_source_ref={"path": "done"},
        import_status="completed",
        media_kind="jav",
        movie="ABC-123",
    )
    if with_submission_record:
        DownloadSubmissionRecord.create(
            client_id=manual_context.client.id,
            task_id=task.id,
            movie_number="ABC-123",
            indexer_name="manual",
            title="ABC-123",
            source_uri=f"magnet:?xt=urn:btih:{HASH}",
            info_hash=HASH,
            resource_key=f"bt:{HASH}",
        )

    with pytest.raises(ApiError) as error:
        request_service_module.create_manual_request(
            client_id=manual_context.client.id,
            media_kind="jav",
            source_uri=f"magnet:?xt=urn:btih:{HASH}",
            movie_number="ABC-123",
        )

    assert error.value.status_code == 409
    if with_submission_record:
        assert manual_context.provider.submissions == []
    else:
        assert error.value.code == "download_task_already_imported"
        assert error.value.details == {"task_id": task.id}
        record = (
            DownloadSubmissionRecord.select()
            .order_by(DownloadSubmissionRecord.id.desc())
            .get()
        )
        assert record.state == "failed"
        assert record.error_code == "download_task_already_imported"


def test_manual_jav_matches_existing_movie_number_case_insensitively(manual_context):
    Movie.create(javdb_id="th-n0646", movie_number="n0646", title="Tokyo Hot")

    result = request_service_module.create_manual_request(
        client_id=manual_context.client.id,
        media_kind="jav",
        source_uri=f"magnet:?xt=urn:btih:{HASH}",
        movie_number="N0646",
    )

    assert DownloadTask.get_by_id(result.task.id).movie == "n0646"
    assert DownloadSubmissionRecord.get().movie_number == "n0646"


def test_quota_exceeded_records_cooldown_respects_auto_and_clears_on_manual_probe(
    manual_context,
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    from src.plugins.provider_protocol import ProviderOperationError
    from src.schema.transfers.downloads import DownloadClientResource
    from src.service.transfers.downloads.common import (
        MAX_QUOTA_COOLDOWN,
        resolve_quota_cooldown_until,
    )

    reset_at = datetime.now(timezone.utc) + timedelta(hours=4)

    class QuotaAwareProvider(FakeProvider):
        def __init__(self) -> None:
            super().__init__()
            self.fail_quota = True

        def submit(self, *, submission):
            if self.fail_quota:
                raise ProviderOperationError(
                    provider_key="demo",
                    operation="submit_download",
                    code="quota_exceeded",
                    safe_message="今日云添加次数已达上限",
                    retryable=False,
                    reset_at=reset_at,
                )
            return super().submit(submission=submission)

    provider = QuotaAwareProvider()
    manual_context.provider = provider

    with patch.object(request_service_module, "download_provider", return_value=provider):
        with pytest.raises(ApiError) as caught:
            request_service_module.create_manual_request(
                client_id=manual_context.client.id,
                media_kind="jav",
                source_uri=f"magnet:?xt=urn:btih:{HASH}",
                movie_number="ABC-123",
                respect_quota_cooldown=True,
            )
        assert caught.value.status_code == 429
        assert caught.value.code == "provider_quota_exceeded"
        assert caught.value.details["reset_at"] == reset_at.isoformat()

        stored = DownloadClient.get_by_id(manual_context.client.id)
        assert stored.quota_exhausted_until is not None
        assert stored.quota_exhausted_reason == "今日云添加次数已达上限"
        resource = DownloadClientResource.from_model(stored)
        assert resource.quota_exhausted_until == stored.quota_exhausted_until
        assert resource.quota_exhausted_reason == "今日云添加次数已达上限"

        # 冷却期内，自动路径直接拒绝且不写提交记录、不打远端。
        records_before = DownloadSubmissionRecord.select().count()
        with pytest.raises(ApiError) as cooled:
            request_service_module.create_manual_request(
                client_id=manual_context.client.id,
                media_kind="jav",
                source_uri=f"magnet:?xt=urn:btih:{HASH}",
                movie_number="ABC-123",
                respect_quota_cooldown=True,
            )
        assert cooled.value.status_code == 429
        assert cooled.value.code == "provider_quota_exceeded"
        assert DownloadSubmissionRecord.select().count() == records_before

        # 冷却期内，本地已进入导入流程的资源仍优先走零出网 409 短路，不误报配额不足。
        imported_hash = "fedcba9876543210fedcba9876543210fedcba98"
        imported_task = DownloadTask.create(
            client=manual_context.client,
            remote_id=imported_hash,
            name="imported",
            state="completed",
            progress=1.0,
            completed_source_ref={"path": "done"},
            import_status="completed",
            media_kind="jav",
            movie="IMP-001",
        )
        DownloadSubmissionRecord.create(
            client_id=manual_context.client.id,
            task_id=imported_task.id,
            movie_number="IMP-001",
            indexer_name="manual",
            title="IMP-001",
            source_uri=f"magnet:?xt=urn:btih:{imported_hash}",
            info_hash=imported_hash,
            resource_key=f"bt:{imported_hash}",
        )
        with pytest.raises(ApiError) as imported_err:
            request_service_module.create_manual_request(
                client_id=manual_context.client.id,
                media_kind="jav",
                source_uri=f"magnet:?xt=urn:btih:{imported_hash}",
                movie_number="IMP-001",
                respect_quota_cooldown=True,
            )
        assert imported_err.value.status_code == 409
        assert imported_err.value.code == "download_task_already_imported"

        # 手动路径（默认 respect_quota_cooldown=False）绕过冷却探测恢复，成功后立即解除冷却。
        provider.fail_quota = False
        result = request_service_module.create_manual_request(
            client_id=manual_context.client.id,
            media_kind="jav",
            source_uri=f"magnet:?xt=urn:btih:{HASH}",
            movie_number="ABC-123",
        )
        assert result.created is True
        cleared = DownloadClient.get_by_id(manual_context.client.id)
        assert cleared.quota_exhausted_until is None
        assert cleared.quota_exhausted_reason is None

    now = datetime(2026, 12, 10, 12, 0, 0)
    aware_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    far_reset = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    assert resolve_quota_cooldown_until(far_reset, now=now) == now + MAX_QUOTA_COOLDOWN
    assert resolve_quota_cooldown_until(far_reset, now=aware_now) == now + MAX_QUOTA_COOLDOWN
    assert resolve_quota_cooldown_until(None, now=now) == now + timedelta(hours=1)
