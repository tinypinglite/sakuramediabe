from src.model import BackgroundTaskRun


def _transfer_file(
    *,
    media_id: int = 11,
    file_name: str = "ABC-001.mp4",
    status: str = "transferred",
    reason_code: str | None = None,
    target_committed: bool = False,
) -> dict:
    return {
        "media_id": media_id,
        "file_name": file_name,
        "movie_number": "ABC-001",
        "size_bytes": 1024,
        "status": status,
        "reason_code": reason_code,
        "target_committed": target_committed,
    }


def test_media_transfer_files_and_task_run_summary(client, auth_headers):
    task = BackgroundTaskRun.create(
        task_key="media_storage_transfer",
        task_name="媒体存储迁移",
        trigger_type="manual",
        state="completed",
        result_summary={
            "transferred_count": 1,
            "failed_count": 1,
            "unexecuted_media_ids": [],
            "files": [
                _transfer_file(target_committed=True),
                _transfer_file(
                    media_id=12,
                    file_name="ABC-002.mp4",
                    status="failed",
                    reason_code="media_busy",
                ),
            ],
        },
    )

    files_resp = client.get(f"/media-transfers/{task.id}/files", headers=auth_headers)
    assert files_resp.status_code == 200
    body = files_resp.json()
    assert [item["status"] for item in body] == ["transferred", "failed"]
    assert body[1]["reason_code"] == "media_busy" and body[1]["file_name"] == "ABC-002.mp4"

    # 任务运行详情里 files 明细折叠为 file_details.count。
    run_resp = client.get(f"/system/task-runs/{task.id}", headers=auth_headers)
    assert run_resp.status_code == 200
    summary = run_resp.json()["result_summary"]
    assert "files" not in summary
    assert summary["file_details"] == {"count": 2}
    assert summary["transferred_count"] == 1


def test_media_transfer_files_endpoint_rejects_other_task_type(client, auth_headers):
    task = BackgroundTaskRun.create(
        task_key="library_import",
        task_name="媒体库导入",
        trigger_type="manual",
        state="completed",
        result_summary={"files": [_transfer_file()]},
    )

    response = client.get(f"/media-transfers/{task.id}/files", headers=auth_headers)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "media_transfer_task_not_found"
