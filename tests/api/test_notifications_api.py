"""通知列表/已读接口与去重键约束的回归测试。"""

import pytest
from peewee import IntegrityError

from src.model import SystemNotification
from src.service.system.activity import NotificationDraft, notifications


def _create_notification(category: str, title: str, *, is_read: bool = False):
    return SystemNotification.create(
        category=category,
        title=title,
        content=f"content-{title}",
        is_read=is_read,
    )


def test_list_notifications_filters_and_bootstrap(client, auth_headers):
    _create_notification("info", "n-info")
    _create_notification("reminder", "n-reminder")
    _create_notification("reminder", "n-reminder-read", is_read=True)

    all_resp = client.get("/system/notifications", headers=auth_headers)
    assert all_resp.status_code == 200 and all_resp.json()["total"] == 3

    by_category = client.get(
        "/system/notifications",
        params={"page": 1, "page_size": 20, "category": "reminder"},
        headers=auth_headers,
    )
    assert by_category.status_code == 200
    assert {item["title"] for item in by_category.json()["items"]} == {
        "n-reminder",
        "n-reminder-read",
    }

    unread = client.get("/system/notifications", params={"is_read": False}, headers=auth_headers)
    assert {item["title"] for item in unread.json()["items"]} == {"n-info", "n-reminder"}

    bad_cat = client.get(
        "/system/notifications", params={"category": "not-a-category"}, headers=auth_headers
    )
    assert bad_cat.status_code == 422
    assert bad_cat.json()["error"]["code"] == "invalid_activity_filter"

    bootstrap = client.get("/system/activity/bootstrap", headers=auth_headers)
    assert bootstrap.status_code == 200
    body = bootstrap.json()
    assert "latest_event_id" not in body
    assert body["unread_count"] == 2 and body["notifications"]["total"] == 3


def test_update_notifications_read_state_and_validation(client, auth_headers):
    first = _create_notification("info", "n-first")
    second = _create_notification("info", "n-second")

    by_ids = client.patch(
        "/system/notifications", json={"ids": [first.id], "is_read": True}, headers=auth_headers
    )
    assert by_ids.status_code == 200
    assert by_ids.json()["updated_count"] == 1 and by_ids.json()["unread_count"] == 1
    assert SystemNotification.get_by_id(first.id).is_read is True
    assert SystemNotification.get_by_id(second.id).is_read is False

    mark_all = client.patch(
        "/system/notifications", json={"all": True, "is_read": True}, headers=auth_headers
    )
    assert mark_all.status_code == 200
    assert mark_all.json()["updated_count"] == 1 and mark_all.json()["unread_count"] == 0

    for payload in ({"is_read": True}, {"ids": [1], "all": True, "is_read": True}):
        assert (
            client.patch("/system/notifications", json=payload, headers=auth_headers).status_code
            == 422
        )


def test_notification_create_once_and_unique_dedupe_key(test_db):
    draft = NotificationDraft(
        category="warning",
        title="Provider 登录已失效",
        content="请重新登录。",
        event_type="provider_auth_expired",
        dedupe_key="provider_auth_expired:media_library:1",
        resource_type="media_library",
        resource_id=1,
    )

    first = notifications.create_notification_once(draft)
    second = notifications.create_notification_once(draft)

    assert second.id == first.id
    assert first.event_type == "provider_auth_expired"
    assert first.resource_type == "media_library" and first.resource_id == 1
    assert (
        SystemNotification.select()
        .where(SystemNotification.dedupe_key == draft.dedupe_key)
        .count()
        == 1
    )

    with pytest.raises(IntegrityError):
        SystemNotification.create(
            category="info",
            title="duplicate",
            content="duplicate",
            dedupe_key=draft.dedupe_key,
        )
