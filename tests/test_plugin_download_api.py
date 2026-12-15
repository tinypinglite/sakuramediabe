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


def _plugin_candidate(
    client: DownloadClient, *, provider_key: str = "local"
) -> PluginDownloadCandidate:
    return PluginDownloadCandidate(
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        indexer_name="indexer",
        indexer_kind="pt",
        download_client_id=client.id,
        download_client_name=client.name,
        library_id=client.library_id,
        library_name=client.library.name,
        provider_key=provider_key,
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
    assert downloads.get_target(client.id) == PluginDownloadTarget(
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
    assert candidates[0].download_client_id == client.id
    assert candidates[0].library_id == client.library_id
    assert candidates[0].library_name == client.library.name
    assert candidates[0].provider_key == "local"
    assert calls == [
        {
            "movie_number": "abc-001",
            "indexer_kind": "pt",
            "download_client_id": client.id,
        }
    ]


def test_submit_reuses_host_request_service_with_explicit_client(
    test_db, tmp_path, monkeypatch
):
    client = _client()
    candidate = _plugin_candidate(client)
    captured = {}

    def fake_create_request(payload, **kwargs):
        captured["payload"] = payload
        captured["kwargs"] = kwargs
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
    assert captured["kwargs"] == {"respect_quota_cooldown": True}


def test_submit_rejects_stale_library_target(test_db, tmp_path, monkeypatch):
    client = _client()
    candidate = _plugin_candidate(client, provider_key="different-provider")
    monkeypatch.setattr(
        request_service,
        "create_request",
        lambda _payload: pytest.fail("stale candidate must not reach request service"),
    )

    with pytest.raises(ApiError) as caught:
        PluginContext("download_demo", {}, tmp_path).downloads.submit(
            movie_number="ABC-001",
            candidate=candidate,
        )

    assert caught.value.status_code == 409
    assert caught.value.code == "plugin_download_candidate_stale"


def test_submit_torrent_reuses_manual_request_with_bytes(test_db, tmp_path, monkeypatch):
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
    monkeypatch.setattr(request_service, "create_manual_request", fake_create_manual_request)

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
        "respect_quota_cooldown": True,
    }


def test_submit_torrent_rejects_unsupported_provider_and_invalid_bytes(
    test_db, tmp_path, monkeypatch
):
    client = _client()
    downloads = PluginContext("download_demo", {}, tmp_path).downloads

    with monkeypatch.context() as scoped:
        scoped.setattr(
            request_service,
            "create_manual_request",
            lambda **_kwargs: pytest.fail("unsupported provider must not reach request service"),
        )
        scoped.setattr(
            MEDIA_PROVIDER_REGISTRY, "supports_torrent_bytes", lambda _provider_key: False
        )
        with pytest.raises(ApiError) as unsupported:
            downloads.submit_torrent(
                movie_number="ABC-001",
                torrent_bytes=b"torrent-bytes",
                title="ABC-001 1080p",
                download_client_id=client.id,
            )
    assert unsupported.value.status_code == 422
    assert unsupported.value.code == "plugin_torrent_bytes_unsupported"

    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY, "supports_torrent_bytes", lambda _provider_key: True
    )
    with pytest.raises(TypeError, match="torrent_bytes"):
        downloads.submit_torrent(
            movie_number="ABC-001",
            torrent_bytes=bytearray(b"torrent"),
            title="ABC-001 1080p",
            download_client_id=client.id,
        )
    with pytest.raises(ApiError) as empty:
        downloads.submit_torrent(
            movie_number="ABC-001",
            torrent_bytes=b"",
            title="ABC-001 1080p",
            download_client_id=client.id,
        )
    assert empty.value.code == "invalid_download_torrent"


def test_list_targets_returns_all_configured_clients(test_db, tmp_path):
    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    assert downloads.list_targets() == ()
    first = _client("first")
    second = _client("second")
    assert downloads.list_targets() == (
        downloads.get_target(first.id),
        downloads.get_target(second.id),
    )


def test_search_without_client_preserves_targets_and_checks_mismatch(
    test_db, tmp_path, monkeypatch
):
    first = _client("first")
    second = _client("second")
    calls = []

    def fake_search(**kwargs):
        calls.append(kwargs)
        return [_raw_candidate(second), _raw_candidate(first), _raw_candidate(second)]

    monkeypatch.setattr(search_service, "search_candidates", fake_search)
    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    candidates = downloads.search_candidates(movie_number="ABC-001")
    assert [(item.download_client_id, item.library_id) for item in candidates] == [
        (second.id, second.library_id),
        (first.id, first.library_id),
        (second.id, second.library_id),
    ]
    assert calls == [
        {"movie_number": "ABC-001", "indexer_kind": None, "download_client_id": None}
    ]

    monkeypatch.setattr(
        search_service, "search_candidates", lambda **_kwargs: [_raw_candidate(second)]
    )
    with pytest.raises(ApiError) as caught:
        downloads.search_candidates(movie_number="ABC-001", download_client_id=first.id)
    assert caught.value.code == "plugin_download_candidate_target_mismatch"


def test_submit_source_creates_manual_download(test_db, tmp_path, monkeypatch):
    client = _client()
    captured = {}

    def fake_create_manual_request(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(task=SimpleNamespace(id=42), created=True)

    monkeypatch.setattr(request_service, "create_manual_request", fake_create_manual_request)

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


def test_list_tasks_and_submit_source_match_numbers_and_active_state(
    test_db, tmp_path, monkeypatch
):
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
    monkeypatch.setattr(
        request_service,
        "create_manual_request",
        lambda **_kwargs: pytest.fail("active task reuse must not submit"),
    )

    downloads = PluginContext("download_demo", {}, tmp_path).downloads
    assert downloads.list_tasks(["abc-003", "ABC-004", "ABC-999"]) == (
        PluginDownloadTask(
            task_id=active.id, movie_number="ABC-003", state="queued", is_active=True
        ),
        PluginDownloadTask(
            task_id=finished.id, movie_number="ABC-004", state="completed", is_active=False
        ),
    )

    matched = downloads.list_tasks(["FC2-123456", "N0646", "  ", ""])
    assert [task.task_id for task in matched] == [fc2_task.id, tokyo_task.id]

    reused = downloads.submit_source(
        movie_number="FC2-123456",
        source_uri="magnet:?xt=urn:btih:ABCDEF",
        source_kind="magnet",
        download_client_id=client.id,
    )
    assert reused == PluginDownloadResult(task_id=fc2_task.id, created=False)


def test_plugin_search_candidates_skips_incompatible_candidates(
    test_db, tmp_path, monkeypatch
):
    client = _client("client-a")
    compatible = _raw_candidate(client)
    incompatible = compatible.model_copy(
        update={
            "source_uri": "ed2k://|file|ABC-001.mp4|1024|0123456789abcdef0123456789abcdef|/",
            "source_kind": "ed2k",
            "has_compatible_client": False,
        }
    )
    monkeypatch.setattr(
        search_service,
        "search_candidates",
        lambda **_kwargs: [incompatible, compatible],
    )
    downloads = PluginContext("download_demo", {}, tmp_path).downloads

    results = downloads.search_candidates(
        movie_number="ABC-001", download_client_id=client.id
    )
    assert len(results) == 1
    assert results[0].source_uri == compatible.source_uri
