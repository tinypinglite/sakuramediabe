"""插件下载门面契约：目标下载器固定且提交沿用宿主请求链路。"""

from types import SimpleNamespace

import pytest

from src.api.exception.errors import ApiError
from src.model import DownloadClient, DownloadTask, MediaLibrary
from src.plugins import (
    PluginContext,
    PluginDownloadCandidate,
    PluginDownloadResult,
    PluginDownloadTarget,
    PluginDownloadTask,
)
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
from src.schema.transfers.downloads import DownloadCandidateResource
from src.service.transfers.downloads import request_service, search_service


def _client(name: str = "qBittorrent"):
    library = MediaLibrary.create(
        name=f"{name} 媒体库",
        provider_key="local",
        provider_config={},
    )
    return DownloadClient.create(name=name, library=library, provider_config={})


def _raw_candidate(client: DownloadClient) -> DownloadCandidateResource:
    return DownloadCandidateResource(
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        indexer_name="indexer",
        indexer_kind="pt",
        resolved_client_id=client.id,
        resolved_client_name=client.name,
        download_clients=[{"id": client.id, "name": client.name}],
        movie_number="ABC-001",
        title="ABC-001 1080p",
        size_bytes=1024,
        seeders=8,
    )


def test_search_candidates_are_bound_to_requested_client(test_db, tmp_path, monkeypatch):
    client = _client()
    calls = []

    def fake_search(**kwargs):
        calls.append(kwargs)
        return [_raw_candidate(client)]

    monkeypatch.setattr(search_service, "search_candidates", fake_search)

    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    target = downloads.get_target(client.id)
    assert target == PluginDownloadTarget(
        download_client_id=client.id,
        download_client_name=client.name,
        library_id=client.library_id,
        library_name=client.library.name,
        provider_key="local",
        supported_source_kinds=(),
    )

    candidates = downloads.search_candidates(
        movie_number="abc-001",
        download_client_id=client.id,
        indexer_kind="pt",
    )

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.download_client_id == client.id
    assert candidate.library_id == client.library_id
    assert candidate.library_name == client.library.name
    assert candidate.provider_key == "local"
    assert calls == [{
        "movie_number": "abc-001",
        "indexer_kind": "pt",
        "download_client_id": client.id,
    }]


def test_submit_reuses_host_request_service_with_explicit_client(
    test_db,
    tmp_path,
    monkeypatch,
):
    client = _client()
    candidate = PluginDownloadCandidate(
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        indexer_name="indexer",
        indexer_kind="pt",
        download_client_id=client.id,
        download_client_name=client.name,
        library_id=client.library_id,
        library_name=client.library.name,
        provider_key="local",
        movie_number="ABC-001",
        title="ABC-001 1080p",
        size_bytes=1024,
        seeders=8,
    )
    captured = {}

    def fake_create_request(payload):
        captured["payload"] = payload
        return SimpleNamespace(task=SimpleNamespace(id=42), created=True)

    monkeypatch.setattr(request_service, "create_request", fake_create_request)

    result = PluginContext("download_demo", {}, tmp_path).downloads.submit(
        movie_number="abc-001",
        candidate=candidate,
    )

    assert result == PluginDownloadResult(task_id=42, created=True)
    assert captured["payload"].client_id == client.id
    assert captured["payload"].movie_number == "ABC-001"
    assert captured["payload"].candidate.source_uri == candidate.source_uri


def test_submit_rejects_stale_library_target(test_db, tmp_path, monkeypatch):
    client = _client()
    candidate = PluginDownloadCandidate(
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        indexer_name="indexer",
        indexer_kind="pt",
        download_client_id=client.id,
        download_client_name=client.name,
        library_id=client.library_id,
        library_name=client.library.name,
        provider_key="different-provider",
        movie_number="ABC-001",
        title="ABC-001",
        size_bytes=1,
        seeders=1,
    )
    called = False

    def fake_create_request(payload):
        del payload
        nonlocal called
        called = True
        raise AssertionError("stale candidate must not reach request service")

    monkeypatch.setattr(request_service, "create_request", fake_create_request)

    with pytest.raises(ApiError) as caught:
        PluginContext("download_demo", {}, tmp_path).downloads.submit(
            movie_number="ABC-001",
            candidate=candidate,
        )

    assert caught.value.status_code == 409
    assert caught.value.code == "plugin_download_candidate_stale"
    assert called is False


def test_submit_torrent_reuses_manual_request_with_bytes(
    test_db,
    tmp_path,
    monkeypatch,
):
    client = _client()
    captured = {}

    def fake_create_manual_request(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(task=SimpleNamespace(id=42), created=True)

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda provider_key: provider_key == "local",
    )
    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        fake_create_manual_request,
    )

    result = PluginContext("download_demo", {}, tmp_path).downloads.submit_torrent(
        movie_number="abc-001",
        torrent_bytes=b"torrent-bytes",
        title="ABC-001 1080p",
        download_client_id=client.id,
    )

    assert result == PluginDownloadResult(task_id=42, created=True)
    assert captured == {
        "client_id": client.id,
        "media_kind": "jav",
        "torrent_bytes": b"torrent-bytes",
        "movie_number": "abc-001",
        "display_name": "ABC-001 1080p",
    }


def test_submit_torrent_rejects_provider_without_bytes_support(
    test_db,
    tmp_path,
    monkeypatch,
):
    client = _client()
    called = False

    def fake_create_manual_request(**kwargs):
        nonlocal called
        called = True
        raise AssertionError("unsupported provider must not receive torrent bytes")

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda provider_key: False,
    )
    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        fake_create_manual_request,
    )

    with pytest.raises(ApiError) as caught:
        PluginContext("download_demo", {}, tmp_path).downloads.submit_torrent(
            movie_number="ABC-001",
            torrent_bytes=b"torrent-bytes",
            title="ABC-001 1080p",
            download_client_id=client.id,
        )

    assert caught.value.status_code == 422
    assert caught.value.code == "plugin_torrent_bytes_unsupported"
    assert called is False


@pytest.mark.parametrize("torrent_bytes", [b"", bytearray(b"torrent")])
def test_submit_torrent_requires_complete_bytes(
    test_db,
    tmp_path,
    monkeypatch,
    torrent_bytes,
):
    client = _client()
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "supports_torrent_bytes",
        lambda provider_key: True,
    )

    if isinstance(torrent_bytes, bytearray):
        with pytest.raises(TypeError, match="torrent_bytes"):
            PluginContext("download_demo", {}, tmp_path).downloads.submit_torrent(
                movie_number="ABC-001",
                torrent_bytes=torrent_bytes,
                title="ABC-001 1080p",
                download_client_id=client.id,
            )
        return

    with pytest.raises(ApiError) as caught:
        PluginContext("download_demo", {}, tmp_path).downloads.submit_torrent(
            movie_number="ABC-001",
            torrent_bytes=torrent_bytes,
            title="ABC-001 1080p",
            download_client_id=client.id,
        )

    assert caught.value.code == "invalid_download_torrent"


def test_list_targets_returns_all_configured_clients(test_db, tmp_path):
    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    assert downloads.list_targets() == ()
    first = _client("first")
    second = _client("second")
    assert downloads.list_targets() == (
        downloads.get_target(first.id),
        downloads.get_target(second.id),
    )


def test_search_without_client_preserves_each_host_target(test_db, tmp_path, monkeypatch):
    first = _client("first")
    second = _client("second")
    calls = []

    def fake_search(**kwargs):
        calls.append(kwargs)
        return [_raw_candidate(second), _raw_candidate(first), _raw_candidate(second)]

    monkeypatch.setattr(search_service, "search_candidates", fake_search)
    candidates = PluginContext("download_demo", {}, tmp_path).downloads.search_candidates(
        movie_number="ABC-001",
    )
    assert [(item.download_client_id, item.library_id) for item in candidates] == [
        (second.id, second.library_id),
        (first.id, first.library_id),
        (second.id, second.library_id),
    ]
    assert calls == [{
        "movie_number": "ABC-001", "indexer_kind": None, "download_client_id": None,
    }]


def test_search_without_client_returns_empty_results(tmp_path, monkeypatch):
    monkeypatch.setattr(search_service, "search_candidates", lambda **kwargs: [])
    assert PluginContext("download_demo", {}, tmp_path).downloads.search_candidates(
        movie_number="ABC-001",
    ) == ()


@pytest.mark.parametrize("client_id", [0, -1, True, "1"])
def test_search_rejects_invalid_explicit_client_id(tmp_path, client_id):
    with pytest.raises(ValueError, match="download_client_id"):
        PluginContext("download_demo", {}, tmp_path).downloads.search_candidates(
            movie_number="ABC-001", download_client_id=client_id,
        )


def test_search_rejects_host_target_mismatch(test_db, tmp_path, monkeypatch):
    first = _client("first")
    second = _client("second")
    monkeypatch.setattr(
        search_service, "search_candidates", lambda **kwargs: [_raw_candidate(second)],
    )
    with pytest.raises(ApiError) as caught:
        PluginContext("download_demo", {}, tmp_path).downloads.search_candidates(
            movie_number="ABC-001", download_client_id=first.id,
        )
    assert caught.value.code == "plugin_download_candidate_target_mismatch"


def test_submit_source_creates_manual_download(test_db, tmp_path, monkeypatch):
    client = _client()
    captured = {}

    def fake_create_manual_request(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(task=SimpleNamespace(id=42), created=True)

    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        fake_create_manual_request,
    )

    result = PluginContext("download_demo", {}, tmp_path).downloads.submit_source(
        movie_number="ABC-001",
        source_uri="ed2k://|file|ABC-001.mkv|1024|ABCDEF|/",
        source_kind="ed2k",
        download_client_id=client.id,
        display_name="ABC-001 破解版",
    )

    assert result == PluginDownloadResult(task_id=42, created=True)
    assert captured["movie_number"] == "ABC-001"
    assert captured["source_kind"] == "ed2k"
    assert captured["display_name"] == "ABC-001 破解版"


def test_submit_source_reuses_active_task_without_submitting(
    test_db, tmp_path, monkeypatch
):
    client = _client()
    task = DownloadTask.create(
        client=client,
        remote_id="remote-1",
        name="ABC-002",
        state="downloading",
        progress=0,
        import_status="pending",
        movie="ABC-002",
    )
    submitted = []
    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        lambda **kwargs: submitted.append(kwargs),
    )

    result = PluginContext("download_demo", {}, tmp_path).downloads.submit_source(
        movie_number="abc-002",
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        source_kind="magnet",
        download_client_id=client.id,
    )

    assert result == PluginDownloadResult(task_id=task.id, created=False)
    assert submitted == []


def test_list_tasks_reports_active_state(test_db, tmp_path):
    client = _client()
    active = DownloadTask.create(
        client=client,
        remote_id="remote-active",
        name="ABC-003",
        state="queued",
        progress=0,
        import_status="pending",
        movie="ABC-003",
    )
    finished = DownloadTask.create(
        client=client,
        remote_id="remote-done",
        name="ABC-004",
        state="completed",
        progress=100,
        import_status="succeeded",
        movie="ABC-004",
    )

    tasks = PluginContext("download_demo", {}, tmp_path).downloads.list_tasks(
        ["abc-003", "ABC-004", "ABC-999"]
    )

    assert tasks == (
        PluginDownloadTask(
            task_id=active.id,
            movie_number="ABC-003",
            state="queued",
            is_active=True,
        ),
        PluginDownloadTask(
            task_id=finished.id,
            movie_number="ABC-004",
            state="completed",
            is_active=False,
        ),
    )


def test_list_tasks_and_submit_source_match_fc2_ppv_and_lowercase(
    test_db, tmp_path, monkeypatch
):
    client = _client()
    fc2_task = DownloadTask.create(
        client=client,
        remote_id="remote-fc2",
        name="FC2-PPV-123456",
        state="downloading",
        progress=0,
        import_status="pending",
        movie="FC2-PPV-123456",
    )
    tokyo_task = DownloadTask.create(
        client=client,
        remote_id="remote-tokyo",
        name="n0646",
        state="queued",
        progress=0,
        import_status="pending",
        movie="n0646",
    )
    submitted = []
    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        lambda **kwargs: submitted.append(kwargs),
    )

    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    tasks = downloads.list_tasks(["FC2-123456", "N0646", "  ", ""])
    assert [task.task_id for task in tasks] == [fc2_task.id, tokyo_task.id]

    reused = downloads.submit_source(
        movie_number="FC2-123456",
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        source_kind="magnet",
        download_client_id=client.id,
    )
    assert reused == PluginDownloadResult(task_id=fc2_task.id, created=False)
    assert submitted == []
