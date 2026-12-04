"""手动资源导入接口（POST /imports、GET /imports）契约测试。"""

from types import SimpleNamespace

from src.model import BackgroundTaskRun
from src.plugins.provider_protocol import MEDIA_PROVIDER_REGISTRY
from src.service.transfers.imports import task_service as import_task_service


def _create_import_run(
    *,
    state: str,
    trigger_type: str = "manual",
    task_key: str = import_task_service.IMPORT_TASK_KEY,
    task_name: str = "JAV媒体库导入",
    params: dict | None = None,
    result_summary: dict | None = None,
    error_message: str | None = None,
) -> BackgroundTaskRun:
    return BackgroundTaskRun.create(
        task_key=task_key,
        task_name=task_name,
        trigger_type=trigger_type,
        state=state,
        params=params,
        result_summary=result_summary or {},
        error_message=error_message,
    )


def test_create_import_accepts_and_normalizes_source_label(
    client, auth_headers, make_library, monkeypatch
):
    monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _h: SimpleNamespace())
    library = make_library("主影视库")

    with_label = client.post(
        "/imports",
        json={
            "media_kind": "jav",
            "library_id": library.id,
            "source_ref": {"id": "dir-1"},
            "source_label": "  旧盘 / 2025合集  ",
            "source_disposition": "keep",
        },
        headers=auth_headers,
    )
    assert with_label.status_code == 202
    first_run = BackgroundTaskRun.get_by_id(with_label.json()["task_run_id"])
    assert first_run.params["source_label"] == "旧盘 / 2025合集"
    assert first_run.params["library_name"] == "主影视库"

    blank_label = client.post(
        "/imports",
        json={
            "media_kind": "video",
            "library_id": library.id,
            "source_ref": {"id": "file-1"},
            "source_label": "   ",
            "source_disposition": "in_place",
        },
        headers=auth_headers,
    )
    assert blank_label.status_code == 202
    second_run = BackgroundTaskRun.get_by_id(blank_label.json()["task_run_id"])
    assert second_run.params["source_label"] is None

    without_label = client.post(
        "/imports",
        json={
            "media_kind": "jav",
            "library_id": library.id,
            "source_ref": {"id": "dir-2"},
        },
        headers=auth_headers,
    )
    assert without_label.status_code == 202
    third_run = BackgroundTaskRun.get_by_id(without_label.json()["task_run_id"])
    assert third_run.params["source_label"] is None


def test_list_imports_filters_only_manual_resource_imports_and_sorts_active_first(
    client, auth_headers, make_library
):
    library = make_library("资源库A")

    oldest_completed = _create_import_run(
        state="completed",
        params={
            "media_kind": "jav",
            "library_id": library.id,
            "library_name": library.name,
            "source_ref": {"id": "old"},
            "source_label": "老目录",
            "source_disposition": "keep",
            "download_task_id": None,
        },
    )
    newer_failed = _create_import_run(
        state="failed",
        task_name="视频媒体库导入",
        params={
            "media_kind": "video",
            "library_id": library.id,
            "library_name": library.name,
            "source_ref": {"id": "vid"},
            "source_label": "家庭录像",
            "source_disposition": "delete_after_commit",
            "download_task_id": None,
        },
        error_message="导入中断",
    )
    pending_run = _create_import_run(
        state="pending",
        params={
            "media_kind": "jav",
            "library_id": library.id,
            "source_ref": {"id": "pending"},
            "source_label": "排队目录",
            "source_disposition": "in_place",
        },
    )
    running_run = BackgroundTaskRun.create(
        task_key=import_task_service.IMPORT_TASK_KEY,
        task_name="视频媒体库导入",
        trigger_type="manual",
        state="running",
        progress_current=3,
        progress_total=10,
        progress_text="已处理 3/10",
        params={
            "media_kind": "video",
            "library_id": library.id,
            "source_ref": {"id": "running"},
            "source_label": "进行中目录",
            "source_disposition": "keep",
        },
    )

    # 以下非手动资源导入任务必须全部被排除
    _create_import_run(
        state="completed",
        trigger_type="internal",
        task_name="下载任务连续导入（2个）",
        params={"library_id": library.id, "download_tasks": [{"download_task_id": 1}]},
    )
    _create_import_run(
        state="completed",
        trigger_type="manual",
        task_name="下载任务重新导入（2个）",
        params={"library_id": library.id, "download_tasks": [{"download_task_id": 2}]},
    )
    _create_import_run(
        state="completed",
        trigger_type="manual",
        task_name="下载任务导入 ABC-001",
        params={
            "media_kind": "jav",
            "library_id": library.id,
            "source_ref": {"id": "dl-single"},
            "download_task_id": 99,
        },
    )
    _create_import_run(
        state="completed",
        trigger_type="manual",
        task_name="JAV失败项重试导入",
        params={
            "mode": "retry_failed_file",
            "media_kind": "jav",
            "library_id": library.id,
        },
    )
    _create_import_run(
        state="completed",
        trigger_type="plugin",
        params={
            "media_kind": "video",
            "library_id": library.id,
            "source_ref": {"id": "plugin-1"},
            "plugin_id": "demo_plugin",
        },
    )
    _create_import_run(
        state="completed",
        trigger_type="manual",
        task_key="media_file_scan",
        params={"media_kind": "jav", "library_id": library.id},
    )
    _create_import_run(state="completed", trigger_type="manual", params=None)
    _create_import_run(state="completed", trigger_type="manual", params={})

    resp = client.get("/imports", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 4
    assert [item["id"] for item in body["items"]] == [
        running_run.id,
        pending_run.id,
        newer_failed.id,
        oldest_completed.id,
    ]
    assert body["items"][0]["progress_current"] == 3
    assert body["items"][0]["progress_total"] == 10
    assert body["items"][0]["progress_text"] == "已处理 3/10"

    jav_only = client.get(
        "/imports",
        params={"media_kind": "jav", "page": 1, "page_size": 1},
        headers=auth_headers,
    )
    assert jav_only.status_code == 200
    assert jav_only.json()["total"] == 2
    assert [item["id"] for item in jav_only.json()["items"]] == [pending_run.id]

    invalid_page = client.get("/imports", params={"page": 0}, headers=auth_headers)
    assert invalid_page.status_code == 422
    assert invalid_page.json()["error"]["code"] == "invalid_pagination"


def test_list_imports_summary_counts_library_fallback_and_legacy_compat(
    client, auth_headers, make_library
):
    live_lib = make_library("现存库")
    deleted_lib = make_library("待删除库")
    deleted_lib_id = deleted_lib.id
    deleted_lib.delete_instance()

    with_failures = _create_import_run(
        state="completed",
        params={
            "media_kind": "jav",
            "library_id": live_lib.id,
            "library_name": "旧库名",
            "source_ref": {"secret_path": "/internal/should-not-leak"},
            "source_label": "Nas / JAV",
            "source_disposition": "keep",
        },
        result_summary={
            "imported_count": 4,
            "skipped_count": 1,
            "failed_count": 2,
            "failed_files": [
                {"id": "f1", "kind": "file", "state": "resolved"},
                {"id": "f2", "kind": "file", "state": "pending"},
                {"id": "s1", "kind": "skipped", "state": "pending"},
            ],
        },
    )
    deleted_lib_run = _create_import_run(
        state="completed",
        params={
            "media_kind": "video",
            "library_id": deleted_lib_id,
            "library_name": "待删除库",
            "source_ref": {"id": "old"},
        },
        result_summary={"imported_count": 2, "skipped_count": 0, "failed_count": 0},
    )
    legacy_run = _create_import_run(
        state="completed",
        params={
            "media_kind": "jav",
            "library_id": live_lib.id,
            "source_ref": {"id": "legacy"},
        },
    )

    resp = client.get("/imports", headers=auth_headers)
    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()["items"]}

    first = items[with_failures.id]
    assert first["library_name"] == "现存库"
    assert first["source_label"] == "Nas / JAV"
    assert first["source_disposition"] == "keep"
    assert first["imported_count"] == 4
    assert first["skipped_count"] == 1
    assert first["failed_count"] == 2
    assert first["unresolved_failed_file_count"] == 1
    assert first["skipped_file_count"] == 1
    assert first["has_warning"] is True
    assert "source_ref" not in first
    assert "failed_files" not in first

    second = items[deleted_lib_run.id]
    assert second["library_id"] == deleted_lib_id
    assert second["library_name"] == "待删除库"
    assert second["source_label"] is None
    assert second["source_disposition"] == "keep"
    assert second["has_warning"] is False

    third = items[legacy_run.id]
    assert third["library_name"] == "现存库"
    assert third["source_label"] is None
    assert third["imported_count"] == 0
    assert third["unresolved_failed_file_count"] == 0
    assert third["skipped_file_count"] == 0
