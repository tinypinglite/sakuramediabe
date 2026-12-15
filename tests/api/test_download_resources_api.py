"""可复用下载资源库查询、单条重投及批量重投测试。"""

from __future__ import annotations

from datetime import datetime, timedelta

from src.model import (
    BackgroundTaskRun,
    DownloadClient,
    DownloadResourceBlacklist,
    DownloadSubmissionRecord,
    DownloadTask,
    Image,
    Media,
    Movie,
    VideoCollection,
)
from src.plugins.provider_protocol import ProviderOperationError, RemoteDownloadTask
from src.scheduler import registry
from src.service.transfers.downloads import (
    request_service,
    resource_library_service,
)

HASH_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
HASH_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
HASH_C = "cccccccccccccccccccccccccccccccccccccccc"
HASH_D = "dddddddddddddddddddddddddddddddddddddddd"
HASH_E = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
ED2K_URI = "ed2k://|file|ABC-001-LTX.mp4|123456789|0123456789abcdef0123456789abcdef|/"
HTTP_URI = "https://cdn.example.com/files/clip-01.mp4"


class FakeDownloadProvider:
    def __init__(self, *, quota_after: int | None = None) -> None:
        self.submissions = []
        self.deleted_tasks: list[tuple[str, bool]] = []
        self.quota_after = quota_after

    def submit(self, *, submission):
        if self.quota_after is not None and len(self.submissions) >= self.quota_after:
            raise ProviderOperationError(
                provider_key="test",
                operation="submit_download",
                code="quota_exceeded",
                safe_message="离线配额已用尽",
                retryable=False,
            )
        self.submissions.append(submission)
        remote_id = (
            submission.resource_key.split(":", 1)[1]
            if submission.resource_key and submission.resource_key.startswith("bt:")
            else f"remote-{len(self.submissions)}"
        )
        return RemoteDownloadTask(
            remote_id=remote_id,
            name=submission.display_name,
            state="queued",
            progress=0.0,
            completed_source_ref=None,
        )

    def delete_task(self, *, remote_id: str, delete_files: bool) -> None:
        self.deleted_tasks.append((remote_id, delete_files))


class DummyReporter:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(
        self,
        *,
        current: int,
        total: int,
        text: str,
        summary_patch: dict | None = None,
        force: bool = False,
    ):
        self.events.append(
            {
                "current": current,
                "total": total,
                "text": text,
                "summary_patch": summary_patch,
                "force": force,
            }
        )


def _create_client(make_library, name: str, provider_key: str = "test") -> DownloadClient:
    library = make_library(f"lib-{name}", provider_key=provider_key)
    return DownloadClient.create(
        name=f"client-{name}",
        library=library,
        provider_config={},
    )


def _patch_provider(monkeypatch, provider: FakeDownloadProvider, supported_kinds: set[str]):
    monkeypatch.setattr(
        request_service, "download_provider", lambda _client: provider
    )
    monkeypatch.setattr(
        resource_library_service, "download_provider", lambda _client: provider
    )
    monkeypatch.setattr(
        request_service.MEDIA_PROVIDER_REGISTRY,
        "supported_source_kinds",
        lambda _provider_key: supported_kinds,
    )


def test_list_download_resources_dedup_protocols_filters_and_availability(
    client, auth_headers, make_library
):
    client_a = _create_client(make_library, "115")
    client_b = _create_client(make_library, "guangya")
    deleted_client_id = 99999

    movie_a = Movie.create(
        movie_number="ABC-001",
        title="第一部影片",
        cover_image=Image.create(origin="/files/images/abc-001.jpg"),
    )
    Movie.create(movie_number="ABC-002", title="第二部影片")
    Movie.create(movie_number="ABC-003", title="第三部影片")
    Movie.create(movie_number="ABC-004", title="第四部影片")

    # 口径 B：ABC-001 在 client_b 的库里存在有效媒体 -> available；ABC-002 仅有失效媒体 -> missing
    Media.create(
        movie=movie_a,
        library=client_b.library,
        storage_ref={},
        file_name="ABC-001.mp4",
        valid=True,
    )
    Media.create(
        movie=Movie.get(Movie.movie_number == "ABC-002"),
        library=client_a.library,
        storage_ref={},
        file_name="ABC-002.mp4",
        valid=False,
    )
    # ABC-003 有活跃下载任务 -> downloading
    DownloadTask.create(
        client=client_a,
        movie="ABC-003",
        name="ABC-003",
        remote_id=HASH_C,
        state="downloading",
        progress=0.5,
        import_status="pending",
    )

    now = datetime(2026, 12, 10, 10, 0, 0)

    # 1) eD2k（LTX 手动提交，且曾在 client_a 失败一次、后成功一次）
    DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="ABC-001",
        indexer_name="manual",
        title="ABC-001 LTX",
        release_title="ABC-001 LTX 破解版",
        source_uri=ED2K_URI,
        info_hash="",
        source_kind="ed2k",
        resource_key="ed2k:0123456789abcdef0123456789abcdef:123456789",
        state="submitted",
        created_at=now + timedelta(minutes=1),
        updated_at=now + timedelta(minutes=1),
    )
    DownloadSubmissionRecord.create(
        client_id=client_b.id,
        movie_number="ABC-001",
        indexer_name="manual",
        title="ABC-001 LTX retry fail",
        source_uri=ED2K_URI,
        info_hash="",
        source_kind="ed2k",
        resource_key="ed2k:0123456789abcdef0123456789abcdef:123456789",
        state="failed",
        error_code="timeout",
        created_at=now + timedelta(minutes=2),
        updated_at=now + timedelta(minutes=2),
    )

    # 2) 老数据兼容：2026-11-03 之前索引器提交的 .torrent URL 在库里 source_kind 默认是 magnet
    DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="ABC-002",
        indexer_name="M-Team",
        title="ABC-002 1080p",
        release_title="ABC-002.1080p.MTeam",
        source_uri="https://pt.example.com/download.php?id=123",
        info_hash=HASH_B,
        source_kind="magnet",
        resource_key=f"bt:{HASH_B}",
        state="submitted",
        created_at=now + timedelta(minutes=3),
        updated_at=now + timedelta(minutes=3),
    )
    # 同 HASH_B 又通过另一个索引器提交过
    DownloadSubmissionRecord.create(
        client_id=deleted_client_id,
        movie_number="ABC-002",
        indexer_name="HDDolby",
        title="ABC-002 1080p",
        release_title="ABC-002.1080p.HDDolby",
        source_uri=f"magnet:?xt=urn:btih:{HASH_B}",
        info_hash=HASH_B,
        source_kind="torrent",
        resource_key=f"bt:{HASH_B}",
        state="submitted",
        created_at=now + timedelta(minutes=4),
        updated_at=now + timedelta(minutes=4),
    )

    # 3) 原生磁力（ABC-003，正在下载）
    DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="ABC-003",
        indexer_name="Sukebei",
        title="ABC-003 magnet",
        source_uri=f"magnet:?xt=urn:btih:{HASH_C}&dn=ABC-003",
        info_hash=HASH_C,
        source_kind="magnet",
        resource_key=f"bt:{HASH_C}",
        state="submitted",
        created_at=now + timedelta(minutes=5),
        updated_at=now + timedelta(minutes=5),
    )

    # 4) HTTP 直链（普通视频，无番号）
    DownloadSubmissionRecord.create(
        client_id=client_b.id,
        movie_number="",
        indexer_name="manual",
        title="clip-01.mp4",
        source_uri=HTTP_URI,
        info_hash="",
        source_kind="http",
        resource_key="http:abcdef",
        state="submitted",
        created_at=now + timedelta(minutes=6),
        updated_at=now + timedelta(minutes=6),
    )

    # 5) 已拉黑资源（默认隐藏）
    DownloadResourceBlacklist.create(resource_key=f"bt:{HASH_D}", info_hash=HASH_D)
    DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="ABC-004",
        indexer_name="Sukebei",
        title="ABC-004 blacklisted",
        source_uri=f"magnet:?xt=urn:btih:{HASH_D}",
        info_hash=HASH_D,
        source_kind="magnet",
        resource_key=f"bt:{HASH_D}",
        state="submitted",
        created_at=now + timedelta(minutes=7),
        updated_at=now + timedelta(minutes=7),
    )

    # 6) 仅失败从未成功的资源（默认隐藏）
    DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="ABC-004",
        indexer_name="M-Team",
        title="ABC-004 failed only",
        source_uri=f"magnet:?xt=urn:btih:{HASH_E}",
        info_hash=HASH_E,
        source_kind="magnet",
        resource_key=f"bt:{HASH_E}",
        state="failed",
        error_code="provider_unavailable",
        created_at=now + timedelta(minutes=8),
        updated_at=now + timedelta(minutes=8),
    )

    resp = client.get("/download-resources", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 4
    assert body["protocol_counts"] == {
        "ed2k": 1,
        "magnet": 1,
        "torrent_magnet": 1,
        "http": 1,
    }
    assert body["has_deleted_clients"] is True
    assert set(body["available_indexers"]) == {"HDDolby", "M-Team", "Sukebei", "manual"}

    items_by_protocol = {item["protocol"]: item for item in body["items"]}
    assert items_by_protocol["ed2k"]["availability"] == "available"
    assert items_by_protocol["ed2k"]["available_library_names"] == [client_b.library.name]
    assert items_by_protocol["ed2k"]["movie_cover"]["origin"] == "/files/images/abc-001.jpg"
    assert items_by_protocol["ed2k"]["client_ids"] == [client_a.id]

    torrent_item = items_by_protocol["torrent_magnet"]
    assert torrent_item["redownload_uri"] == f"magnet:?xt=urn:btih:{HASH_B}"
    assert torrent_item["redownload_source_kind"] == "magnet"
    assert torrent_item["availability"] == "missing"
    assert set(torrent_item["indexer_names"]) == {"HDDolby", "M-Team"}

    assert items_by_protocol["magnet"]["availability"] == "downloading"
    assert items_by_protocol["http"]["media_kind"] == "video"
    assert items_by_protocol["http"]["availability"] == "missing"

    # 多选协议筛选（protocol_counts 保持未受 protocol 筛选限制）
    proto_resp = client.get(
        "/download-resources",
        params=[("protocol", "ed2k"), ("protocol", "torrent_magnet")],
        headers=auth_headers,
    )
    assert proto_resp.status_code == 200
    assert proto_resp.json()["total"] == 2
    assert proto_resp.json()["protocol_counts"]["http"] == 1

    # 按已删除下载器筛选
    deleted_resp = client.get(
        "/download-resources",
        params={"deleted_client_only": "true"},
        headers=auth_headers,
    )
    assert deleted_resp.status_code == 200
    assert [item["movie_number"] for item in deleted_resp.json()["items"]] == ["ABC-002"]

    # 按索引器 + 缺失状态筛选
    missing_resp = client.get(
        "/download-resources",
        params={"indexer_name": "M-Team", "availability": "missing"},
        headers=auth_headers,
    )
    assert missing_resp.status_code == 200
    assert [item["movie_number"] for item in missing_resp.json()["items"]] == ["ABC-002"]

    # 按影片中文标题搜索
    search_resp = client.get(
        "/download-resources",
        params={"search": "第一部"},
        headers=auth_headers,
    )
    assert search_resp.status_code == 200
    assert [item["movie_number"] for item in search_resp.json()["items"]] == ["ABC-001"]

    # 展开已拉黑和仅失败
    all_resp = client.get(
        "/download-resources",
        params={"include_blacklisted": "true", "include_failed_only": "true"},
        headers=auth_headers,
    )
    assert all_resp.status_code == 200
    assert all_resp.json()["total"] == 6

    # client_id 与 deleted_client_only 互斥
    conflict_resp = client.get(
        "/download-resources",
        params={"client_id": client_a.id, "deleted_client_only": "true"},
        headers=auth_headers,
    )
    assert conflict_resp.status_code == 422


def test_redownload_reuses_old_client_without_blacklisting_and_preserves_metadata(
    client, auth_headers, make_library, monkeypatch
):
    download_client = _create_client(make_library, "115")
    provider = FakeDownloadProvider()
    _patch_provider(monkeypatch, provider, {"magnet", "torrent", "ed2k", "http"})

    old_task = DownloadTask.create(
        client=download_client,
        movie="SSIS-101",
        name="SSIS-101 old",
        remote_id=HASH_A,
        state="completed",
        progress=1.0,
        import_status="failed",
    )
    old_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=old_task.id,
        movie_number="SSIS-101",
        indexer_name="M-Team",
        title="SSIS-101 4K",
        release_title="SSIS-101.4K.MTeam",
        description="中文字幕",
        source_uri="https://pt.example.com/torrent/101",
        info_hash=HASH_A,
        source_kind="torrent",
        resource_key=f"bt:{HASH_A}",
        state="submitted",
        remote_id=HASH_A,
    )

    resp = client.post(
        f"/download-resources/{old_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert resp.status_code == 201
    assert resp.json()["created"] is True
    assert resp.json()["task"]["id"] != old_task.id

    # 旧终态任务已清理，但未触发拉黑
    assert DownloadTask.get_or_none(DownloadTask.id == old_task.id) is None
    assert provider.deleted_tasks == [(HASH_A, False)]
    assert DownloadResourceBlacklist.select().count() == 0

    # 发给 provider 的是磁力，新落库记录保留原 torrent 协议与索引器/发布快照
    assert len(provider.submissions) == 1
    assert provider.submissions[0].source_kind == "magnet"
    assert provider.submissions[0].source_uri == f"magnet:?xt=urn:btih:{HASH_A}"

    newest = DownloadSubmissionRecord.select().order_by(DownloadSubmissionRecord.id.desc()).first()
    assert newest.id != old_record.id
    assert newest.source_kind == "torrent"
    assert newest.indexer_name == "M-Team"
    assert newest.release_title == "SSIS-101.4K.MTeam"
    assert newest.description == "中文字幕"


def test_redownload_blocks_active_task_and_unsupported_protocol_and_preserves_video_collection(
    client, auth_headers, make_library, monkeypatch
):
    download_client = _create_client(make_library, "qb")
    provider = FakeDownloadProvider()
    _patch_provider(monkeypatch, provider, {"magnet", "torrent"})

    active_task = DownloadTask.create(
        client=download_client,
        movie="SSIS-202",
        name="SSIS-202 active",
        remote_id=HASH_B,
        state="downloading",
        progress=0.3,
        import_status="pending",
    )
    active_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=active_task.id,
        movie_number="SSIS-202",
        indexer_name="Sukebei",
        title="SSIS-202",
        source_uri=f"magnet:?xt=urn:btih:{HASH_B}",
        info_hash=HASH_B,
        source_kind="magnet",
        resource_key=f"bt:{HASH_B}",
        state="submitted",
    )
    ed2k_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="SSIS-203",
        indexer_name="manual",
        title="SSIS-203 ed2k",
        source_uri=ED2K_URI,
        info_hash="",
        source_kind="ed2k",
        resource_key="ed2k:0123456789abcdef0123456789abcdef:123456789",
        state="submitted",
    )

    active_resp = client.post(
        f"/download-resources/{active_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert active_resp.status_code == 409
    assert active_resp.json()["error"]["code"] == "download_resource_task_active"
    assert provider.deleted_tasks == []

    unsupported_resp = client.post(
        f"/download-resources/{ed2k_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert unsupported_resp.status_code == 422
    assert unsupported_resp.json()["error"]["code"] == "download_source_unsupported"

    # 普通视频重投复用旧任务的现存合集 ID
    collection = VideoCollection.create(name="合集 A")
    old_video_task = DownloadTask.create(
        client=download_client,
        movie=None,
        media_kind="video",
        collection_id=collection.id,
        name="video-a",
        remote_id=HASH_C,
        state="completed",
        progress=1.0,
        import_status="completed",
    )
    video_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=old_video_task.id,
        movie_number="",
        indexer_name="manual",
        title="Video A",
        source_uri=f"magnet:?xt=urn:btih:{HASH_C}",
        info_hash=HASH_C,
        source_kind="magnet",
        resource_key=f"bt:{HASH_C}",
        state="submitted",
    )
    video_resp = client.post(
        f"/download-resources/{video_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert video_resp.status_code == 201
    assert video_resp.json()["task"]["media_kind"] == "video"
    assert video_resp.json()["task"]["collection_id"] == collection.id


def test_batch_redownload_enqueue_lane_interval_skip_and_quota_pause(
    client, auth_headers, make_library, monkeypatch
):
    definition = registry.get_task_definition(
        resource_library_service.DOWNLOAD_RESOURCE_BATCH_REDOWNLOAD_TASK_KEY
    )
    assert definition is not None
    assert definition.lane == registry.LANE_REDOWNLOAD
    assert registry.LANE_CONCURRENCY[registry.LANE_REDOWNLOAD] == 1

    download_client = _create_client(make_library, "115-batch")
    movie_existing = Movie.create(movie_number="MIDV-001", title="已有媒体")
    Media.create(
        movie=movie_existing,
        library=download_client.library,
        storage_ref={},
        file_name="MIDV-001.mp4",
        valid=True,
    )

    rec_existing = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="MIDV-001",
        indexer_name="Sukebei",
        title="MIDV-001",
        source_uri=f"magnet:?xt=urn:btih:{HASH_A}",
        info_hash=HASH_A,
        source_kind="magnet",
        resource_key=f"bt:{HASH_A}",
        state="submitted",
    )
    rec_unsupported = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="MIDV-002",
        indexer_name="manual",
        title="MIDV-002 ed2k",
        source_uri=ED2K_URI,
        info_hash="",
        source_kind="ed2k",
        resource_key="ed2k:0123456789abcdef0123456789abcdef:123456789",
        state="submitted",
    )
    rec_ok = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="MIDV-003",
        indexer_name="Sukebei",
        title="MIDV-003",
        source_uri=f"magnet:?xt=urn:btih:{HASH_B}",
        info_hash=HASH_B,
        source_kind="magnet",
        resource_key=f"bt:{HASH_B}",
        state="submitted",
    )
    rec_quota_1 = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="MIDV-004",
        indexer_name="Sukebei",
        title="MIDV-004",
        source_uri=f"magnet:?xt=urn:btih:{HASH_C}",
        info_hash=HASH_C,
        source_kind="magnet",
        resource_key=f"bt:{HASH_C}",
        state="submitted",
    )
    rec_quota_2 = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="MIDV-005",
        indexer_name="Sukebei",
        title="MIDV-005",
        source_uri=f"magnet:?xt=urn:btih:{HASH_D}",
        info_hash=HASH_D,
        source_kind="magnet",
        resource_key=f"bt:{HASH_D}",
        state="submitted",
    )

    resp = client.post(
        "/download-resources/redownload-batch",
        json={
            "record_ids": [
                rec_existing.id,
                rec_unsupported.id,
                rec_ok.id,
                rec_quota_1.id,
                rec_quota_2.id,
                rec_ok.id,
            ],
            "client_id": download_client.id,
            "submit_interval_seconds": 12,
            "skip_existing_media": True,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 202
    accepted = resp.json()
    assert accepted["task_key"] == resource_library_service.DOWNLOAD_RESOURCE_BATCH_REDOWNLOAD_TASK_KEY
    run = BackgroundTaskRun.get_by_id(accepted["task_run_id"])
    assert run.params["record_ids"] == [
        rec_existing.id,
        rec_unsupported.id,
        rec_ok.id,
        rec_quota_1.id,
        rec_quota_2.id,
    ]

    # 执行批量任务：只支持 magnet/torrent，且成功 1 条后触发配额用尽
    provider = FakeDownloadProvider(quota_after=1)
    _patch_provider(monkeypatch, provider, {"magnet", "torrent"})
    sleeps: list[float] = []
    reporter = DummyReporter()

    summary = resource_library_service.execute_batch_redownload(
        reporter,
        run.params,
        sleep_fn=sleeps.append,
    )
    assert summary["submitted_count"] == 1
    assert summary["skipped_count"] == 2
    assert summary["failed_count"] == 0
    assert summary["quota_exhausted"] is True
    assert summary["quota_paused_count"] == 2
    assert sleeps == [12]
    assert {item["reason"] for item in summary["skipped"]} == {
        "existing_media",
        "download_source_unsupported",
    }
    assert reporter.events[-1]["force"] is True
    from src.service.system.activity.task_text import has_failed_summary

    assert has_failed_summary(summary) is True


def test_list_keeps_latest_client_when_promoting_older_native_magnet(
    client, auth_headers, make_library
):
    client_a = _create_client(make_library, "old-client")
    client_b = _create_client(make_library, "new-client")
    base_time = datetime(2026, 12, 10, 12, 0, 0)

    older_magnet = DownloadSubmissionRecord.create(
        client_id=client_a.id,
        movie_number="SSIS-501",
        indexer_name="Sukebei",
        title="SSIS-501 magnet",
        source_uri=f"magnet:?xt=urn:btih:{HASH_A}&dn=SSIS-501&tr=udp://tracker.example",
        info_hash=HASH_A,
        source_kind="magnet",
        resource_key=f"bt:{HASH_A}",
        state="submitted",
        created_at=base_time,
        updated_at=base_time,
    )
    DownloadSubmissionRecord.create(
        client_id=client_b.id,
        movie_number="SSIS-501",
        indexer_name="M-Team",
        title="SSIS-501 torrent",
        source_uri="https://pt.example.com/ssis-501.torrent",
        info_hash=HASH_A,
        source_kind="torrent",
        resource_key=f"bt:{HASH_A}",
        state="submitted",
        created_at=base_time + timedelta(minutes=10),
        updated_at=base_time + timedelta(minutes=10),
    )

    resp = client.get("/download-resources", headers=auth_headers)
    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item["record_id"] == older_magnet.id
    assert item["protocol"] == "magnet"
    assert item["redownload_uri"] == older_magnet.source_uri
    assert item["latest_client_id"] == client_b.id
    assert item["latest_client_name"] == client_b.name
    assert item["latest_library_name"] == client_b.library.name


def test_redownload_rejects_hashless_torrent_before_cleaning_old_task_and_handles_null_resource_key(
    client, auth_headers, make_library, monkeypatch
):
    download_client = _create_client(make_library, "115-legacy")
    provider = FakeDownloadProvider()
    _patch_provider(monkeypatch, provider, {"magnet", "torrent", "ed2k", "http"})

    # 1) 无 info_hash 的种子记录在校验阶段拦截，不误删旧终态任务
    old_task = DownloadTask.create(
        client=download_client,
        movie="SSIS-601",
        name="SSIS-601 old",
        remote_id="remote-601",
        state="failed",
        progress=0.0,
        import_status="pending",
    )
    broken_torrent = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=old_task.id,
        movie_number="SSIS-601",
        indexer_name="M-Team",
        title="SSIS-601 broken",
        source_uri="https://pt.example.com/broken.torrent",
        info_hash="",
        source_kind="torrent",
        resource_key=None,
        state="failed",
    )
    broken_resp = client.post(
        f"/download-resources/{broken_torrent.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert broken_resp.status_code == 422
    assert broken_resp.json()["error"]["code"] == "invalid_download_resource_hash"
    assert DownloadTask.get_or_none(DownloadTask.id == old_task.id) is not None
    assert provider.deleted_tasks == []

    # 2) 老数据 resource_key=None 的普通视频：既有有效媒体时 batch 应跳过，复用旧下载器时能识别并清理旧任务
    from src.model import VideoItem

    video_item = VideoItem.create(title="Legacy Video")
    legacy_video_task = DownloadTask.create(
        client=download_client,
        movie=None,
        media_kind="video",
        name="legacy-video",
        remote_id="remote-legacy-video",
        state="completed",
        progress=1.0,
        import_status="completed",
    )
    Media.create(
        video_item=video_item,
        library=download_client.library,
        storage_ref={},
        file_name="legacy-video.mp4",
        download_task_id=legacy_video_task.id,
        valid=True,
    )
    legacy_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=legacy_video_task.id,
        movie_number="",
        indexer_name="manual",
        title="Legacy Video",
        source_uri=ED2K_URI,
        info_hash="",
        source_kind="ed2k",
        resource_key=None,
        state="submitted",
    )

    from src.i18n.locale import (
        new_language_state,
        reset_language_state,
        set_language_state,
    )

    reporter = DummyReporter()
    token = set_language_state(new_language_state("en"))
    try:
        summary = resource_library_service.execute_batch_redownload(
            reporter,
            {
                "record_ids": [legacy_record.id, broken_torrent.id],
                "client_id": download_client.id,
                "submit_interval_seconds": 0,
                "skip_existing_media": True,
            },
            sleep_fn=lambda _: None,
        )
    finally:
        reset_language_state(token)
    assert summary["submitted_count"] == 0
    assert summary["skipped_count"] == 1
    assert summary["skipped"][0]["reason"] == "existing_media"
    assert summary["failed_count"] == 1
    assert summary["failed"][0]["message"] == "The download source is missing a valid BT hash"

    # 单条重投应清理 resource_key=None 关联的旧终态任务
    redownload_resp = client.post(
        f"/download-resources/{legacy_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert redownload_resp.status_code == 201
    assert DownloadTask.get_or_none(DownloadTask.id == legacy_video_task.id) is None
    assert provider.deleted_tasks == [("remote-legacy-video", False)]


def test_download_client_quota_exhausted_until_serializes_with_utc_z_and_batch_rejects_non_positive_ids(
    client, auth_headers, make_library
):
    download_client = _create_client(make_library, "115-tz")
    download_client.quota_exhausted_until = datetime(2099, 1, 1, 12, 0, 0)
    download_client.quota_exhausted_reason = "配额已满"
    download_client.save()

    clients_resp = client.get("/download-clients", headers=auth_headers)
    assert clients_resp.status_code == 200
    serialized = next(
        item for item in clients_resp.json() if item["id"] == download_client.id
    )
    assert serialized["quota_exhausted_until"] == "2099-01-01T12:00:00Z"

    bad_batch = client.post(
        "/download-resources/redownload-batch",
        json={"record_ids": [0, -1], "client_id": download_client.id},
        headers=auth_headers,
    )
    assert bad_batch.status_code == 422


def test_ed2k_blacklist_hides_resource_and_blocks_redownload(
    client, auth_headers, make_library, monkeypatch
):
    download_client = _create_client(make_library, "115-ed2k-bl")
    provider = FakeDownloadProvider()
    _patch_provider(monkeypatch, provider, {"magnet", "torrent", "ed2k", "http"})
    ed2k_key = "ed2k:0123456789abcdef0123456789abcdef:4096"
    ed2k_uri = "ed2k://|file|ABC-999.mp4|4096|0123456789abcdef0123456789abcdef|/"
    record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        movie_number="ABC-999",
        indexer_name="ltxlib",
        title="ABC-999-LTX",
        source_uri=ed2k_uri,
        info_hash="",
        source_kind="ed2k",
        resource_key=ed2k_key,
        state="submitted",
    )
    DownloadResourceBlacklist.create(resource_key=ed2k_key, info_hash=None)

    hidden = client.get("/download-resources", headers=auth_headers)
    assert hidden.status_code == 200
    assert hidden.json()["items"] == []

    shown = client.get(
        "/download-resources",
        params={"include_blacklisted": True},
        headers=auth_headers,
    )
    assert shown.status_code == 200
    assert shown.json()["items"][0]["is_blacklisted"] is True

    blocked = client.post(
        f"/download-resources/{record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert blocked.status_code == 422
    assert blocked.json()["error"]["code"] == "download_source_blacklisted"

    # 历史非 BT 记录缺少 resource_key 时，也必须在删除旧终态任务前就被黑名单拦截。
    legacy_task = DownloadTask.create(
        client=download_client,
        movie="ABC-999",
        name="ABC-999-LEGACY",
        remote_id="legacy-remote-ed2k",
        state="failed",
        progress=0,
        import_status="failed",
    )
    legacy_record = DownloadSubmissionRecord.create(
        client_id=download_client.id,
        task_id=legacy_task.id,
        movie_number="ABC-999",
        indexer_name="manual",
        title="ABC-999-LEGACY",
        source_uri=ed2k_uri,
        info_hash="",
        source_kind="ed2k",
        resource_key=None,
        state="submitted",
    )
    legacy_blocked = client.post(
        f"/download-resources/{legacy_record.id}/redownload",
        json={"client_id": download_client.id},
        headers=auth_headers,
    )
    assert legacy_blocked.status_code == 422
    assert legacy_blocked.json()["error"]["code"] == "download_source_blacklisted"
    assert DownloadTask.get_or_none(DownloadTask.id == legacy_task.id) is not None
    assert provider.deleted_tasks == []
