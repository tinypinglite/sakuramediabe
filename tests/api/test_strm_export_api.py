import pytest

from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import BackgroundTaskRun, StrmExportSettings


def test_strm_export_endpoints_require_authentication(client):
    assert client.get("/strm-export").status_code == 401
    assert client.patch("/strm-export", json={"enabled": False}).status_code == 401
    assert client.post("/strm-export/secret/reset").status_code == 401


def test_strm_export_get_patch_partial_merge_and_never_exposes_secret(
    client, auth_headers, make_library, tmp_path
):
    lib_a = make_library("Lib A", provider_config={"media_root_path": str(tmp_path / "media-a")})
    lib_b = make_library("Lib B", provider_config={"media_root_path": str(tmp_path / "media-b")})
    export_dir = tmp_path / "strm-out"

    initial = client.get("/strm-export", headers=auth_headers)
    assert initial.status_code == 200, initial.text
    body = initial.json()
    assert "signing_secret" not in body
    assert body == {
        "enabled": False,
        "export_root_path": "",
        "base_url": "",
        "library_ids": [],
        "export_extrafanart": False,
        "nfo_naming": "movie_nfo",
        "secret_rotated_at": None,
        "cron_expr": settings.scheduler.strm_export_sync_cron,
        "last_task_run": None,
    }
    initial_secret = StrmExportSettings.get_by_id(1).signing_secret
    assert len(initial_secret) >= 32

    # 仅配置目录和 URL（尚未启用）：去尾斜杠、library_ids 去重保序。
    partial = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={
            "export_root_path": f"  {export_dir}/  ",
            "base_url": " https://media.example.com/sakura/// ",
            "library_ids": [lib_b.id, lib_a.id, lib_b.id],
            "export_extrafanart": True,
            "nfo_naming": "same_as_strm",
        },
    )
    assert partial.status_code == 200, partial.text
    partial_body = partial.json()
    assert "signing_secret" not in partial_body
    assert partial_body["enabled"] is False
    assert partial_body["export_root_path"] == str(export_dir)
    assert partial_body["base_url"] == "https://media.example.com/sakura"
    assert partial_body["library_ids"] == [lib_b.id, lib_a.id]
    assert partial_body["export_extrafanart"] is True
    assert partial_body["nfo_naming"] == "same_as_strm"

    # 仅传 enabled=True 时合并已有目录和 URL 校验通过，且保留已有 nfo_naming。
    enabled = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    assert enabled.json()["export_root_path"] == str(export_dir)
    assert enabled.json()["base_url"] == "https://media.example.com/sakura"
    assert enabled.json()["library_ids"] == [lib_b.id, lib_a.id]
    assert enabled.json()["nfo_naming"] == "same_as_strm"

    # 切换为 both 与回切 movie_nfo 均应生效；非法值或显式 null 返回 422。
    both = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"nfo_naming": "both"},
    )
    assert both.status_code == 200, both.text
    assert both.json()["nfo_naming"] == "both"

    back_to_movie = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"nfo_naming": "movie_nfo"},
    )
    assert back_to_movie.status_code == 200, back_to_movie.text
    assert back_to_movie.json()["nfo_naming"] == "movie_nfo"

    for invalid_value in ("invalid", "", None, 123):
        rejected = client.patch(
            "/strm-export",
            headers=auth_headers,
            json={"nfo_naming": invalid_value},
        )
        assert rejected.status_code == 422


def test_strm_export_enable_requires_root_and_base_url(client, auth_headers, tmp_path):
    missing_root = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert missing_root.status_code == 422
    assert missing_root.json()["error"]["code"] == "strm_export_root_required"

    missing_url = client.patch(
        "/strm-export",
        headers={**auth_headers, "Accept-Language": "en"},
        json={"enabled": True, "export_root_path": str(tmp_path / "strm")},
    )
    assert missing_url.status_code == 422
    assert missing_url.json()["error"]["code"] == "strm_export_base_url_required"
    assert "Base URL" in missing_url.json()["error"]["message"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://media.example.com",
        "media.example.com",
        "/relative/path",
        "https://media.example.com?token=1",
        "https://media.example.com#section",
        "https://media.example.com?",
        "https://media.example.com/a b",
        "https://user:pass@media.example.com",
        "https://media.example.com:99999",
        "///",
    ],
)
def test_strm_export_rejects_invalid_base_url(client, auth_headers, bad_url):
    response = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"base_url": bad_url},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "strm_export_invalid_base_url"


@pytest.mark.parametrize(
    "bad_root",
    [
        "relative/strm",
        "/",
        "///",
        "/data/../strm",
        "/data/strm/..",
        "/data/bad\x00path",
    ],
)
def test_strm_export_rejects_invalid_root_path(client, auth_headers, bad_root):
    response = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"export_root_path": bad_root},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "strm_export_invalid_root_path"


def test_strm_export_rejects_paths_overlapping_managed_directories(
    client, auth_headers, make_library, monkeypatch, tmp_path
):
    image_root = tmp_path / "assets"
    clip_root = tmp_path / "clips"
    lib_media_root = tmp_path / "lib-media"
    lib_import_root = tmp_path / "lib-import"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    monkeypatch.setattr(settings.media, "media_clip_root_path", str(clip_root))
    make_library(
        "Local Library",
        provider_key="local",
        provider_config={
            "media_root_path": str(lib_media_root),
            "manual_import_root_path": str(lib_import_root),
        },
    )
    # 115 / 光鸭云盘库的 media_root_path 是云盘内部虚拟路径（允许为 "/" 或与本地目录同名），不得误判为宿主机路径。
    make_library(
        "Cloud 115 Library",
        provider_key="115",
        provider_config={
            "media_root_path": "/",
            "manual_import_root_path": "/data",
        },
    )
    make_library(
        "Cloud Guangyapan Library",
        provider_key="guangyapan",
        provider_config={
            "media_root_path": str(tmp_path / "assets-strm"),
        },
    )

    overlapping_candidates = [
        image_root,
        image_root / "nested",
        clip_root,
        clip_root / "nested",
        lib_media_root,
        lib_media_root / "sub",
        lib_import_root,
        tmp_path,  # 父目录包含全部受管目录
    ]
    for candidate in overlapping_candidates:
        response = client.patch(
            "/strm-export",
            headers=auth_headers,
            json={"export_root_path": str(candidate)},
        )
        assert response.status_code == 422, f"expected overlap rejection for {candidate}"
        assert response.json()["error"]["code"] == "strm_export_root_overlaps_managed_path"

    # 前缀相似但非父子关系的兄弟目录应允许。
    sibling = tmp_path / "assets-strm"
    allowed = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"export_root_path": str(sibling)},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["export_root_path"] == str(sibling)


def test_strm_export_validates_library_ids(client, auth_headers, make_library):
    existing = make_library("Valid Library")

    missing = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"library_ids": [existing.id, 99999]},
    )
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "strm_export_library_not_found"
    assert missing.json()["error"]["details"] == {"library_ids": [99999]}

    for bad_ids in ([0], [-3], [True]):
        rejected = client.patch(
            "/strm-export",
            headers=auth_headers,
            json={"library_ids": bad_ids},
        )
        assert rejected.status_code == 422


def test_strm_export_secret_reset_and_last_task_run(client, auth_headers):
    client.get("/strm-export", headers=auth_headers)
    old_secret = StrmExportSettings.get_by_id(1).signing_secret

    now = utc_now_for_db()
    task_run = BackgroundTaskRun.create(
        task_key="strm_export_sync",
        task_name="STRM 导出同步",
        trigger_type="manual",
        state="completed",
        progress_current=10,
        progress_total=10,
        result_summary={
            "total": 10,
            "created": 4,
            "updated": 1,
            "unchanged": 5,
            "removed": 0,
            "failed": 0,
        },
        started_at=now,
        finished_at=now,
    )

    reset_response = client.post("/strm-export/secret/reset", headers=auth_headers)
    assert reset_response.status_code == 200, reset_response.text
    body = reset_response.json()
    assert "signing_secret" not in body
    assert body["secret_rotated_at"] is not None
    assert body["last_task_run"]["id"] == task_run.id
    assert body["last_task_run"]["result_summary"]["created"] == 4

    new_secret = StrmExportSettings.get_by_id(1).signing_secret
    assert new_secret != old_secret
    assert len(new_secret) >= 32


def test_strm_export_avoids_deadlock_on_deleted_library_or_later_overlap(
    client, auth_headers, make_library, tmp_path
):
    lib_keep = make_library("Keep Library", provider_key="local")
    lib_deleted = make_library("Deleted Library", provider_key="local")
    export_dir = tmp_path / "strm-out"

    enabled = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={
            "enabled": True,
            "export_root_path": str(export_dir),
            "base_url": "https://media.example.com",
            "library_ids": [lib_keep.id, lib_deleted.id],
        },
    )
    assert enabled.status_code == 200, enabled.text

    # 删除已配置的媒体库，且后续新增与 export_root 重叠的本地库。
    lib_deleted.delete_instance()

    # 未触碰 library_ids 时修改 base_url 不应被失效旧库 ID 阻塞。
    update_url = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"base_url": "https://media2.example.com"},
    )
    assert update_url.status_code == 200, update_url.text
    assert update_url.json()["base_url"] == "https://media2.example.com"

    # 新增与 export_root 重叠的本地库后，允许关闭功能（即使附带未改动的旧路径与旧库 ID）。
    make_library(
        "Later Conflict Local Library",
        provider_key="local",
        provider_config={"media_root_path": str(export_dir)},
    )
    disable = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={
            "enabled": False,
            "export_root_path": str(export_dir),
            "base_url": "https://media2.example.com",
            "library_ids": [lib_keep.id, lib_deleted.id],
        },
    )
    assert disable.status_code == 200, disable.text
    assert disable.json()["enabled"] is False

    # 停用状态下新增不存在的新库 ID 仍应拒绝，重新启用时重叠路径也必须继续拒绝。
    bad_new_lib = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"enabled": False, "library_ids": [lib_keep.id, 88888]},
    )
    assert bad_new_lib.status_code == 422
    assert bad_new_lib.json()["error"]["code"] == "strm_export_library_not_found"

    reenable = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert reenable.status_code == 422
    assert reenable.json()["error"]["code"] == "strm_export_root_overlaps_managed_path"
