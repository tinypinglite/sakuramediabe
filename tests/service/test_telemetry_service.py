import json
import platform
from datetime import timedelta

import pytest

from src.common.runtime_time import utc_now_for_db
from src.config.config import Settings, settings
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_CONTENT_KIND_VIDEO,
    LIBRARY_MODE_EXTERNAL_SCAN,
    PLAYLIST_KIND_CUSTOM,
    PLAYLIST_KIND_FAVORITES,
    PLAYLIST_KIND_SMART,
    Actor,
    ApiKey,
    ClipCollection,
    DownloadClient,
    DownloadSelectionPolicy,
    DownloadTask,
    Image,
    ImageSearchIndexState,
    Indexer,
    Media,
    MediaClip,
    MediaLibrary,
    MediaPoint,
    MediaProgress,
    MediaTag,
    MomentCollection,
    Movie,
    MovieRating,
    Playlist,
    PlaylistMovie,
    RatingDimension,
    StrmExportSettings,
    Subtitle,
    User,
    VideoCollection,
    VideoItem,
    ViewHistory,
)
from src.service.system import auth_service, telemetry_service


def test_report_posts_v3_metrics_and_persists_instance_id(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setattr(settings.media, "temp_dir", "/tmp/sakuramedia")
    monkeypatch.setattr(settings.scheduler, "enabled", True)
    monkeypatch.setattr(telemetry_service, "DOCKERENV_PATH", tmp_path / ".dockerenv")
    (tmp_path / ".dockerenv").write_text("", encoding="utf-8")

    now = utc_now_for_db()
    User.create(
        username="account",
        password_hash="hash",
        language="en",
        last_login_at=now - timedelta(hours=2),
    )

    lib_115_a = MediaLibrary.create(name="115-a", provider_key="cloud115", provider_config={})
    lib_115_b = MediaLibrary.create(name="115-b", provider_key="cloud115", provider_config={})
    lib_local = MediaLibrary.create(name="local-a", provider_key="local", provider_config={})
    MediaLibrary.create(name="guangya-empty", provider_key="guangyapan", provider_config={})

    valid_movie = Movie.create(
        movie_number="TELEMETRY-001",
        title="valid media",
        is_subscribed=True,
    )
    invalid_movie = Movie.create(
        movie_number="TELEMETRY-002",
        title="invalid media",
        is_subscribed=False,
    )
    video_item = VideoItem.create(title="normal video")
    Actor.create(name="Actor A", is_subscribed=True)
    Actor.create(name="Actor B", is_subscribed=False)
    Subtitle.create(movie=valid_movie, file_path="/subs/001.srt")

    valid_jav_media = Media.create(
        movie=valid_movie,
        library=lib_115_a,
        file_name="valid.mp4",
        file_size_bytes=100,
        valid=True,
    )
    Media.create(
        movie=invalid_movie,
        library=lib_115_b,
        file_name="invalid.mp4",
        file_size_bytes=200,
        valid=False,
    )
    valid_video_media = Media.create(
        video_item=video_item,
        library=lib_local,
        file_name="clip-src.mp4",
        file_size_bytes=50,
        valid=True,
    )

    MediaProgress.create(
        media=valid_jav_media,
        position_seconds=120,
        last_watched_at=now - timedelta(days=2),
    )
    MediaProgress.create(
        media=valid_video_media,
        position_seconds=30,
        last_watched_at=now - timedelta(days=15),
    )
    ViewHistory.create(
        entity_type="movie",
        entity_id=valid_movie.id,
        viewed_at=now - timedelta(hours=1),
    )

    ImageSearchIndexState.create(id=1, indexed_space_id="siglip2:default")
    StrmExportSettings.create(
        id=1,
        enabled=True,
        export_root_path="/data/strm",
        base_url="http://localhost:8000",
        library_ids=[lib_115_a.id, lib_local.id],
    )
    DownloadSelectionPolicy.create(id=1, rules={"min_seeders": 3}, version=2)
    client_115 = DownloadClient.create(name="115-dl", library=lib_115_a, provider_config={})
    DownloadClient.create(name="qb-dl", library=lib_local, provider_config={})
    Indexer.create(name="pt-1", url="https://pt.example", kind="pt")
    Indexer.create(name="bt-1", url="https://bt.example", kind="bt")
    DownloadTask.create(
        client=client_115,
        remote_id="r-1",
        name="t1",
        state="completed",
        import_status="completed",
    )
    DownloadTask.create(
        client=client_115,
        remote_id="r-2",
        name="t2",
        state="failed",
        import_status="pending",
    )
    ApiKey.create(
        name="mcp",
        key_hint="sk-xxxx",
        key_hash="h1",
        last_used_at=now - timedelta(days=3),
    )

    favorites = Playlist.create(kind=PLAYLIST_KIND_FAVORITES, name="Favorites")
    PlaylistMovie.create(playlist=favorites, movie=valid_movie)
    Playlist.create(kind=PLAYLIST_KIND_CUSTOM, name="Custom 1")
    Playlist.create(kind=PLAYLIST_KIND_SMART, name="Smart 1", filter_json={})
    VideoCollection.create(name="VC 1")
    image = Image.create(origin="/img/1.jpg", small="/img/1.jpg", medium="/img/1.jpg", large="/img/1.jpg")
    MediaPoint.create(media=valid_jav_media, image=image, movie_number=valid_movie.movie_number, offset_seconds=10)
    MomentCollection.create(name="MC 1")
    MediaClip.create(
        media=valid_jav_media,
        movie_number=valid_movie.movie_number,
        start_offset_seconds=0,
        end_offset_seconds=15,
        file_path="clips/1.mp4",
    )
    ClipCollection.create(name="CC 1")
    dim = RatingDimension.create(name="Story")
    MovieRating.create(movie=valid_movie, values={str(dim.id): 5}, total_score=5.0)
    MediaTag.create(name="4K", include_terms=["4k"])

    sent: list[dict[str, object]] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

    def _post(url: str, *, json: dict[str, object], timeout: float) -> _Response:
        sent.append({"url": url, "json": json, "timeout": timeout})
        return _Response()

    monkeypatch.setattr("src.service.system.telemetry_service.httpx.post", _post)

    telemetry_service.report()
    telemetry_service.report()

    assert len(sent) == 2
    first = sent[0]["json"]
    second = sent[1]["json"]
    assert [entry["url"] for entry in sent] == [
        telemetry_service.TELEMETRY_ENDPOINT,
        telemetry_service.TELEMETRY_ENDPOINT,
    ]
    assert all(entry["timeout"] == 10.0 for entry in sent)
    assert first["schema_version"] == 4
    assert first["instance_id"] == second["instance_id"]
    assert first["platform"] == platform.system().lower()
    assert first["cpu_architecture"] == platform.machine()
    assert first["managed_media_file_count"] == 2
    assert first["managed_media_total_bytes"] == 150
    assert isinstance(first["plugins"], list)
    assert first["cpu_cores"] >= 1
    assert first["deployment"] == {
        "in_docker": True,
        "has_proxy": True,
        "has_custom_temp_dir": True,
    }
    assert first["media_libraries"] == [
        {
            "provider_key": "cloud115",
            "library_count": 2,
            "valid_media_count": 1,
            "invalid_media_count": 1,
            "total_bytes": 100,
        },
        {
            "provider_key": "guangyapan",
            "library_count": 1,
            "valid_media_count": 0,
            "invalid_media_count": 0,
            "total_bytes": 0,
        },
        {
            "provider_key": "local",
            "library_count": 1,
            "valid_media_count": 1,
            "invalid_media_count": 0,
            "total_bytes": 50,
        },
    ]
    assert first["clients"] == []
    assert first["features"] == {
        "language": "en",
        "qdrant_enabled": True,
        "image_search_enabled": True,
        "image_search_indexed": True,
        "strm_export_enabled": True,
        "strm_export_library_count": 2,
        "scheduler_enabled": True,
        "download_policy_customized": True,
        "download_client_counts": {"cloud115": 1, "local": 1},
        "indexer_counts": {"pt": 1, "bt": 1},
        "api_key_count": 1,
        "api_key_active_30d": True,
    }
    assert first["content"] == {
        "jav_media_count": 1,
        "video_media_count": 1,
        "playable_movie_count": 1,
        "movie_total_count": 2,
        "movie_subscribed_count": 1,
        "actor_subscribed_count": 1,
        "video_item_count": 1,
        "subtitle_count": 1,
    }
    assert first["external_scan"] == {
        "library_count": 0,
        "jav_library_count": 0,
        "video_library_count": 0,
        "jav_matched_media_count": 0,
        "unmatched_media_count": 0,
        "ignored_media_count": 0,
        "unmatched_reason_counts": {
            "no_number": 0,
            "nfo_parse_failed": 0,
            "metadata_fetch_failed": 0,
            "scrape_disabled": 0,
            "other": 0,
        },
    }
    assert first["activity"] == {
        "last_human_activity_bucket": "24h",
        "watched_media_count_7d": 1,
        "watched_media_count_30d": 2,
        "media_progress_total_count": 2,
        "download_task_counts": {
            "downloading": 0,
            "importing": 0,
            "imported": 1,
            "import_failed": 0,
            "skipped": 0,
            "download_failed": 1,
        },
    }
    assert first["curation"] == {
        "custom_playlist_count": 1,
        "smart_playlist_count": 1,
        "favorites_movie_count": 1,
        "video_collection_count": 1,
        "media_point_count": 1,
        "moment_collection_count": 1,
        "media_clip_count": 1,
        "clip_collection_count": 1,
        "movie_rating_count": 1,
        "rating_dimension_count": 1,
        "media_tag_count": 1,
    }
    assert json.loads((tmp_path / "telemetry.json").read_text(encoding="utf-8")) == {
        "instance_id": first["instance_id"]
    }


def test_build_payload_reports_zero_metrics_for_empty_library(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")
    monkeypatch.setattr(telemetry_service, "DOCKERENV_PATH", tmp_path / "no-dockerenv")
    monkeypatch.setattr(telemetry_service, "CGROUP_PATH", tmp_path / "no-cgroup")

    payload = telemetry_service._build_payload()

    assert payload["schema_version"] == 4
    assert payload["managed_media_file_count"] == 0
    assert payload["managed_media_total_bytes"] == 0
    assert payload["media_libraries"] == []
    assert payload["clients"] == []
    assert payload["deployment"]["in_docker"] is False
    assert payload["deployment"]["has_proxy"] is False
    assert payload["features"]["language"] == "unset"
    assert payload["features"]["strm_export_enabled"] is False
    assert payload["features"]["download_policy_customized"] is False
    assert payload["activity"]["last_human_activity_bucket"] == "never"


def test_disabled_report_does_not_send_or_create_instance_id(tmp_path, monkeypatch):
    monkeypatch.setenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, " false ")
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")
    monkeypatch.setattr(
        "src.service.system.telemetry_service.httpx.post",
        lambda *args, **kwargs: pytest.fail("disabled telemetry must not post"),
    )

    telemetry_service.observe_client_headers(
        {
            "X-Sakura-Client-Platform": "macos",
            "X-Sakura-Client-Version": "0.3.7",
        }
    )
    telemetry_service.report()

    assert not (tmp_path / "telemetry.json").exists()


def test_observe_client_headers_tracks_platforms_upgrades_legacy_and_expiry(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")

    base_ts = 1_765_000_000
    # 忽略普通浏览器/脚本
    telemetry_service.observe_client_headers(
        {"User-Agent": "curl/8.7.1"}, now_ts=base_ts
    )
    assert telemetry_service._recent_clients(now_ts=base_ts) == []

    # 老前端仅带 Dart UA 时归入 unknown / legacy
    telemetry_service.observe_client_headers(
        {"User-Agent": "Dart/3.4 (dart:io)"}, now_ts=base_ts
    )
    # 新前端多端上报，以及同平台版本升级覆盖
    telemetry_service.observe_client_headers(
        {"X-Sakura-Client-Platform": "macOS", "X-Sakura-Client-Version": "0.3.6"},
        now_ts=base_ts + 10,
    )
    telemetry_service.observe_client_headers(
        {"X-Sakura-Client-Platform": "macos", "X-Sakura-Client-Version": "0.3.7"},
        now_ts=base_ts + 20,
    )
    telemetry_service.observe_client_headers(
        {"X-Sakura-Client-Platform": "ios", "X-Sakura-Client-Version": "0.3.7"},
        now_ts=base_ts + 30,
    )

    assert telemetry_service._recent_clients(now_ts=base_ts + 60) == [
        {"platform": "ios", "version": "0.3.7"},
        {"platform": "macos", "version": "0.3.7"},
        {"platform": "unknown", "version": "legacy"},
    ]

    # 8 天后 legacy 过期，已知平台仍在 30 天保留期内
    assert telemetry_service._recent_clients(now_ts=base_ts + 8 * 86400) == [
        {"platform": "ios", "version": "0.3.7"},
        {"platform": "macos", "version": "0.3.7"},
    ]

    # 31 天后全部过期
    assert telemetry_service._recent_clients(now_ts=base_ts + 31 * 86400) == []


def test_observe_client_headers_merges_external_disk_clients_before_persist(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    state_path = tmp_path / "telemetry.json"
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")

    base_ts = 1_765_000_000
    telemetry_service.observe_client_headers(
        {"X-Sakura-Client-Platform": "macos", "X-Sakura-Client-Version": "0.3.7"},
        now_ts=base_ts,
    )

    # 模拟另一个 worker 进程向同一 telemetry.json 写入了 ios 客户端
    disk_state = json.loads(state_path.read_text(encoding="utf-8"))
    disk_state["clients"]["ios"] = {"version": "0.3.7", "last_seen_at": base_ts + 5}
    state_path.write_text(json.dumps(disk_state), encoding="utf-8")

    # 本进程再收到新版本触发写盘时，不应覆盖掉磁盘上的 ios 记录
    telemetry_service.observe_client_headers(
        {"X-Sakura-Client-Platform": "macos", "X-Sakura-Client-Version": "0.3.8"},
        now_ts=base_ts + 20,
    )
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert set(persisted["clients"]) == {"ios", "macos"}
    assert persisted["clients"]["macos"]["version"] == "0.3.8"
    assert persisted["clients"]["ios"]["version"] == "0.3.7"


def test_api_requests_record_session_clients_and_ignore_api_keys(
    client, account_user, tmp_path, monkeypatch
):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")

    # 1. 新前端登录记录平台与版本
    login_res = client.post(
        "/auth/tokens",
        headers={
            "X-Sakura-Client-Platform": "windows",
            "X-Sakura-Client-Version": "0.3.8",
        },
        json={"username": account_user.username, "password": "password123"},
    )
    assert login_res.status_code == 201
    access_token = login_res.json()["access_token"]

    # 2. 老前端不带新头访问认证接口仍正常兼容，Dart UA 记录为 legacy
    legacy_res = client.get(
        "/account",
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "Dart/3.5 (dart:io)",
        },
    )
    assert legacy_res.status_code == 200

    # 3. API Key（MCP/外部脚本）不污染前端客户端统计
    created_key = auth_service.create_api_key("mcp-bot")
    api_key_res = client.get(
        "/status",
        headers={
            "Authorization": f"Bearer {created_key.key}",
            "X-Sakura-Client-Platform": "linux",
            "X-Sakura-Client-Version": "9.9.9",
        },
    )
    assert api_key_res.status_code == 200

    assert telemetry_service._recent_clients() == [
        {"platform": "unknown", "version": "legacy"},
        {"platform": "windows", "version": "0.3.8"},
    ]


def test_cpu_model_uses_device_tree_on_arm_linux_and_filters_generic_arch(
    tmp_path, monkeypatch
):
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text("processor\t: 0\nFeatures\t: fp asimd\n", encoding="utf-8")
    dt_model = tmp_path / "model"
    dt_model.write_bytes(b"Raspberry Pi 5 Model B\x00")
    monkeypatch.setattr(telemetry_service, "CPUINFO_PATH", cpuinfo)
    monkeypatch.setattr(telemetry_service, "DEVICE_TREE_MODEL_PATH", dt_model)
    monkeypatch.setattr(telemetry_service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(telemetry_service.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(telemetry_service.platform, "processor", lambda: "aarch64")

    assert telemetry_service._cpu_model() == "Raspberry Pi 5 Model B"

    dt_model.unlink()
    assert telemetry_service._cpu_model() is None


def test_external_scan_metrics_counts_status_and_error_reasons(test_db):
    managed_lib = MediaLibrary.create(
        name="managed-jav", provider_key="local", provider_config={}
    )
    scan_jav_lib = MediaLibrary.create(
        name="scan-jav",
        provider_key="cloud115",
        library_mode=LIBRARY_MODE_EXTERNAL_SCAN,
        content_kind=LIBRARY_CONTENT_KIND_JAV,
        provider_config={},
    )
    scan_video_lib = MediaLibrary.create(
        name="scan-video",
        provider_key="local",
        library_mode=LIBRARY_MODE_EXTERNAL_SCAN,
        content_kind=LIBRARY_CONTENT_KIND_VIDEO,
        provider_config={},
    )
    movie = Movie.create(movie_number="SCAN-001", title="scan movie")
    video = VideoItem.create(title="scan video")

    # 托管库与视频扫描库不计入 JAV 扫描匹配分母
    Media.create(movie=movie, library=managed_lib, file_name="m.mp4", valid=True)
    Media.create(video_item=video, library=scan_video_lib, file_name="v.mp4", valid=True)
    Media.create(movie=movie, library=scan_jav_lib, file_name="matched.mp4", valid=True)

    # 仅统计 valid=True 的未匹配与已忽略项，并归类未知原因至 other
    for name, reason, valid in (
        ("no-num.mp4", "no_number", True),
        ("bad-nfo.mp4", "nfo_parse_failed", True),
        ("fetch-1.mp4", "metadata_fetch_failed", True),
        ("fetch-2.mp4", "metadata_fetch_failed", True),
        ("disabled.mp4", "scrape_disabled", True),
        ("unknown.mp4", "unexpected_reason", True),
        ("stale.mp4", "no_number", False),
    ):
        Media.create(
            library=scan_jav_lib,
            file_name=name,
            match_status=Media.MATCH_STATUS_UNMATCHED,
            match_error_reason=reason,
            valid=valid,
        )
    Media.create(
        library=scan_jav_lib,
        file_name="ignored.mp4",
        match_status=Media.MATCH_STATUS_IGNORED,
        valid=True,
    )
    Media.create(
        library=scan_jav_lib,
        file_name="ignored-stale.mp4",
        match_status=Media.MATCH_STATUS_IGNORED,
        valid=False,
    )

    assert telemetry_service._external_scan_metrics() == {
        "library_count": 2,
        "jav_library_count": 1,
        "video_library_count": 1,
        "jav_matched_media_count": 1,
        "unmatched_media_count": 6,
        "ignored_media_count": 1,
        "unmatched_reason_counts": {
            "no_number": 1,
            "nfo_parse_failed": 1,
            "metadata_fetch_failed": 2,
            "scrape_disabled": 1,
            "other": 1,
        },
    }
