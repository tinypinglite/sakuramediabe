"""批量操作提交接口的回归测试。"""

import pytest

from src.model import BackgroundTaskRun


def test_submit_batch_operations_create_queue_and_collection_target(client, auth_headers):
    first = client.post(
        "/batch-operations",
        json={"operation": "media_delete", "ids": [3, 1, 2]},
        headers=auth_headers,
    )
    assert first.status_code == 202
    body = first.json()
    assert body["task_key"] == "batch_operation" and body["state"] == "pending"
    task = BackgroundTaskRun.get_by_id(body["task_run_id"])
    assert task.task_name == "批量删除媒体"
    # 不占 mutex：同 key 多行 pending 即用户任务队列。
    assert task.mutex_key is None
    assert task.params == {
        "operation": "media_delete",
        "ids": [3, 1, 2],
        "target_collection_id": None,
        "delete_files": False,
    }

    second = client.post(
        "/batch-operations",
        json={"operation": "video_collection_add", "ids": [1], "target_collection_id": 8},
        headers=auth_headers,
    )
    assert second.status_code == 202
    assert second.json()["task_run_id"] != body["task_run_id"]
    second_task = BackgroundTaskRun.get_by_id(second.json()["task_run_id"])
    assert second_task.task_name == "批量加入视频合集"
    assert second_task.params["target_collection_id"] == 8
    assert BackgroundTaskRun.select().where(BackgroundTaskRun.state == "pending").count() == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "media_delete", "ids": []},
        {"operation": "media_delete", "ids": [0]},
        {"operation": "media_delete", "ids": [1, 1]},
        {"operation": "media_delete", "ids": [True]},
        {"operation": "media_delete", "ids": list(range(1, 1002))},
        {"operation": "unknown_operation", "ids": [1]},
        {"operation": "clip_collection_add", "ids": [1]},
        {"operation": "media_delete", "ids": [1], "target_collection_id": 2},
        {"operation": "media_delete", "ids": [1], "delete_files": True},
    ],
)
def test_submit_batch_operation_rejects_invalid_payloads(client, auth_headers, payload):
    response = client.post("/batch-operations", json=payload, headers=auth_headers)

    assert response.status_code == 422
    assert BackgroundTaskRun.select().count() == 0
