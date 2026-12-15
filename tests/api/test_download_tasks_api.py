"""下载任务列表筛选与手动触发导入接口的回归测试。"""

from src.model import (
    BackgroundTaskRun,
    DownloadClient,
    DownloadSubmissionRecord,
    DownloadTask,
    Image,
    Movie,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    ImportFile,
    ProviderUnavailableError,
)
from src.service.system import task_queue_service
from src.service.transfers.imports import task_service as import_task_service


def _create_client(make_library, name: str = "lib") -> DownloadClient:
    library = make_library(name, provider_key="test")
    return DownloadClient.create(
        name=f"client-{name}", library=library, provider_config={}
    )


def _create_task(
    download_client: DownloadClient,
    *,
    movie: str = "SSIS-801",
    remote_id: str = "remote-1",
    state: str = "completed",
    import_status: str = "failed",
    with_source_ref: bool = True,
    cid: str = "1",
) -> DownloadTask:
    return DownloadTask.create(
        client=download_client,
        movie=movie,
        name=f"{movie}.mkv",
        remote_id=remote_id,
        progress=1.0 if state == "completed" else 0.5,
        state=state,
        completed_source_ref=(
            {"version": 1, "kind": "cloud115_dir", "cid": cid}
            if with_source_ref
            else None
        ),
        import_status=import_status,
    )


def test_download_tasks_state_filters_and_movie_cover(client, auth_headers, make_library):
    download_client = _create_client(make_library)
    for index, (state, movie) in enumerate(
        [("downloading", "ABP-001"), ("failed", "ABP-002"), ("completed", "ABP-003")]
    ):
        _create_task(
            download_client,
            movie=movie,
            remote_id=f"remote-{index}",
            state=state,
            import_status="pending",
            with_source_ref=(state == "completed"),
        )
    Movie.create(
        movie_number="ABP-001",
        title="下载任务影片",
        cover_image=Image.create(origin="/files/images/cover.jpg"),
        thin_cover_image=Image.create(origin="/files/images/thin-cover.jpg"),
    )

    multi = client.get(
        "/download-tasks",
        params=[("page", "1"), ("page_size", "20"), ("state", "downloading"), ("state", "failed")],
        headers=auth_headers,
    )
    assert multi.status_code == 200
    assert multi.json()["total"] == 2
    assert {item["state"] for item in multi.json()["items"]} == {"downloading", "failed"}

    single = client.get(
        "/download-tasks",
        params={"page": 1, "page_size": 20, "state": "completed"},
        headers=auth_headers,
    )
    assert single.status_code == 200
    assert [item["state"] for item in single.json()["items"]] == ["completed"]

    # 状态筛选只接受 query，不从 GET body 读取。
    ignored_body = client.request(
        "GET",
        "/download-tasks?page=1&page_size=20",
        headers={**auth_headers, "Content-Type": "application/json"},
        content='["completed"]',
    )
    assert ignored_body.status_code == 200
    assert ignored_body.json()["total"] == 3

    by_movie = client.get(
        "/download-tasks", params={"movie_number": "ABP-001"}, headers=auth_headers
    )
    assert by_movie.status_code == 200
    item = by_movie.json()["items"][0]
    assert item["movie_title"] == "下载任务影片"
    assert item["movie_cover"]["origin"] == "/files/images/cover.jpg"
    assert item["movie_thin_cover"]["origin"] == "/files/images/thin-cover.jpg"


def test_download_tasks_exposes_blacklistable_for_failed_and_skipped_resources(
    client, auth_headers, make_library
):
    download_client = _create_client(make_library)
    rows = (
        ("bt-failed", "failed", "magnet", "a" * 40, f"bt:{'a' * 40}"),
        (
            "ed2k-failed",
            "failed",
            "ed2k",
            "",
            "ed2k:0123456789abcdef0123456789abcdef:4096",
        ),
        ("http-failed", "failed", "http", "", "http:abc123"),
        ("no-key-failed", "failed", "http", "", None),
        ("bt-skipped", "skipped", "magnet", "b" * 40, f"bt:{'b' * 40}"),
        ("bt-pending", "pending", "magnet", "c" * 40, f"bt:{'c' * 40}"),
    )
    for remote_id, import_status, source_kind, info_hash, resource_key in rows:
        task = _create_task(
            download_client,
            movie="TEST-001",
            remote_id=remote_id,
            state="failed",
            import_status=import_status,
            with_source_ref=False,
        )
        DownloadSubmissionRecord.create(
            client_id=download_client.id,
            task_id=task.id,
            movie_number="TEST-001",
            indexer_name="manual",
            title=remote_id,
            source_uri=(
                f"magnet:?xt=urn:btih:{info_hash}"
                if info_hash
                else "ed2k://|file|a.mp4|4096|0123456789abcdef0123456789abcdef|/"
                if source_kind == "ed2k"
                else "https://cdn.example/movie.mp4"
            ),
            info_hash=info_hash,
            source_kind=source_kind,
            resource_key=resource_key,
        )

    response = client.get(
        "/download-tasks", params={"page": 1, "page_size": 20}, headers=auth_headers
    )

    assert response.status_code == 200
    assert {
        item["remote_id"]: item["blacklistable"] for item in response.json()["items"]
    } == {
        "bt-failed": True,
        "ed2k-failed": True,
        "http-failed": True,
        "no-key-failed": False,
        "bt-skipped": True,
        "bt-pending": False,
    }


def test_trigger_import_accepts_failed_task_and_handles_errors(
    client, auth_headers, make_library
):
    download_client = _create_client(make_library)
    failed = _create_task(download_client, remote_id="r-failed", import_status="failed")
    done = _create_task(download_client, remote_id="r-done", import_status="completed")
    incomplete = _create_task(
        download_client, remote_id="r-inc", state="downloading", with_source_ref=False
    )
    sourceless = _create_task(download_client, remote_id="r-nosrc", with_source_ref=False)

    accepted = client.post(f"/download-tasks/{failed.id}/import", headers=auth_headers)
    assert accepted.status_code == 202, accepted.text
    body = accepted.json()
    assert body["task_id"] == failed.id and body["task_run_id"] > 0 and body["status"] == "accepted"

    listing = client.get("/download-tasks", headers=auth_headers).json()["items"]
    assert next(i for i in listing if i["id"] == failed.id)["import_status"] == "running"

    conflict = client.post(f"/download-tasks/{done.id}/import", headers=auth_headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "download_task_import_conflict"

    for task in (incomplete, sourceless):
        invalid = client.post(f"/download-tasks/{task.id}/import", headers=auth_headers)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "invalid_download_task_import"

    missing = client.post("/download-tasks/99999/import", headers=auth_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "download_task_not_found"


def test_list_task_files_returns_scanned_files_and_maps_errors(
    client, auth_headers, make_library, monkeypatch
):
    download_client = _create_client(make_library)
    task = _create_task(download_client, remote_id="r-scan")
    sourceless = _create_task(download_client, remote_id="r-nosrc", with_source_ref=False)
    captured: dict = {}

    class FakeStorage:
        def scan_import_source(self, *, source_ref):
            captured["source_ref"] = source_ref
            return (
                ImportFile({}, "SSIS-801.nfo", "SSIS-801/SSIS-801.nfo", 1024, False),
                ImportFile({}, "SSIS-801.mkv", "SSIS-801/SSIS-801.mkv", 5, True),
            )

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _lib: FakeStorage())
    response = client.get(f"/download-tasks/{task.id}/files", headers=auth_headers)
    assert response.status_code == 200
    files = response.json()
    assert [item["relative_path"] for item in files] == [
        "SSIS-801/SSIS-801.mkv",
        "SSIS-801/SSIS-801.nfo",
    ]
    assert [item["is_video"] for item in files] == [True, False]
    assert captured["source_ref"] == {"version": 1, "kind": "cloud115_dir", "cid": "1"}

    no_src = client.get(f"/download-tasks/{sourceless.id}/files", headers=auth_headers)
    assert no_src.status_code == 422
    assert no_src.json()["error"]["code"] == "download_task_files_unavailable"

    missing = client.get("/download-tasks/99999/files", headers=auth_headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "download_task_not_found"

    def _unavailable(_lib):
        raise ProviderUnavailableError("test")

    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", _unavailable)
    unavail = client.get(f"/download-tasks/{task.id}/files", headers=auth_headers)
    assert unavail.status_code == 503
    assert unavail.json()["error"]["code"] == "provider_not_installed"


def test_batch_import_groups_by_library_skips_invalid_and_validates(
    client, auth_headers, make_library
):
    first_client = _create_client(make_library, "batch-lib-a")
    second_client = _create_client(make_library, "batch-lib-b")
    first = _create_task(first_client, movie="SSIS-901", remote_id="b-1", import_status="skipped")
    second = _create_task(second_client, movie="SSIS-902", remote_id="b-2")
    no_source = _create_task(first_client, movie="SSIS-903", remote_id="b-3", with_source_ref=False)
    done = _create_task(first_client, movie="SSIS-904", remote_id="b-4", import_status="completed")

    response = client.post(
        "/download-tasks/imports",
        json={"task_ids": [first.id, second.id, no_source.id, done.id, 99999]},
        headers=auth_headers,
    )
    assert response.status_code == 202, response.text
    assert response.json() == {
        "accepted_count": 2,
        "skipped_task_ids": [no_source.id, done.id, 99999],
    }
    runs = list(BackgroundTaskRun.select().where(BackgroundTaskRun.scope_key.is_null(False)))
    assert {run.scope_key for run in runs} == {
        f"library_import:{first_client.library_id}",
        f"library_import:{second_client.library_id}",
    }

    nothing = client.post(
        "/download-tasks/imports", json={"task_ids": [done.id]}, headers=auth_headers
    )
    assert nothing.status_code == 202
    assert nothing.json() == {"accepted_count": 0, "skipped_task_ids": [done.id]}

    empty = client.post("/download-tasks/imports", json={"task_ids": []}, headers=auth_headers)
    assert empty.status_code == 422


def test_batch_import_queues_when_library_busy(client, auth_headers, make_library):
    download_client = _create_client(make_library, "batch-busy-lib")
    first = _create_task(download_client, movie="SSIS-911", remote_id="busy-1")
    second = _create_task(download_client, movie="SSIS-912", remote_id="busy-2")

    assert client.post(f"/download-tasks/{first.id}/import", headers=auth_headers).status_code == 202
    # 把第一个任务置为 running，后续同库任务必须排队而不是冲突。
    assert (
        task_queue_service.claim_next(include_task_keys={import_task_service.IMPORT_TASK_KEY})
        is not None
    )

    response = client.post(
        "/download-tasks/imports", json={"task_ids": [second.id]}, headers=auth_headers
    )
    assert response.status_code == 202
    assert response.json()["accepted_count"] == 1
    runs = list(
        BackgroundTaskRun.select()
        .where(BackgroundTaskRun.scope_key == f"library_import:{download_client.library_id}")
        .order_by(BackgroundTaskRun.id.asc())
    )
    assert [run.state for run in runs] == ["running", "pending"]


def test_manual_download_requires_movie_number_for_jav(client, auth_headers):
    response = client.post(
        "/download-requests/manual",
        json={
            "client_id": 1,
            "media_kind": "jav",
            "source_uri": "magnet:?xt=urn:btih:" + "a" * 40,
        },
        headers=auth_headers,
    )

    assert response.status_code == 422
