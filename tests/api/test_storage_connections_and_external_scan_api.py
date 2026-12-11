"""存储连接拆层、外部扫描对账、目录合集浏览与未匹配池 API 集成测试。"""

from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO

from PIL import Image as PillowImage

from src.model import (
    DownloadClient,
    Media,
    MediaLibrary,
    MediaProgress,
    Movie,
    StorageConnection,
    VideoItem,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    BrowseEntry,
    BrowsePage,
    ConfigField,
    ConnectionHandle,
    ExternalScanEntry,
    IndexedExternalMedia,
    LibraryHandle,
    PreparedConnection,
    PreparedLibraryConfig,
    ProviderDiagnosticCheck,
    ProviderDiagnosticReport,
    ProviderOperationError,
    ScanRootSpec,
    StorageSpaceUsage,
)
from src.service.playback import (
    external_scan_service,
    media_thumbnail_service,
    storage_connection_service,
)
from src.service.playback.strm_export_nfo import render_movie_nfo


def _jpeg_bytes() -> bytes:
    buf = BytesIO()
    PillowImage.new("RGB", (320, 200), color=(30, 100, 160)).save(buf, format="JPEG")
    return buf.getvalue()


class _FakeExternalStorage:
    def __init__(self, state: dict):
        self.state = state

    def browse(self, *, parent_ref, cursor, limit):
        return BrowsePage(entries=(), next_cursor=None)

    def scan_import_source(self, *, source_ref, progress_callback=None):
        return ()

    def read_import_file(self, *, source):
        raise NotImplementedError

    def delete_import_file(self, *, receipt):
        return None

    def stage_import_file(self, *, source, placement, source_disposition, operation_key):
        raise NotImplementedError

    def finalize_import(self, *, receipt):
        return None

    def abort_import(self, *, receipt):
        return None

    def delete_media(self, *, media):
        self.state["delete_media_calls"] += 1

    def compute_file_hash(self, *, media):
        return f"hash-{media.storage_ref.get('ext_id') or media.file_name}"

    async def handle_playback(self, *, media, context):
        raise NotImplementedError

    def generate_thumbnails(self, *, media, workspace, progress_callback=None):
        raise NotImplementedError

    def create_clip(self, *, media, start_offset_seconds, end_offset_seconds, workspace):
        raise NotImplementedError

    def validate_scan_roots(self, *, scan_roots):
        return scan_roots

    def check_scan_root_available(self, *, root_ref):
        if self.state.get("offline"):
            raise ProviderOperationError(
                provider_key="fakeext",
                operation="check_scan_root_available",
                code="source_not_found",
                safe_message="扫描根目录不可达",
                retryable=True,
            )

    def scan_external_root(self, *, root_ref, progress_callback=None):
        return tuple(self.state["entries_by_root"].get(root_ref["key"], ()))

    def index_external_media(self, *, entry, probe_metadata=True):
        return IndexedExternalMedia(
            storage_ref={"kind": "external_fake", "ext_id": entry.external_file_id, "rel": entry.relative_path},
            size_bytes=entry.size_bytes,
            duration_seconds=360,
            video_info=None,
            resolution="1920x1080",
            external_file_id=entry.external_file_id,
            content_sha1=entry.content_sha1,
        )

    def read_sidecar_bytes(self, *, source_ref, max_bytes):
        self.state["read_sidecar_calls"] = self.state.get("read_sidecar_calls", 0) + 1
        data = self.state["sidecar_bytes"][source_ref["rel"]]
        if len(data) > max_bytes:
            raise ProviderOperationError(
                provider_key="fakeext",
                operation="read_sidecar_bytes",
                code="unsupported",
                safe_message="侧车文件超过大小上限",
                retryable=False,
            )
        return data

    def open_cover_source(self, *, media):
        self.state["open_cover_calls"] = self.state.get("open_cover_calls", 0) + 1
        raise AssertionError("cloud scan should not call open_cover_source synchronously")


class _FakeConnOps:
    def __init__(self, state: dict):
        self.state = state

    def browse(self, *, parent_ref, cursor, limit):
        return BrowsePage(
            entries=(
                BrowseEntry(
                    source_ref={"key": "root1"},
                    name="合集目录",
                    entry_type="directory",
                    size_bytes=None,
                    modified_at=None,
                    is_video=False,
                ),
            ),
            next_cursor=None,
        )

    def get_space_usage(self):
        return StorageSpaceUsage(total_bytes=1000, used_bytes=400, free_bytes=600)

    def test_connection(self):
        return ProviderDiagnosticReport(
            status="ok",
            checks=(
                ProviderDiagnosticCheck(
                    key="auth", status="ok", code="ok", message="连接正常"
                ),
            ),
        )


class _FakeV21Bundle:
    provider_key = "fakeext"
    display_name = "模拟扩展存储"
    display_name_i18n = None
    connection_config_fields = (
        ConfigField(key="token", label="Token", input="secret", required=True),
    )
    connection_login = None
    managed_library_config_fields = (
        ConfigField(key="media_root", label="媒体目录", input="path", required=True),
    )
    supports_external_scan = True
    supports_external_scan_sidecars = True
    external_scan_config_fields = ()
    playback_deliveries = ("proxy",)
    downloads = None

    def __init__(self, state: dict, *, supports_sidecars: bool = True):
        self.state = state
        self.supports_external_scan_sidecars = supports_sidecars

    def prepare_connection(self, *, submitted_config, previous):
        token = str(submitted_config.get("token") or "").strip()
        if not token:
            raise ProviderOperationError(
                provider_key="fakeext",
                operation="prepare_connection",
                code="invalid_config",
                safe_message="缺少 token",
                retryable=False,
            )
        account_key = f"acct-{token.split(':')[0]}"
        return PreparedConnection(
            connection_config={"token": token},
            account_key=account_key,
        )

    def build_connection_ops(self, *, connection: ConnectionHandle):
        return _FakeConnOps(self.state)

    def prepare_library(self, *, connection, library_mode, submitted_config, previous):
        return PreparedLibraryConfig(library_config=dict(submitted_config))

    def build_storage(self, *, library: LibraryHandle):
        return _FakeExternalStorage(self.state)


def _register_fake_bundle(monkeypatch, state: dict, *, supports_sidecars: bool = True):
    bundle = _FakeV21Bundle(state, supports_sidecars=supports_sidecars)
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "_bundles",
        {"fakeext": ("fake_plugin", bundle)},
    )
    storage_connection_service.clear_space_usage_cache()
    return bundle


def test_storage_connection_crud_and_library_mode_guardrails(
    client, auth_headers, monkeypatch
):
    client.headers.update(auth_headers)
    state = {"entries_by_root": {}, "sidecar_bytes": {}, "delete_media_calls": 0}
    _register_fake_bundle(monkeypatch, state)

    # 1. 创建存储连接（secret 脱敏 + 空间统计 + 浏览 + 探测）
    resp = client.post(
        "/storage-connections",
        json={"name": "主账号", "provider_key": "fakeext", "connection_config": {"token": "u1:secret"}},
    )
    assert resp.status_code == 201
    conn = resp.json()
    assert conn["account_key"] == "acct-u1"
    assert "token" not in conn["connection_config"]
    conn_id = conn["id"]

    # 同账号重复建连接应 409
    dup = client.post(
        "/storage-connections",
        json={"name": "重复账号", "provider_key": "fakeext", "connection_config": {"token": "u1:other"}},
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "storage_connection_account_conflict"

    # 连接测试与浏览
    assert client.post(f"/storage-connections/{conn_id}/test").json()["status"] == "ok"
    browse = client.post(f"/storage-connections/{conn_id}/browse", json={}).json()
    assert browse["entries"][0]["name"] == "合集目录"

    # 2. 基于同一连接同时建 1 个托管库 + 1 个视频扫描库
    managed_resp = client.post(
        "/media-libraries",
        json={
            "name": "托管库",
            "connection_id": conn_id,
            "library_mode": "managed",
            "library_config": {"media_root": "/managed"},
        },
    )
    assert managed_resp.status_code == 201
    managed_id = managed_resp.json()["id"]

    scan_resp = client.post(
        "/media-libraries",
        json={
            "name": "主播合集",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "video",
            "library_config": {
                "scan_roots": [{"root_key": "r1", "root_ref": {"key": "r1"}, "display_path": "/videos"}]
            },
        },
    )
    assert scan_resp.status_code == 201
    scan_id = scan_resp.json()["id"]

    # 修改不可变字段被拒绝
    bad_patch = client.patch(
        f"/media-libraries/{scan_id}",
        json={"library_mode": "managed"},
    )
    assert bad_patch.status_code == 422

    # 禁止绑定下载器到外部扫描库
    bad_dc = client.post(
        "/download-clients",
        json={"name": "非法下载器", "library_id": scan_id, "provider_config": {}},
    )
    assert bad_dc.status_code == 422

    # 凭据更新清空该连接下托管库关联下载器的配额冷却
    dc = DownloadClient.create(
        name="旧下载器",
        library=managed_id,
        provider_config={},
        quota_exhausted_until=datetime.utcnow() + timedelta(hours=1),
        quota_exhausted_reason="daily_limit",
    )
    upd = client.patch(
        f"/storage-connections/{conn_id}",
        json={"connection_config": {"token": "u1:newsecret"}},
    )
    assert upd.status_code == 200
    dc_refreshed = DownloadClient.get_by_id(dc.id)
    assert dc_refreshed.quota_exhausted_until is None

    # 连接下仍有媒体库时不可删除
    assert client.delete(f"/storage-connections/{conn_id}").status_code == 409


def test_video_external_scan_reconcile_relink_folder_browse_and_readonly_delete(
    client, auth_headers, monkeypatch
):
    client.headers.update(auth_headers)
    state = {
        "entries_by_root": {
            "r1": [
                ExternalScanEntry(
                    source_ref={"rel": "主播A/2024/ep01.mp4"},
                    relative_path="主播A/2024/ep01.mp4",
                    name="ep01.mp4",
                    kind="video",
                    size_bytes=50_000_000,
                    modified_at=datetime(2025, 1, 1),
                    external_file_id="fid-1",
                    content_sha1="a" * 40,
                ),
                ExternalScanEntry(
                    source_ref={"rel": "主播A/2025/ep02.mp4"},
                    relative_path="主播A/2025/ep02.mp4",
                    name="ep02.mp4",
                    kind="video",
                    size_bytes=60_000_000,
                    modified_at=datetime(2025, 2, 1),
                    external_file_id="fid-2",
                    content_sha1="b" * 40,
                ),
                ExternalScanEntry(
                    source_ref={"rel": "散片.mp4"},
                    relative_path="散片.mp4",
                    name="散片.mp4",
                    kind="video",
                    size_bytes=20_000_000,
                    modified_at=datetime(2025, 3, 1),
                    external_file_id="fid-3",
                    content_sha1="c" * 40,
                ),
            ]
        },
        "sidecar_bytes": {},
        "delete_media_calls": 0,
    }
    _register_fake_bundle(monkeypatch, state)

    conn_id = client.post(
        "/storage-connections",
        json={"name": "扫描连接", "provider_key": "fakeext", "connection_config": {"token": "u2:s"}},
    ).json()["id"]
    lib_id = client.post(
        "/media-libraries",
        json={
            "name": "视频扫描库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "video",
            "library_config": {
                "scan_roots": [{"root_key": "r1", "root_ref": {"key": "r1"}, "display_path": "/v"}]
            },
        },
    ).json()["id"]

    # 第 1 轮扫描：新增 3 条
    stats1 = external_scan_service.scan_library(lib_id)
    assert stats1["added"] == 3
    assert stats1["invalidated"] == 0

    ep1 = Media.get(Media.external_file_id == "fid-1")
    MediaProgress.create(media=ep1, position_seconds=120)

    # 顶层文件夹浏览：1 个合集卡("主播A", 2 集) + 1 个根目录散片
    root_browse = client.get(f"/media-libraries/{lib_id}/folders").json()
    assert len(root_browse["subfolders"]) == 1
    assert root_browse["subfolders"][0]["name"] == "主播A"
    assert root_browse["subfolders"][0]["item_count"] == 2
    assert root_browse["subfolders"][0]["child_folder_count"] == 2
    assert root_browse["items"]["total"] == 1

    # 进入 "主播A" 启用 LMM 分季筛选模式（include_descendant_items=true + subfolder=2024）
    season_browse = client.get(
        f"/media-libraries/{lib_id}/folders",
        params={"path": "主播A", "include_descendant_items": "true", "subfolder": "2024"},
    ).json()
    assert season_browse["total_descendant_items"] == 2
    assert len(season_browse["subfolders"]) == 2
    assert season_browse["items"]["total"] == 1
    assert season_browse["items"]["items"][0]["file_name"] == "ep01.mp4"

    # 自定义目录别名与封面
    meta_resp = client.put(
        f"/media-libraries/{lib_id}/folder-meta",
        json={"folder_path": "主播A", "display_name": "最爱主播合集", "cover_media_id": ep1.id},
    )
    assert meta_resp.status_code == 200
    assert meta_resp.json()["display_name"] == "最爱主播合集"

    # 全局 /videos 支持按 library_id 筛选
    v_resp = client.get("/videos", params={"library_id": lib_id}).json()
    assert v_resp["total"] == 3

    # 第 2 轮扫描：ep01 重命名+移目录（同 external_file_id），散片被删除
    state["entries_by_root"]["r1"] = [
        ExternalScanEntry(
            source_ref={"rel": "主播A/精选/ep01_renamed.mp4"},
            relative_path="主播A/精选/ep01_renamed.mp4",
            name="ep01_renamed.mp4",
            kind="video",
            size_bytes=50_000_000,
            modified_at=datetime(2025, 1, 1),
            external_file_id="fid-1",
            content_sha1="a" * 40,
        ),
        state["entries_by_root"]["r1"][1],
    ]
    stats2 = external_scan_service.scan_library(lib_id)
    assert stats2["relinked_by_id"] == 1
    assert stats2["invalidated"] == 1

    ep1_after = Media.get_by_id(ep1.id)
    assert ep1_after.relative_path == "主播A/精选/ep01_renamed.mp4"
    assert ep1_after.folder_path == "主播A/精选"
    assert MediaProgress.get(MediaProgress.media == ep1_after).position_seconds == 120
    assert Media.get(Media.external_file_id == "fid-3").valid is False

    # 离线保护：根目录不可达时不标任何存量失效
    state["offline"] = True
    try:
        external_scan_service.scan_library(lib_id)
        raise AssertionError("expected offline abort")
    except Exception:
        pass
    assert Media.get_by_id(ep1.id).valid is True
    state["offline"] = False

    # 删除单条媒体记录与删库（purge_index=true）绝不调用 storage.delete_media！
    assert client.delete(f"/media/{ep1.id}").status_code == 204
    assert state["delete_media_calls"] == 0

    assert client.delete(f"/media-libraries/{lib_id}").status_code == 409
    assert client.delete(f"/media-libraries/{lib_id}", params={"purge_index": "true"}).status_code == 204
    assert state["delete_media_calls"] == 0
    assert MediaLibrary.get_or_none(MediaLibrary.id == lib_id) is None
    assert VideoItem.select().count() == 0


def test_jav_external_scan_subscribes_existing_movie_and_clears_blacklist(
    client, auth_headers, monkeypatch
):
    client.headers.update(auth_headers)
    Movie.create(movie_number="MIDE-777", title="已屏蔽影片", is_blacklisted=True)
    state = {
        "entries_by_root": {
            "r1": [
                ExternalScanEntry(
                    source_ref={"rel": "MIDE-777.mp4"},
                    relative_path="MIDE-777.mp4",
                    name="MIDE-777.mp4",
                    kind="video",
                    size_bytes=400_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="jav-bl",
                ),
            ]
        },
        "sidecar_bytes": {},
        "delete_media_calls": 0,
    }
    _register_fake_bundle(monkeypatch, state)
    conn_id = client.post(
        "/storage-connections",
        json={"name": "黑名单连接", "provider_key": "fakeext", "connection_config": {"token": "u3:s"}},
    ).json()["id"]
    lib_id = client.post(
        "/media-libraries",
        json={
            "name": "黑名单JAV库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "jav",
            "library_config": {
                "scan_roots": [{"root_key": "r1", "root_ref": {"key": "r1"}, "display_path": "/jav"}]
            },
            "scan_settings": {"fallback_online_scrape": False},
        },
    ).json()["id"]

    stats = external_scan_service.scan_library(lib_id)

    assert stats["added"] == 1
    movie = Movie.get(Movie.movie_number == "MIDE-777")
    assert movie.is_subscribed is True
    assert movie.is_blacklisted is False


def test_jav_external_scan_nfo_unmatched_pool_and_zero_repeat_scrape(
    client, auth_headers, tmp_path, monkeypatch
):
    client.headers.update(auth_headers)
    from src.config.config import settings

    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))

    nfo_bytes = render_movie_nfo(
        movie_number="SONE-100",
        title="带NFO的影片",
        summary="离线入库简介",
    )
    state = {
        "entries_by_root": {
            "r1": [
                ExternalScanEntry(
                    source_ref={"rel": "SONE-100/SONE-100.mp4"},
                    relative_path="SONE-100/SONE-100.mp4",
                    name="SONE-100.mp4",
                    kind="video",
                    size_bytes=500_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="jav-1",
                ),
                ExternalScanEntry(
                    source_ref={"rel": "SONE-100/movie.nfo"},
                    relative_path="SONE-100/movie.nfo",
                    name="movie.nfo",
                    kind="nfo",
                    size_bytes=len(nfo_bytes),
                    modified_at=datetime(2025, 5, 1),
                ),
                ExternalScanEntry(
                    source_ref={"rel": "SONE-100/fanart.jpg"},
                    relative_path="SONE-100/fanart.jpg",
                    name="fanart.jpg",
                    kind="image",
                    size_bytes=1024,
                    modified_at=datetime(2025, 5, 1),
                ),
                ExternalScanEntry(
                    source_ref={"rel": "misc/unknown_clip.mp4"},
                    relative_path="misc/unknown_clip.mp4",
                    name="unknown_clip.mp4",
                    kind="video",
                    size_bytes=400_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="jav-2",
                ),
                ExternalScanEntry(
                    source_ref={"rel": "misc/MIDE-777.mp4"},
                    relative_path="misc/MIDE-777.mp4",
                    name="MIDE-777.mp4",
                    kind="video",
                    size_bytes=400_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="jav-3",
                ),
            ]
        },
        "sidecar_bytes": {
            "SONE-100/movie.nfo": nfo_bytes,
            "SONE-100/fanart.jpg": _jpeg_bytes(),
        },
        "delete_media_calls": 0,
    }
    _register_fake_bundle(monkeypatch, state)

    conn_id = client.post(
        "/storage-connections",
        json={"name": "JAV扫描连接", "provider_key": "fakeext", "connection_config": {"token": "u3:s"}},
    ).json()["id"]
    lib_id = client.post(
        "/media-libraries",
        json={
            "name": "外部JAV库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "jav",
            "library_config": {
                "scan_roots": [{"root_key": "r1", "root_ref": {"key": "r1"}, "display_path": "/jav"}]
            },
            "scan_settings": {
                "prefer_local_nfo": True,
                "fallback_online_scrape": False,
            },
        },
    ).json()["id"]

    stats1 = external_scan_service.scan_library(lib_id)
    assert stats1["added"] == 1
    assert stats1["unmatched_added"] == 2
    assert Movie.select().count() == 1
    assert Movie.get(Movie.movie_number == "SONE-100").title == "带NFO的影片"
    assert Movie.get(Movie.movie_number == "SONE-100").is_subscribed is True

    # 未匹配媒体绝不进入全量缩略图队列！
    pending_counts = media_thumbnail_service.count_media_states()
    assert pending_counts.pending_media == 1  # 仅 SONE-100 那 1 条 matched

    # 第 2 轮扫描：未变更的未匹配项直接跳过
    stats2 = external_scan_service.scan_library(lib_id)
    assert stats2["added"] == 0
    assert stats2["unmatched_added"] == 0
    assert stats2["rematched"] == 0

    # 全局 /movies 按 library_id 过滤
    movies_resp = client.get("/movies", params={"library_id": lib_id}).json()
    assert movies_resp["total"] == 1
    assert movies_resp["items"][0]["movie_number"] == "SONE-100"

    # 未匹配列表 API + 忽略 + 手工建片转正
    unmatched = client.get(f"/media-libraries/{lib_id}/unmatched").json()
    assert unmatched["total"] == 2
    by_name = {item["file_name"]: item for item in unmatched["items"]}
    assert by_name["unknown_clip.mp4"]["match_error_reason"] == "no_number"
    assert by_name["MIDE-777.mp4"]["match_error_reason"] == "scrape_disabled"
    assert by_name["MIDE-777.mp4"]["parsed_movie_number"] == "MIDE-777"
    assert by_name["MIDE-777.mp4"]["play_url"]

    # 忽略 unknown_clip.mp4
    ign = client.patch(
        f"/media-libraries/{lib_id}/unmatched/status",
        json={"media_ids": [by_name["unknown_clip.mp4"]["media_id"]], "match_status": "ignored"},
    )
    assert ign.status_code == 200
    assert ign.json()["updated_count"] == 1
    assert client.get(f"/media-libraries/{lib_id}/unmatched").json()["total"] == 1
    assert client.get(
        f"/media-libraries/{lib_id}/unmatched", params={"status": "ignored"}
    ).json()["total"] == 1

    # 手工建片转正 MIDE-777.mp4
    create_resp = client.post(
        f"/media-libraries/{lib_id}/unmatched/{by_name['MIDE-777.mp4']['media_id']}/create-movie",
        json={
            "movie_number": "MIDE-777",
            "title": "绝版手工影片",
            "maker_name": "Moodyz",
            "actor_names": ["测试女优"],
            "tag_names": ["绝版"],
        },
    )
    assert create_resp.status_code == 201
    assert create_resp.json()["movie_number"] == "MIDE-777"
    assert client.get(f"/media-libraries/{lib_id}/unmatched").json()["total"] == 0
    assert client.get("/movies", params={"library_id": lib_id}).json()["total"] == 2

    # JAV 文件夹浏览仅展示 matched，不混入 unmatched/ignored
    folders_jav = client.get(f"/media-libraries/{lib_id}/folders").json()
    assert folders_jav["total_descendant_items"] == 2  # SONE-100 + 转正的 MIDE-777

    # 建库自动触发首次扫描入队验证 + 封面查询非空验证
    lib_detail = client.get(f"/media-libraries/{lib_id}").json()
    assert lib_detail["id"] == lib_id
    # 给 SONE-100 绑封面后 preview_covers 应非空
    from src.model import BackgroundTaskRun, Image

    img = Image.create(origin="movies/sone100/cover.jpg", small="movies/sone100/cover.jpg", medium="movies/sone100/cover.jpg", large="movies/sone100/cover.jpg")
    Movie.update(cover_image=img.id).where(Movie.movie_number == "SONE-100").execute()
    lib_detail_with_cover = client.get(f"/media-libraries/{lib_id}").json()
    assert len(lib_detail_with_cover["preview_covers"]) == 1
    assert BackgroundTaskRun.select().where(
        BackgroundTaskRun.task_key == external_scan_service.EXTERNAL_LIBRARY_SCAN_TASK_KEY,
        BackgroundTaskRun.mutex_key == f"external_scan_lib:{lib_id}",
    ).exists()

    # P1 同路径替换文件（external_file_id 变更）时必须刷新 storage_ref
    state["entries_by_root"]["r1"][0] = ExternalScanEntry(
        source_ref={"rel": "SONE-100/SONE-100.mp4", "replaced_id": "f1-replaced"},
        relative_path="SONE-100/SONE-100.mp4",
        name="SONE-100.mp4",
        kind="video",
        size_bytes=600_000_000,
        modified_at=datetime(2025, 6, 1),
        external_file_id="ext-f1-replaced",
        content_sha1="e" * 40,
    )
    external_scan_service.scan_library(lib_id)
    refreshed_media = Media.get(Media.movie == "SONE-100")
    assert refreshed_media.external_file_id == "ext-f1-replaced"
    assert refreshed_media.storage_ref["ext_id"] == "ext-f1-replaced"
    assert refreshed_media.file_size_bytes == 600_000_000


def test_leaf_season_auto_descendants_folder_meta_and_orphan_video_cleanup(
    client, auth_headers, monkeypatch
):
    client.headers.update(auth_headers)
    from src.model import Image, VideoItem
    from src.service.playback import external_scan_service

    state = {
        "entries_by_root": {
            "r1": [
                ExternalScanEntry(
                    source_ref={"rel": "番剧A/第一季/ep01.mp4"},
                    relative_path="番剧A/第一季/ep01.mp4",
                    name="ep01.mp4",
                    kind="video",
                    size_bytes=1024,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="ev1",
                ),
                ExternalScanEntry(
                    source_ref={"rel": "番剧A/第二季/ep02.mp4"},
                    relative_path="番剧A/第二季/ep02.mp4",
                    name="ep02.mp4",
                    kind="video",
                    size_bytes=2048,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="ev2",
                ),
            ]
        },
        "delete_media_calls": 0,
    }
    _register_fake_bundle(monkeypatch, state)

    conn_id = client.post(
        "/storage-connections",
        json={"name": "视频连接2", "provider_key": "fakeext", "connection_config": {"token": "u4:s"}},
    ).json()["id"]
    lib_id = client.post(
        "/media-libraries",
        json={
            "name": "视频分季库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "video",
            "library_config": {
                "scan_roots": [{"root_key": "r1", "root_ref": {"key": "r1"}, "display_path": "/v"}]
            },
        },
    ).json()["id"]
    external_scan_service.scan_library(lib_id)

    # 不传 include_descendant_items 进入叶子分季目录「番剧A」，后端自动返回全部子孙视频
    season_browse = client.get(
        f"/media-libraries/{lib_id}/folders", params={"path": "番剧A"}
    ).json()
    assert len(season_browse["subfolders"]) == 2
    assert season_browse["items"]["total"] == 2

    # 设置目录封面后仅改 display_name，响应仍保留 cover_image
    media_v1 = Media.get(Media.file_name == "ep01.mp4")
    cover = Image.create(origin="v/c1.jpg", small="v/c1.jpg", medium="v/c1.jpg", large="v/c1.jpg")
    VideoItem.update(cover_image=cover.id).where(VideoItem.id == media_v1.video_item_id).execute()
    set_cover = client.put(
        f"/media-libraries/{lib_id}/folder-meta",
        json={"folder_path": "番剧A", "cover_media_id": media_v1.id},
    )
    assert set_cover.status_code == 200
    assert set_cover.json()["cover_image"] is not None
    rename_only = client.put(
        f"/media-libraries/{lib_id}/folder-meta",
        json={"folder_path": "番剧A", "display_name": "番剧A别名"},
    )
    assert rename_only.status_code == 200
    assert rename_only.json()["display_name"] == "番剧A别名"
    assert rename_only.json()["cover_image"] is not None

    # 删除外部普通视频 Media 应同步清理孤立 VideoItem 且绝不删外部原片
    assert VideoItem.select().count() == 2
    del_resp = client.delete(f"/media/{media_v1.id}")
    assert del_resp.status_code == 204
    assert VideoItem.select().count() == 1
    assert state["delete_media_calls"] == 0


def test_cloud_provider_disables_sidecars_scrapes_sequentially_and_backfills_video_cover_from_thumbnail(
    client, auth_headers, tmp_path, monkeypatch
):
    client.headers.update(auth_headers)
    from src.config.config import settings
    from src.plugins.provider_protocol import ThumbnailArtifact
    from src.service.catalog.plugin_sources import MetadataSourceService
    from src.service.playback import media_thumbnail_storage

    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path))

    state = {
        "entries_by_root": {
            "r-jav": [
                ExternalScanEntry(
                    source_ref={"rel": "SSIS-201/SSIS-201-cd1.mp4"},
                    relative_path="SSIS-201/SSIS-201-cd1.mp4",
                    name="SSIS-201-cd1.mp4",
                    kind="video",
                    size_bytes=500_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="c-jav-1",
                    content_sha1="1" * 40,
                ),
                ExternalScanEntry(
                    source_ref={"rel": "SSIS-201/SSIS-201-cd2.mp4"},
                    relative_path="SSIS-201/SSIS-201-cd2.mp4",
                    name="SSIS-201-cd2.mp4",
                    kind="video",
                    size_bytes=500_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="c-jav-2",
                    content_sha1="2" * 40,
                ),
                ExternalScanEntry(
                    source_ref={"rel": "SSIS-202/SSIS-202.mp4"},
                    relative_path="SSIS-202/SSIS-202.mp4",
                    name="SSIS-202.mp4",
                    kind="video",
                    size_bytes=500_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="c-jav-3",
                    content_sha1="3" * 40,
                ),
                # 即使快照中存在侧车文件，网盘库也绝不读取
                ExternalScanEntry(
                    source_ref={"rel": "SSIS-201/movie.nfo"},
                    relative_path="SSIS-201/movie.nfo",
                    name="movie.nfo",
                    kind="nfo",
                    size_bytes=128,
                    modified_at=datetime(2025, 5, 1),
                ),
                ExternalScanEntry(
                    source_ref={"rel": "SSIS-201/SSIS-201.srt"},
                    relative_path="SSIS-201/SSIS-201.srt",
                    name="SSIS-201.srt",
                    kind="subtitle",
                    size_bytes=64,
                    modified_at=datetime(2025, 5, 1),
                ),
                ExternalScanEntry(
                    source_ref={"rel": "misc/no_number_clip.mp4"},
                    relative_path="misc/no_number_clip.mp4",
                    name="no_number_clip.mp4",
                    kind="video",
                    size_bytes=400_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="c-jav-unmatched",
                    content_sha1="4" * 40,
                ),
            ],
            "r-vid": [
                ExternalScanEntry(
                    source_ref={"rel": "clips/demo.mp4"},
                    relative_path="clips/demo.mp4",
                    name="demo.mp4",
                    kind="video",
                    size_bytes=50_000_000,
                    modified_at=datetime(2025, 5, 1),
                    external_file_id="c-vid-1",
                    content_sha1="5" * 40,
                ),
                ExternalScanEntry(
                    source_ref={"rel": "clips/demo.jpg"},
                    relative_path="clips/demo.jpg",
                    name="demo.jpg",
                    kind="image",
                    size_bytes=1024,
                    modified_at=datetime(2025, 5, 1),
                ),
            ],
        },
        "sidecar_bytes": {
            "SSIS-201/movie.nfo": b"<movie><num>SSIS-201</num></movie>",
            "SSIS-201/SSIS-201.srt": b"1\n00:00:01,000 --> 00:00:02,000\nhi\n",
            "clips/demo.jpg": _jpeg_bytes(),
        },
        "delete_media_calls": 0,
    }
    _register_fake_bundle(monkeypatch, state, supports_sidecars=False)

    providers_resp = client.get("/storage-connections/providers").json()
    assert providers_resp[0]["supports_external_scan_sidecars"] is False

    conn = client.post(
        "/storage-connections",
        json={"name": "网盘连接", "provider_key": "fakeext", "connection_config": {"token": "u9:s"}},
    ).json()
    assert conn["supports_external_scan_sidecars"] is False
    conn_id = conn["id"]

    # 提交旧前端可能携带的 sidecar=True 标志时，后端应平滑归零为 False 不报错
    jav_lib = client.post(
        "/media-libraries",
        json={
            "name": "网盘JAV库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "jav",
            "library_config": {
                "scan_roots": [{"root_key": "r-jav", "root_ref": {"key": "r-jav"}, "display_path": "/jav"}]
            },
            "scan_settings": {
                "prefer_local_nfo": True,
                "lock_nfo_metadata": True,
                "import_sidecar_extrafanart": True,
                "import_sidecar_subtitles": True,
                "fallback_online_scrape": True,
            },
        },
    ).json()
    assert jav_lib["scan_settings"]["prefer_local_nfo"] is False
    assert jav_lib["scan_settings"]["lock_nfo_metadata"] is False
    assert jav_lib["scan_settings"]["import_sidecar_extrafanart"] is False
    assert jav_lib["scan_settings"]["import_sidecar_subtitles"] is False
    assert jav_lib["scan_settings"]["fallback_online_scrape"] is True

    scraped_numbers: list[str] = []
    media_counts_at_scrape: list[tuple[str, int]] = []

    def _fake_import_by_number(number, _catalog_import, *, force_subscribed=False):
        del force_subscribed
        media_counts_at_scrape.append(
            (number, Media.select().where(Media.library == jav_lib["id"]).count())
        )
        scraped_numbers.append(number)
        movie, created = Movie.get_or_create(
            movie_number=number, defaults={"title": f"在线-{number}"}
        )
        return movie, created

    monkeypatch.setattr(MetadataSourceService, "import_by_number", _fake_import_by_number)
    jav_stats = external_scan_service.scan_library(jav_lib["id"])
    assert jav_stats["added"] == 3
    assert jav_stats["unmatched_added"] == 1
    # SSIS-201 的 cd1/cd2 去重只刮削一次；SSIS-202 刮削时前两条 Media 已立即落库（非全批阻塞）
    assert scraped_numbers == ["SSIS-201", "SSIS-202"]
    assert media_counts_at_scrape == [("SSIS-201", 0), ("SSIS-202", 2)]
    assert state.get("read_sidecar_calls", 0) == 0
    assert state.get("open_cover_calls", 0) == 0

    # 普通视频网盘库：不读侧车图、不同步拉 Range 抽首帧；缩略图落盘后自动补齐独立封面
    vid_lib = client.post(
        "/media-libraries",
        json={
            "name": "网盘视频库",
            "connection_id": conn_id,
            "library_mode": "external_scan",
            "content_kind": "video",
            "library_config": {
                "scan_roots": [{"root_key": "r-vid", "root_ref": {"key": "r-vid"}, "display_path": "/vid"}]
            },
        },
    ).json()
    vid_stats = external_scan_service.scan_library(vid_lib["id"])
    assert vid_stats["added"] == 1
    assert state.get("read_sidecar_calls", 0) == 0
    assert state.get("open_cover_calls", 0) == 0

    vid_media = Media.get(Media.external_file_id == "c-vid-1")
    video_item = VideoItem.get_by_id(vid_media.video_item_id)
    assert video_item.cover_image_id is None

    thumb_path = tmp_path / "thumb0.webp"
    PillowImage.new("RGB", (160, 90), color=(20, 80, 140)).save(thumb_path, format="WEBP")
    media_thumbnail_storage.persist_thumbnails(
        vid_media,
        [(ThumbnailArtifact(offset_seconds=0, relative_path="thumb0.webp"), thumb_path)],
    )
    refreshed_video = VideoItem.get_by_id(video_item.id)
    assert refreshed_video.cover_image_id is not None
    assert refreshed_video.cover_image.origin.startswith(f"videos/{video_item.id}/cover/")
    assert (tmp_path / refreshed_video.cover_image.origin).is_file()

    # 回归：page_size=200 连续播放目录浏览与未匹配列表 play_provider_key，以及禁止外部扫描库迁出
    folders_resp = client.get(
        f"/media-libraries/{vid_lib['id']}/folders",
        params={"page_size": 200},
    )
    assert folders_resp.status_code == 200

    unmatched_resp = client.get(
        f"/media-libraries/{jav_lib['id']}/unmatched",
        params={"page_size": 200},
    )
    assert unmatched_resp.status_code == 200
    unmatched_items = unmatched_resp.json()["items"]
    assert len(unmatched_items) == 1
    assert unmatched_items[0]["play_provider_key"] == "fakeext"

    transfer_resp = client.post(
        "/media-transfers/candidates",
        json={"media_ids": [vid_media.id]},
    )
    assert transfer_resp.status_code == 422
    assert transfer_resp.json()["error"]["code"] == "media_transfer_source_external_scan_forbidden"
