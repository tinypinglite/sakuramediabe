import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src.api.exception.errors import ApiError
from src.model import (
    DownloadClient,
    DownloadResourceBlacklist,
    DownloadSubmissionRecord,
    DownloadTask,
    Indexer,
    IndexerDownloadClient,
    MediaLibrary,
    Movie,
)
from src.plugins.provider_protocol import ProviderOperationError, RemoteDownloadTask
from src.schema.transfers.downloads import DownloadRequestCreateRequest
from src.service.transfers.downloads import request_service, task_service
from src.service.transfers.downloads import source_resolver as resource_hash

HASH = "0123456789abcdef0123456789abcdef01234567"
OTHER_HASH = "abcdef0123456789abcdef0123456789abcdef01"
ED2K_MD4 = "0123456789abcdef0123456789abcdef"
ED2K_SIZE = 2 * 1024**3
ED2K_URI = f"ed2k://|file|TEST-001.mp4|{ED2K_SIZE}|{ED2K_MD4}|/"
ED2K_KEY = f"ed2k:{ED2K_MD4}:{ED2K_SIZE}"
BASE32_HASH = base64.b32encode(bytes.fromhex(HASH)).decode()
TORRENT_INFO = (
    b"d6:lengthi1e4:name8:test.mkv12:piece lengthi16384e6:pieces20:" + b"a" * 20 + b"e"
)
TORRENT = b"d4:info" + TORRENT_INFO + b"e"
TORRENT_HASH = hashlib.sha1(TORRENT_INFO).hexdigest()
_REAL_HTTPX_CLIENT = httpx.Client


def _http(monkeypatch, handler):
    monkeypatch.setattr(
        resource_hash.httpx,
        "Client",
        lambda **kwargs: _REAL_HTTPX_CLIENT(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )


@pytest.mark.parametrize(
    "uri",
    [
        f"magnet:?xt=urn:btih:{HASH}",
        f"magnet:?dn=another-name&xt=urn:btih:{HASH.upper()}&tr=https://tracker.test",
        f"magnet:?xt=urn:btih:{BASE32_HASH.lower()}",
        f"magnet://?xt=urn%3Abtih%3A{HASH}",
    ],
)
def test_magnet_variants_have_same_hash(uri):
    resolved = resource_hash.resolve_candidate_download_source(uri)
    assert resolved.kind == "magnet"
    assert resolved.info_hash == HASH
    assert resolved.resource_key == f"bt:{HASH}"


def test_candidate_source_resolves_ed2k_torrent_and_redirects(monkeypatch):
    direct_ed2k = resource_hash.resolve_candidate_download_source(ED2K_URI)
    assert direct_ed2k.kind == "ed2k"
    assert direct_ed2k.source_uri == ED2K_URI
    assert direct_ed2k.resource_key == ED2K_KEY
    assert direct_ed2k.info_hash is None
    assert direct_ed2k.display_name == "TEST-001.mp4"

    _http(monkeypatch, lambda _r: httpx.Response(200, content=TORRENT))
    torrent_resolved = resource_hash.resolve_candidate_download_source(
        "https://indexer.test/file"
    )
    assert torrent_resolved.kind == "torrent"
    assert torrent_resolved.info_hash == TORRENT_HASH
    assert torrent_resolved.resource_key == f"bt:{TORRENT_HASH}"
    assert torrent_resolved.torrent_bytes == TORRENT

    magnet_target = f"magnet:?xt=urn:btih:{HASH}"
    _http(
        monkeypatch,
        lambda _r: httpx.Response(302, headers={"location": magnet_target}),
    )
    redirect_magnet = resource_hash.resolve_candidate_download_source(
        "https://indexer.test/file"
    )
    assert redirect_magnet.kind == "magnet"
    assert redirect_magnet.source_uri == magnet_target
    assert redirect_magnet.info_hash == HASH

    _http(
        monkeypatch,
        lambda _r: httpx.Response(302, headers={"location": ED2K_URI}),
    )
    redirect_ed2k = resource_hash.resolve_candidate_download_source(
        "https://prowlarr.test/1/download?token=abc"
    )
    assert redirect_ed2k.kind == "ed2k"
    assert redirect_ed2k.source_uri == ED2K_URI
    assert redirect_ed2k.resource_key == ED2K_KEY
    assert redirect_ed2k.info_hash is None

    requests: list[str] = []

    def relative(request):
        requests.append(str(request.url))
        if request.url.path == "/entry":
            return httpx.Response(302, headers={"location": "/file"})
        return httpx.Response(200, content=TORRENT)

    _http(monkeypatch, relative)
    chained = resource_hash.resolve_candidate_download_source(
        "https://indexer.test/entry"
    )
    assert chained.kind == "torrent"
    assert chained.info_hash == TORRENT_HASH
    assert chained.source_uri == "https://indexer.test/file"
    assert requests == ["https://indexer.test/entry", "https://indexer.test/file"]


@pytest.mark.parametrize("status,expected", [(404, 404), (403, 422), (500, 503)])
def test_http_failures_are_safe_api_errors(monkeypatch, status, expected):
    _http(monkeypatch, lambda _r: httpx.Response(status))
    with pytest.raises(ApiError) as error:
        resource_hash.resolve_candidate_download_source(
            "https://indexer.test/file?apikey=private"
        )
    assert error.value.status_code == expected
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    ("mode", "match"),
    [
        ("size", "大小限制"),
        ("redirect_loop", "重定向次数"),
        ("invalid_content", "种子文件无效"),
    ],
)
def test_torrent_guardrails_reject_oversize_loop_and_invalid_body(
    monkeypatch, mode, match
):
    requests: list[httpx.Request] = []
    if mode == "size":
        monkeypatch.setattr(resource_hash, "MAX_TORRENT_BYTES", 5)
        _http(monkeypatch, lambda _r: httpx.Response(200, content=b"123456"))
    elif mode == "redirect_loop":
        _http(
            monkeypatch,
            lambda req: (
                requests.append(req),
                httpx.Response(302, headers={"location": "/again"}),
            )[1],
        )
    else:
        _http(monkeypatch, lambda _r: httpx.Response(200, content=b"<html>login</html>"))

    with pytest.raises(ApiError, match=match):
        resource_hash.resolve_candidate_download_source("https://indexer.test/file")
    if mode == "redirect_loop":
        assert len(requests) == resource_hash.MAX_HTTP_REDIRECTS + 1


@pytest.fixture
def downloads(test_db, monkeypatch):
    library = MediaLibrary.create(
        name="local", provider_key="local", provider_config={}
    )
    client = DownloadClient.create(name="qB", library=library, provider_config={})
    provider = SimpleNamespace(
        submit=Mock(
            return_value=RemoteDownloadTask(
                remote_id=HASH,
                name="TEST-001",
                state="queued",
                progress=0,
                completed_source_ref=None,
            )
        ),
        delete_task=Mock(),
    )
    monkeypatch.setattr(
        request_service, "_resolve_client", lambda _payload, **_kw: client
    )
    monkeypatch.setattr(
        "src.service.transfers.downloads.request_service.download_provider",
        lambda _client: provider,
    )
    monkeypatch.setattr(
        "src.service.transfers.downloads.task_service.download_provider",
        lambda _client: provider,
    )
    monkeypatch.setattr(
        request_service.MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda provider_key: (
            frozenset({"magnet", "torrent", "ed2k", "http"})
            if provider_key == "cloud115"
            else frozenset({"magnet", "torrent"})
        ),
    )
    monkeypatch.setattr(
        request_service.MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda provider_key: provider_key == "local",
    )
    return client, provider


def _payload(info_hash: str = HASH) -> DownloadRequestCreateRequest:
    return DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": f"magnet:?xt=urn:btih:{info_hash}",
            "indexer_name": "indexer",
            "title": "TEST-001",
            "size_bytes": 1024**3,
            "seeders": 10,
        },
    )


def _task(client, status: str, info_hash: str = HASH) -> DownloadTask:
    return DownloadTask.create(
        client=client,
        movie="TEST-001",
        name="TEST-001",
        remote_id=info_hash,
        state="completed",
        import_status=status,
    )


@pytest.mark.parametrize(
    ("status", "blocked"),
    [("failed", True), ("skipped", True), ("pending", False), ("completed", False)],
)
@pytest.mark.parametrize("delete_files", [True, False])
def test_only_failed_and_skipped_deletions_blacklist_old_tasks(
    downloads, status, blocked, delete_files
):
    client, provider = downloads
    task = _task(client, status, HASH.upper())
    task_service.delete_task(task.id, delete_files=delete_files)
    assert DownloadTask.get_or_none(task.id) is None
    assert DownloadResourceBlacklist.select().exists() is blocked
    if blocked:
        assert DownloadResourceBlacklist.get().info_hash == HASH
    provider.delete_task.assert_called_once_with(
        remote_id=HASH.upper(), delete_files=delete_files
    )


def test_running_import_cannot_be_deleted(downloads):
    client, provider = downloads
    task = _task(client, "running")
    with pytest.raises(ApiError) as error:
        task_service.delete_task(task.id, delete_files=True)
    assert error.value.status_code == 409
    provider.delete_task.assert_not_called()
    assert DownloadTask.get_or_none(task.id) is not None
    assert not DownloadResourceBlacklist.select().exists()


@pytest.mark.parametrize(
    ("code", "deleted"), [("unavailable", False), ("source_not_found", True)]
)
def test_remote_delete_errors(downloads, code, deleted):
    client, provider = downloads
    task = _task(client, "failed")
    provider.delete_task.side_effect = ProviderOperationError(
        provider_key="local",
        operation="delete_task",
        code=code,
        safe_message="删除失败",
        retryable=False,
    )
    if deleted:
        task_service.delete_task(task.id, delete_files=True)
    else:
        with pytest.raises(ApiError):
            task_service.delete_task(task.id, delete_files=True)
    assert (DownloadTask.get_or_none(task.id) is None) is deleted
    assert DownloadResourceBlacklist.select().exists() is deleted


def test_repeated_hash_deletion_is_idempotent(downloads):
    client, _provider = downloads
    for _ in range(2):
        task = _task(client, "skipped")
        task_service.delete_task(task.id, delete_files=True)
    assert DownloadResourceBlacklist.select().count() == 1


def test_submit_delete_and_cross_client_resubmit_cycle(downloads, monkeypatch):
    client, provider = downloads
    response = request_service.create_request(_payload())
    record = DownloadSubmissionRecord.get()
    assert (record.info_hash, record.state, record.remote_id, record.task_id) == (
        HASH,
        "submitted",
        HASH,
        response.task.id,
    )
    task = DownloadTask.get_by_id(response.task.id)
    task.import_status = "failed"
    task.save()
    task_service.delete_task(task.id, delete_files=True)
    client.delete_instance()
    # 提交历史只增不改，记录保持 submitted。
    assert DownloadSubmissionRecord.get_by_id(record.id).state == "submitted"

    library = MediaLibrary.create(
        name="cloud", provider_key="cloud115", provider_config={}
    )
    other_client = DownloadClient.create(
        name="115", library=library, provider_config={}
    )
    monkeypatch.setattr(
        request_service, "_resolve_client", lambda _p, **_kw: other_client
    )
    with pytest.raises(ApiError) as error:
        request_service.create_request(_payload(BASE32_HASH))
    assert error.value.code == "download_source_blacklisted"
    assert provider.submit.call_count == 1

    provider.submit.return_value = RemoteDownloadTask(
        remote_id=OTHER_HASH,
        name="TEST-001",
        state="queued",
        progress=0,
        completed_source_ref=None,
    )
    assert request_service.create_request(_payload(OTHER_HASH)).created
    assert provider.submit.call_count == 2


def test_each_submission_is_recorded_when_provider_returns_existing_task(downloads):
    first = request_service.create_request(_payload())
    second = request_service.create_request(_payload())
    assert first.created and not second.created
    assert first.task.id == second.task.id
    assert DownloadSubmissionRecord.select().count() == 2
    assert {r.task_id for r in DownloadSubmissionRecord.select()} == {first.task.id}


def test_submission_folder_name_and_long_title_persistence(downloads):
    _client, provider = downloads
    payload = _payload()
    payload.candidate.title = "TEST-001 " + "x" * 400

    request_service.create_request(payload)

    assert provider.submit.call_args.kwargs["submission"].display_name == (
        f"TEST-001-{HASH[:6]}"
    )
    assert DownloadSubmissionRecord.get().title == payload.candidate.title


@pytest.mark.parametrize(
    ("error", "expected_exc", "expected_error_code"),
    [
        (
            ProviderOperationError(
                provider_key="local",
                operation="submit",
                code="unavailable",
                safe_message="不可用",
                retryable=True,
            ),
            ApiError,
            "unavailable",
        ),
        (RuntimeError("provider failed"), RuntimeError, "RuntimeError"),
    ],
)
def test_submission_failure_records_history(
    downloads, error, expected_exc, expected_error_code
):
    _client, provider = downloads
    provider.submit.side_effect = error

    with pytest.raises(expected_exc):
        request_service.create_request(_payload())

    record = DownloadSubmissionRecord.get()
    assert record.state == "failed"
    assert record.error_code == expected_error_code
    assert record.task_id is None
    assert not DownloadTask.select().exists()
    assert not DownloadResourceBlacklist.select().exists()


def test_media_replacement_pending_cleared_only_on_new_submission(downloads):
    _client, provider = downloads
    movie = Movie.create(
        movie_number="TEST-001",
        title="replacement",
        is_subscribed=True,
        media_replacement_pending=True,
    )

    provider.submit.side_effect = ProviderOperationError(
        provider_key="local",
        operation="submit",
        code="unavailable",
        safe_message="不可用",
        retryable=True,
    )
    with pytest.raises(ApiError):
        request_service.create_request(_payload())
    assert Movie.get_by_id(movie.id).media_replacement_pending is True

    provider.submit.side_effect = None
    assert request_service.create_request(_payload()).created is True
    assert Movie.get_by_id(movie.id).media_replacement_pending is False

    # 复用已有远端任务不会重新下载，补库标记必须保留。
    Movie.update(media_replacement_pending=True).where(Movie.id == movie.id).execute()
    assert request_service.create_request(_payload()).created is False
    assert Movie.get_by_id(movie.id).media_replacement_pending is True


def test_invalid_timeout_and_blacklisted_sources_never_reach_provider(
    downloads, monkeypatch
):
    _client, provider = downloads
    with pytest.raises(ApiError):
        request_service.create_request(_payload("invalid"))

    def timeout(request):
        raise httpx.ReadTimeout("private source URL", request=request)

    _http(monkeypatch, timeout)
    payload = _payload()
    payload.candidate.source_uri = "https://indexer.test/file?apikey=private"
    with pytest.raises(ApiError) as error:
        request_service.create_request(payload)
    assert error.value.status_code == 503
    assert "private" not in str(error.value)

    DownloadResourceBlacklist.create(
        resource_key=f"bt:{TORRENT_HASH}", info_hash=TORRENT_HASH
    )
    _http(monkeypatch, lambda _r: httpx.Response(200, content=TORRENT))
    payload.candidate.source_uri = "https://another-indexer.test/new-url"
    with pytest.raises(ApiError) as error:
        request_service.create_request(payload)
    assert error.value.code == "download_source_blacklisted"

    provider.submit.assert_not_called()
    assert not DownloadSubmissionRecord.select().exists()


def test_delete_uses_recorded_hash_and_rejects_unknown_legacy_hash(downloads):
    client, provider = downloads
    provider.submit.return_value = RemoteDownloadTask(
        remote_id="opaque-id",
        name="TEST-001",
        state="queued",
        progress=0,
        completed_source_ref=None,
    )
    response = request_service.create_request(_payload())
    task = DownloadTask.get_by_id(response.task.id)
    task.import_status = "skipped"
    task.save()
    task_service.delete_task(task.id, delete_files=True)
    assert DownloadResourceBlacklist.get().info_hash == HASH
    assert DownloadSubmissionRecord.get().remote_id == "opaque-id"

    legacy = _task(client, "failed", "not-a-hash")
    provider.delete_task.reset_mock()
    with pytest.raises(ApiError) as error:
        task_service.delete_task(legacy.id, delete_files=True)
    assert error.value.code == "invalid_download_resource_hash"
    provider.delete_task.assert_not_called()
    assert DownloadTask.get_or_none(legacy.id) is not None


def test_candidate_ed2k_capability_check_submission_and_blacklist_cycle(
    downloads, monkeypatch
):
    _qb_client, provider = downloads
    payload = DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": ED2K_URI,
            "indexer_name": "ltxlib",
            "title": "TEST-001-LTX",
            "size_bytes": ED2K_SIZE,
            "seeders": 0,
        },
    )

    # qB 不支持 eD2k，必须在提交前拦截且不写提交记录。
    with pytest.raises(ApiError) as unsupported:
        request_service.create_request(payload)
    assert unsupported.value.status_code == 422
    assert unsupported.value.code == "download_source_unsupported"
    provider.submit.assert_not_called()
    assert not DownloadSubmissionRecord.select().exists()

    # 切到支持 eD2k 的 115 下载器可正常提交、失败删除拉黑，再提交即拦截。
    cloud_library = MediaLibrary.create(
        name="cloud-115", provider_key="cloud115", provider_config={}
    )
    cloud_client = DownloadClient.create(
        name="115", library=cloud_library, provider_config={}
    )
    monkeypatch.setattr(
        request_service, "_resolve_client", lambda _p, **_kw: cloud_client
    )
    provider.submit.return_value = RemoteDownloadTask(
        remote_id="115-ed2k-task",
        name="TEST-001",
        state="queued",
        progress=0,
        completed_source_ref=None,
    )

    created = request_service.create_request(payload)
    assert created.created is True
    submission = provider.submit.call_args.kwargs["submission"]
    assert submission.source_kind == "ed2k"
    assert submission.source_uri == ED2K_URI
    assert submission.resource_key == ED2K_KEY
    assert submission.torrent_bytes is None

    record = DownloadSubmissionRecord.get()
    assert record.source_kind == "ed2k"
    assert record.resource_key == ED2K_KEY
    assert record.info_hash == ""

    task = DownloadTask.get_by_id(created.task.id)
    task.import_status = "failed"
    task.save()
    task_service.delete_task(task.id, delete_files=True)

    entry = DownloadResourceBlacklist.get()
    assert entry.resource_key == ED2K_KEY
    assert entry.info_hash is None

    with pytest.raises(ApiError) as blocked:
        request_service.create_request(payload)
    assert blocked.value.code == "download_source_blacklisted"


def test_candidate_http_torrent_passes_bytes_only_when_supported_and_normalizes_ed2k_redirect(
    downloads, monkeypatch
):
    qb_client, provider = downloads
    _http(monkeypatch, lambda _r: httpx.Response(200, content=TORRENT))
    torrent_payload = DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": "https://indexer.test/file.torrent",
            "indexer_name": "pt",
            "title": "TEST-001",
            "size_bytes": 1024**3,
            "seeders": 10,
        },
    )
    request_service.create_request(torrent_payload)
    qb_submission = provider.submit.call_args.kwargs["submission"]
    assert qb_submission.source_kind == "torrent"
    assert qb_submission.torrent_bytes == TORRENT

    cloud_library = MediaLibrary.create(
        name="cloud-115-redirect", provider_key="cloud115", provider_config={}
    )
    cloud_client = DownloadClient.create(
        name="115-redirect", library=cloud_library, provider_config={}
    )
    monkeypatch.setattr(
        request_service, "_resolve_client", lambda _p, **_kw: cloud_client
    )
    request_service.create_request(torrent_payload)
    cloud_torrent_submission = provider.submit.call_args.kwargs["submission"]
    assert cloud_torrent_submission.source_kind == "torrent"
    assert cloud_torrent_submission.torrent_bytes is None

    _http(monkeypatch, lambda _r: httpx.Response(302, headers={"location": ED2K_URI}))
    redirect_payload = DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": "https://prowlarr.test/1/download?id=99",
            "indexer_name": "ltxlib",
            "title": "TEST-001-LTX",
            "size_bytes": ED2K_SIZE,
            "seeders": 0,
        },
    )
    request_service.create_request(redirect_payload)
    redirect_submission = provider.submit.call_args.kwargs["submission"]
    assert redirect_submission.source_kind == "ed2k"
    assert redirect_submission.source_uri == ED2K_URI
    assert redirect_submission.resource_key == ED2K_KEY
    latest_record = (
        DownloadSubmissionRecord.select()
        .order_by(DownloadSubmissionRecord.id.desc())
        .get()
    )
    assert latest_record.source_uri == ED2K_URI
    assert latest_record.source_kind == "ed2k"
    assert latest_record.resource_key == ED2K_KEY
    assert qb_client.id != cloud_client.id


def test_create_request_without_client_id_routes_direct_and_redirected_ed2k_to_compatible_client(
    test_db, monkeypatch
):
    qb_library = MediaLibrary.create(
        name="qb-lib", provider_key="local", provider_config={}
    )
    cloud_library = MediaLibrary.create(
        name="cloud-lib", provider_key="cloud115", provider_config={}
    )
    qb_client = DownloadClient.create(name="qB", library=qb_library, provider_config={})
    cloud_client = DownloadClient.create(
        name="115", library=cloud_library, provider_config={}
    )
    indexer = Indexer.create(name="mixed", url="http://mixed/api", kind="bt")
    IndexerDownloadClient.create(indexer=indexer, download_client=qb_client)
    IndexerDownloadClient.create(indexer=indexer, download_client=cloud_client)

    submitted_clients: list[int] = []
    provider = SimpleNamespace(
        submit=Mock(
            side_effect=lambda **kwargs: RemoteDownloadTask(
                remote_id=f"remote-{len(submitted_clients)}",
                name="TEST-001",
                state="queued",
                progress=0,
                completed_source_ref=None,
            )
        )
    )

    def fake_provider(client):
        submitted_clients.append(client.id)
        return provider

    monkeypatch.setattr(request_service, "download_provider", fake_provider)
    monkeypatch.setattr(
        request_service.MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda provider_key: (
            frozenset({"magnet", "torrent", "ed2k", "http"})
            if provider_key == "cloud115"
            else frozenset({"magnet", "torrent"})
        ),
    )

    direct_payload = DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": ED2K_URI,
            "indexer_name": "mixed",
            "title": "TEST-001-DIRECT-ED2K",
            "size_bytes": ED2K_SIZE,
            "seeders": 0,
        },
    )
    direct_result = request_service.create_request(direct_payload)
    assert direct_result.task.client_id == cloud_client.id

    _http(monkeypatch, lambda _r: httpx.Response(302, headers={"location": ED2K_URI}))
    redirect_payload = DownloadRequestCreateRequest(
        movie_number="TEST-001",
        candidate={
            "source_uri": "https://prowlarr.test/1/download?id=101",
            "indexer_name": "mixed",
            "title": "TEST-001-REDIRECT-ED2K",
            "size_bytes": ED2K_SIZE,
            "seeders": 0,
        },
    )
    redirect_result = request_service.create_request(redirect_payload)
    assert redirect_result.task.client_id == cloud_client.id
    assert submitted_clients == [cloud_client.id, cloud_client.id]
