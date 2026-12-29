"""字幕原名排序与单删、外部扫描增量同步、局部 NFO/字幕刷新与三态字幕筛选集成测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image as PillowImage

from src.common.media_paths import movie_subtitle_dir
from src.config.config import settings
from src.model import (
    LIBRARY_CONTENT_KIND_JAV,
    LIBRARY_MODE_EXTERNAL_SCAN,
    MediaLibrary,
    Movie,
    StorageConnection,
    Subtitle,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    BrowsePage,
    ConnectionHandle,
    ExternalScanEntry,
    IndexedExternalMedia,
    LibraryHandle,
    PreparedConnection,
    PreparedLibraryConfig,
    ProviderDiagnosticReport,
)
from src.service.catalog import movie_subtitle_service, ownership_gateway
from src.service.catalog.plugin_sources import MetadataSourceService
from src.service.playback import external_scan_service, media_library_service


def _png_bytes(color: tuple[int, int, int] = (20, 120, 200), size=(600, 400)) -> bytes:
    buf = BytesIO()
    PillowImage.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _srt_bytes(text: str) -> bytes:
    return f"1\n00:00:01,000 --> 00:00:02,000\n{text}\n".encode()


def _classify(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in {".mp4", ".mkv"}:
        return "video"
    if suffix in {".srt", ".ass", ".ssa", ".vtt"}:
        return "subtitle"
    if suffix == ".nfo":
        return "nfo"
    if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
        return "image"
    return "other"


class _DiskFakeExternalStorage:
    """基于真实 tmp_path 磁盘的外部扫描存储，用于验证全量/单目录侧车同步与读盘次数。"""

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
        raise AssertionError("external_scan must never delete source media")

    def compute_file_hash(self, *, media):
        return f"hash-{media.file_name}"

    async def handle_playback(self, *, media, context):
        raise NotImplementedError

    def generate_thumbnails(self, *, media, workspace, progress_callback=None):
        raise NotImplementedError

    def create_clip(self, *, media, start_offset_seconds, end_offset_seconds, workspace):
        raise NotImplementedError

    def validate_scan_roots(self, *, scan_roots):
        return scan_roots

    def check_scan_root_available(self, *, root_ref):
        return None

    def _entry_for(self, root: Path, path: Path) -> ExternalScanEntry:
        st = path.stat()
        rel = path.relative_to(root).as_posix()
        return ExternalScanEntry(
            source_ref={"root": str(root), "rel": rel},
            relative_path=rel,
            name=path.name,
            kind=_classify(path.name),
            size_bytes=st.st_size,
            modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
            external_file_id=f"{st.st_dev}:{st.st_ino}",
        )

    def scan_external_root(self, *, root_ref, progress_callback=None):
        self.state["root_scan_calls"] = self.state.get("root_scan_calls", 0) + 1
        root = Path(root_ref["path"])
        entries = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if _classify(path.name) == "other":
                continue
            entries.append(self._entry_for(root, path))
        return tuple(entries)

    def scan_external_media_directory(self, *, media):
        self.state["dir_scan_calls"] = self.state.get("dir_scan_calls", 0) + 1
        root = Path(media.storage_ref["root"])
        target = root / media.storage_ref["rel"]
        parent = target.parent
        self.state.setdefault("scanned_dirs", []).append(str(parent))
        entries = []
        for child in sorted(parent.iterdir()):
            if child.is_file() and _classify(child.name) != "other":
                entries.append(self._entry_for(root, child))
            elif child.is_dir() and child.name.casefold() == "extrafanart":
                for extra in sorted(child.iterdir()):
                    if extra.is_file() and _classify(extra.name) == "image":
                        entries.append(self._entry_for(root, extra))
        return tuple(entries)

    def index_external_media(self, *, entry, probe_metadata=True):
        return IndexedExternalMedia(
            storage_ref={
                "kind": "external_disk",
                "root": entry.source_ref["root"],
                "rel": entry.relative_path,
            },
            size_bytes=entry.size_bytes,
            duration_seconds=3600,
            video_info=None,
            resolution="1920x1080",
            external_file_id=entry.external_file_id,
        )

    def read_sidecar_bytes(self, *, source_ref, max_bytes):
        self.state["read_sidecar_calls"] = self.state.get("read_sidecar_calls", 0) + 1
        target = Path(source_ref["root"]) / source_ref["rel"]
        data = target.read_bytes()
        assert len(data) <= max_bytes
        return data


class _DiskFakeBundle:
    provider_key = "fake_local_sub"
    display_name = "Fake Local Sub"
    storage_kind = "local"
    playback_deliveries = ("proxy",)
    connection_config_fields = ()
    managed_library_config_fields = ()
    external_scan_config_fields = ()
    supports_external_scan = True
    supports_external_scan_sidecars = True
    download = None

    def __init__(self, state: dict):
        self.state = state

    def prepare_connection(self, *, submitted_config, previous):
        return PreparedConnection(connection_config=dict(submitted_config), account_key=None)

    def build_connection_ops(self, *, connection: ConnectionHandle):
        return None

    def test_connection(self, *, connection: ConnectionHandle):
        return ProviderDiagnosticReport(status="ok", summary="ok", checks=())

    def prepare_library(self, *, connection, library_mode, submitted_config, previous):
        return PreparedLibraryConfig(library_config=dict(submitted_config))

    def build_storage(self, *, library: LibraryHandle):
        return _DiskFakeExternalStorage(self.state)


@pytest.fixture
def fake_external_env(test_db, tmp_path, monkeypatch):
    asset_root = tmp_path / "assets"
    scan_root = tmp_path / "media_root"
    scan_root.mkdir(parents=True)
    monkeypatch.setattr(settings.media, "import_image_root_path", str(asset_root))
    monkeypatch.setattr(settings.media, "allowed_min_video_file_size", 10)
    monkeypatch.setattr("src.config.optional_services.image_search_enabled", lambda: False)
    state: dict = {"read_sidecar_calls": 0, "root_scan_calls": 0, "dir_scan_calls": 0}
    bundle = _DiskFakeBundle(state)
    monkeypatch.setattr(
        MEDIA_PROVIDER_REGISTRY,
        "_bundles",
        {bundle.provider_key: ("fake_plugin", bundle)},
    )
    conn = StorageConnection.create(
        name="本地测试连接",
        provider_key=bundle.provider_key,
        connection_config={},
    )
    library = MediaLibrary.create(
        name="本地测试扫描库",
        connection=conn,
        provider_key=bundle.provider_key,
        library_mode=LIBRARY_MODE_EXTERNAL_SCAN,
        content_kind=LIBRARY_CONTENT_KIND_JAV,
        library_config={
            "scan_roots": [
                {
                    "root_key": "r1",
                    "root_ref": {"path": str(scan_root)},
                    "display_path": str(scan_root),
                }
            ]
        },
        scan_settings={
            "auto_scan_enabled": True,
            "scan_interval_minutes": 30,
            "min_video_size_bytes": 10,
            "exclude_patterns": [],
            "local_write_settle_seconds": 0,
            "prefer_local_nfo": True,
            "fallback_online_scrape": False,
            "lock_nfo_metadata": True,
            "import_sidecar_extrafanart": True,
            "import_sidecar_subtitles": True,
        },
    )
    yield library, scan_root, asset_root, state


def test_subtitle_display_name_natural_order_and_delete_permissions(
    client, auth_headers, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "assets"))
    movie = Movie.create(movie_number="SONE-101", title="自然排序测试")
    other = Movie.create(movie_number="SONE-102", title="其他影片")

    r10 = movie_subtitle_service.import_subtitle_content(
        movie.movie_number, _srt_bytes("cd10"), "SONE-101-cd10.srt", source_kind=Subtitle.SOURCE_KIND_PLUGIN
    )
    r2 = movie_subtitle_service.import_subtitle_content(
        movie.movie_number, _srt_bytes("cd2"), "SONE-101-cd2.srt", source_kind=Subtitle.SOURCE_KIND_IMPORT
    )
    r1 = movie_subtitle_service.import_subtitle_content(
        movie.movie_number, _srt_bytes("cd1"), "SONE-101-cd1.srt", source_kind=Subtitle.SOURCE_KIND_PLUGIN
    )
    # 插入一条外部扫描来源字幕
    ext_path = movie_subtitle_dir(movie.movie_number) / "SONE-101-99.srt"
    ext_path.parent.mkdir(parents=True, exist_ok=True)
    ext_path.write_bytes(_srt_bytes("ext"))
    ext_row = Subtitle.create(
        movie=movie,
        file_path=str(ext_path),
        display_name="SONE-101-cd3.srt",
        source_kind=Subtitle.SOURCE_KIND_EXTERNAL_SCAN,
        source_library_id=1,
        source_key="r1:SONE-101/SONE-101-cd3.srt",
    )

    resp = client.get(f"/movies/{movie.movie_number}/subtitles", headers=auth_headers)
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [item["file_name"] for item in items] == [
        "SONE-101-cd1.srt",
        "SONE-101-cd2.srt",
        "SONE-101-cd3.srt",
        "SONE-101-cd10.srt",
    ]
    assert [item["source_kind"] for item in items] == [
        "plugin",
        "import",
        "external_scan",
        "plugin",
    ]

    # 外部扫描字幕禁止直接删除
    del_ext = client.delete(
        f"/movies/{movie.movie_number}/subtitles/{ext_row.id}", headers=auth_headers
    )
    assert del_ext.status_code == 422
    assert del_ext.json()["error"]["code"] == "external_scan_subtitle_readonly"
    assert ext_path.is_file()

    # 归属他片的字幕报 404
    del_wrong = client.delete(
        f"/movies/{other.movie_number}/subtitles/{r1.subtitle_id}", headers=auth_headers
    )
    assert del_wrong.status_code == 404

    # 非外扫字幕删除成功，同时清理物理文件
    r1_row = Subtitle.get_by_id(r1.subtitle_id)
    r1_file = Path(r1_row.file_path)
    assert r1_file.is_file()
    del_ok = client.delete(
        f"/movies/{movie.movie_number}/subtitles/{r1.subtitle_id}", headers=auth_headers
    )
    assert del_ok.status_code == 204
    assert not r1_file.is_file()
    assert Subtitle.get_or_none(Subtitle.id == r1.subtitle_id) is None

    # 其余字幕（含 r2 / r10 / ext）不受影响
    remaining = client.get(f"/movies/{movie.movie_number}/subtitles", headers=auth_headers).json()["items"]
    assert [item["file_name"] for item in remaining] == [
        "SONE-101-cd2.srt",
        "SONE-101-cd3.srt",
        "SONE-101-cd10.srt",
    ]
    assert r2.subtitle_id is not None and r10.subtitle_id is not None


def test_external_scan_p1_syncs_subtitle_wash_add_remove_and_preserves_plugin_sub(
    fake_external_env,
):
    library, scan_root, _asset_root, state = fake_external_env
    movie_dir = scan_root / "SSIS-201"
    movie_dir.mkdir(parents=True)
    (movie_dir / "SSIS-201-cd1.mp4").write_bytes(b"\x00" * 100)
    (movie_dir / "SSIS-201-cd2.mp4").write_bytes(b"\x00" * 100)
    (movie_dir / "movie.nfo").write_text(
        "<movie><num>SSIS-201</num><title>原始标题</title></movie>", encoding="utf-8"
    )
    sub1 = movie_dir / "SSIS-201-cd1.srt"
    sub2 = movie_dir / "SSIS-201-cd2.srt"
    sub1.write_bytes(_srt_bytes("v1-cd1"))
    sub2.write_bytes(_srt_bytes("v1-cd2"))

    external_scan_service.scan_library(library.id)

    movie = Movie.get(Movie.movie_number == "SSIS-201")
    # 额外导入一条插件字幕，验证外扫对账绝不误删它
    plugin_res = movie_subtitle_service.import_subtitle_content(
        movie.movie_number, _srt_bytes("from-plugin"), "plugin-sub.srt", source_kind=Subtitle.SOURCE_KIND_PLUGIN
    )
    assert plugin_res.subtitle_id is not None

    initial_items = movie_subtitle_service.get_movie_subtitles(movie.movie_number).items
    assert [item.file_name for item in initial_items] == [
        "plugin-sub.srt",
        "SSIS-201-cd1.srt",
        "SSIS-201-cd2.srt",
    ]
    cd1_id = next(item.subtitle_id for item in initial_items if item.file_name == "SSIS-201-cd1.srt")
    cd2_row = Subtitle.get(
        (Subtitle.movie == movie) & (Subtitle.display_name == "SSIS-201-cd2.srt")
    )
    cd2_cached_path = Path(cd2_row.file_path)

    # 无变化再次扫描：不应重复读磁盘字幕文件
    reads_before = state["read_sidecar_calls"]
    external_scan_service.scan_library(library.id)
    assert state["read_sidecar_calls"] == reads_before

    # 洗版替换 cd1、删除 cd2、新增 cd3
    sub1.write_bytes(_srt_bytes("v2-washed-cd1-longer-content"))
    sub2.unlink()
    (movie_dir / "SSIS-201-cd3.srt").write_bytes(_srt_bytes("v1-cd3"))

    external_scan_service.scan_library(library.id)

    after_items = movie_subtitle_service.get_movie_subtitles(movie.movie_number).items
    assert [item.file_name for item in after_items] == [
        "plugin-sub.srt",
        "SSIS-201-cd1.srt",
        "SSIS-201-cd3.srt",
    ]
    # cd1 原地更新（不留旧轨）
    cd1_after = next(item for item in after_items if item.file_name == "SSIS-201-cd1.srt")
    assert cd1_after.subtitle_id == cd1_id
    assert b"v2-washed-cd1" in movie_subtitle_service.read_subtitle_content(movie.id, cd1_id).content
    # cd2 缓存文件已物理清理
    assert not cd2_cached_path.exists()

    # 删除外部扫描库（仅清索引）：清理外扫字幕，但保留插件字幕
    media_library_service.delete_library(library.id, purge_index=True)
    left = movie_subtitle_service.get_movie_subtitles(movie.movie_number).items
    assert [item.file_name for item in left] == ["plugin-sub.srt"]


def test_metadata_refresh_updates_local_nfo_artwork_and_subtitles_without_online_plugins(
    client, auth_headers, fake_external_env, monkeypatch
):
    library, scan_root, asset_root, state = fake_external_env
    monkeypatch.setattr(MetadataSourceService, "enabled_plugin_sources", classmethod(lambda cls: ()))

    movie_dir = scan_root / "SSIS-301"
    other_dir = scan_root / "SSIS-999"
    extrafanart_dir = movie_dir / "extrafanart"
    extrafanart_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    (movie_dir / "SSIS-301.mp4").write_bytes(b"\x00" * 100)
    (other_dir / "SSIS-999.mp4").write_bytes(b"\x00" * 100)
    nfo_file = movie_dir / "movie.nfo"
    nfo_file.write_text(
        "<movie><num>SSIS-301</num><title>旧标题</title><plot>旧简介</plot>"
        "<studio>旧片商</studio><actor><name>旧演员</name></actor><tag>旧标签</tag></movie>",
        encoding="utf-8",
    )
    cover_file = movie_dir / "fanart.png"
    cover_file.write_bytes(_png_bytes((10, 20, 30)))
    (extrafanart_dir / "p1.png").write_bytes(_png_bytes((40, 50, 60), size=(800, 600)))
    srt_file = movie_dir / "SSIS-301.srt"
    srt_file.write_bytes(_srt_bytes("old-sub"))

    external_scan_service.scan_library(library.id)

    movie = Movie.get(Movie.movie_number == "SSIS-301")
    old_cover_id = movie.cover_image_id
    # 人工锁定 director_name，验证本地 NFO 刷新绝不覆盖 host:manual
    ownership_gateway.update_movie_host_manual([movie.id], {"director_name": "人工导演"})

    # 磁盘上更新 NFO、封面、剧照与字幕
    nfo_file.write_text(
        "<movie><num>SSIS-301</num><title>洗版新标题</title><plot>洗版新简介</plot>"
        "<studio>新片商</studio><director>NFO导演</director>"
        "<actor><name>新演员</name></actor><tag>新标签</tag></movie>",
        encoding="utf-8",
    )
    cover_file.write_bytes(_png_bytes((200, 30, 30)))
    (extrafanart_dir / "p2.png").write_bytes(_png_bytes((70, 80, 90), size=(800, 600)))
    srt_file.write_bytes(_srt_bytes("washed-new-sub"))
    (movie_dir / "SSIS-301.zh.srt").write_bytes(_srt_bytes("added-zh-sub"))

    root_scans_before = state["root_scan_calls"]
    state["scanned_dirs"] = []

    resp = client.post(f"/movies/{movie.movie_number}/metadata-refresh", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    detail = resp.json()

    # 未触发全库扫描，仅扫描了本片所在目录
    assert state["root_scan_calls"] == root_scans_before
    assert state["scanned_dirs"] == [str(movie_dir)]

    assert detail["title"] == "洗版新标题"
    assert detail["summary"] == "洗版新简介"
    assert detail["maker_name"] == "新片商"
    assert detail["director_name"] == "人工导演"
    assert [a["name"] for a in detail["actors"]] == ["新演员"]
    assert [t["name"] for t in detail["tags"]] == ["新标签"]
    refreshed_movie = Movie.get_by_id(movie.id)
    assert refreshed_movie.cover_image_id != old_cover_id
    assert len(detail["plot_images"]) == 2
    assert (asset_root / "movies").exists()

    subs = movie_subtitle_service.get_movie_subtitles(movie.movie_number).items
    assert [s.file_name for s in subs] == ["SSIS-301.srt", "SSIS-301.zh.srt"]
    assert b"washed-new-sub" in movie_subtitle_service.read_subtitle_content(movie.id, subs[0].subtitle_id).content


def test_metadata_refresh_without_nfo_and_without_online_plugins(
    client, auth_headers, fake_external_env, monkeypatch
):
    library, scan_root, _asset_root, _state = fake_external_env
    monkeypatch.setattr(MetadataSourceService, "enabled_plugin_sources", classmethod(lambda cls: ()))

    # 扫描库影片（无 NFO，但有新字幕）：不报 503，成功同步字幕
    scan_movie = Movie.create(movie_number="SSIS-401", title="扫描库无NFO")
    movie_dir = scan_root / "SSIS-401"
    movie_dir.mkdir(parents=True)
    (movie_dir / "SSIS-401.mp4").write_bytes(b"\x00" * 100)
    external_scan_service.scan_library(library.id)
    (movie_dir / "SSIS-401.srt").write_bytes(_srt_bytes("late-added"))

    resp_scan = client.post(
        f"/movies/{scan_movie.movie_number}/metadata-refresh", headers=auth_headers
    )
    assert resp_scan.status_code == 200, resp_scan.text
    subs = movie_subtitle_service.get_movie_subtitles(scan_movie.movie_number).items
    assert [s.file_name for s in subs] == ["SSIS-401.srt"]

    # 非扫描库影片且无在线插件：仍返回 503
    plain_movie = Movie.create(movie_number="SSIS-402", title="无扫描库")
    resp_plain = client.post(
        f"/movies/{plain_movie.movie_number}/metadata-refresh", headers=auth_headers
    )
    assert resp_plain.status_code == 503
    assert resp_plain.json()["error"]["code"] == "metadata_source_unavailable"


def test_subtitle_status_tri_state_filter_in_movies_and_smart_playlists(
    client, auth_headers, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings.media, "import_image_root_path", str(tmp_path / "assets"))
    with_sub = Movie.create(movie_number="SUB-001", title="有字幕")
    Movie.create(movie_number="SUB-002", title="无字幕")
    sub_res = movie_subtitle_service.import_subtitle_content(
        with_sub.movie_number, _srt_bytes("hello"), "SUB-001.srt"
    )
    assert sub_res.subtitle_id is not None

    # GET /movies 三态筛选
    all_resp = client.get("/movies?subtitle_status=all", headers=auth_headers)
    has_resp = client.get("/movies?subtitle_status=has_subtitle", headers=auth_headers)
    none_resp = client.get("/movies?subtitle_status=no_subtitle", headers=auth_headers)
    assert all_resp.status_code == 200
    assert {m["movie_number"] for m in all_resp.json()["items"]} == {"SUB-001", "SUB-002"}
    assert {m["movie_number"] for m in has_resp.json()["items"]} == {"SUB-001"}
    assert {m["movie_number"] for m in none_resp.json()["items"]} == {"SUB-002"}

    # 智能片单持久化 subtitle_status + 临时覆盖筛选
    smart_resp = client.post(
        "/playlists",
        headers=auth_headers,
        json={
            "name": "仅带外挂字幕",
            "kind": "smart",
            "filter": {"subtitle_status": "has_subtitle"},
        },
    )
    assert smart_resp.status_code == 201, smart_resp.text
    smart = smart_resp.json()
    assert smart["movie_count"] == 1
    assert smart["smart_filter"]["subtitle_status"] == "has_subtitle"

    smart_items = client.get(
        f"/playlists/{smart['id']}/movies", headers=auth_headers
    ).json()["items"]
    assert [item["movie_number"] for item in smart_items] == ["SUB-001"]

    override_items = client.get(
        f"/playlists/{smart['id']}/movies?subtitle_status=no_subtitle",
        headers=auth_headers,
    ).json()["items"]
    assert [item["movie_number"] for item in override_items] == ["SUB-002"]

    # 删掉字幕后筛选与智能片单计数立即更新
    del_resp = client.delete(
        f"/movies/{with_sub.movie_number}/subtitles/{sub_res.subtitle_id}",
        headers=auth_headers,
    )
    assert del_resp.status_code == 204
    assert client.get(
        "/movies?subtitle_status=has_subtitle", headers=auth_headers
    ).json()["items"] == []
    assert client.get(f"/playlists/{smart['id']}", headers=auth_headers).json()["movie_count"] == 0


def test_external_scan_phase4_removes_external_subtitles_when_all_videos_disappear(
    fake_external_env,
):
    library, scan_root, _asset_root, _state = fake_external_env
    movie_dir = scan_root / "SSIS-501"
    movie_dir.mkdir(parents=True)
    video_file = movie_dir / "SSIS-501.mp4"
    sub_file = movie_dir / "SSIS-501.srt"
    video_file.write_bytes(b"\x00" * 100)
    (movie_dir / "movie.nfo").write_text(
        "<movie><num>SSIS-501</num><title>Phase4清理测试</title></movie>",
        encoding="utf-8",
    )
    sub_file.write_bytes(_srt_bytes("ext-sub"))

    external_scan_service.scan_library(library.id)

    movie = Movie.get(Movie.movie_number == "SSIS-501")
    plugin_res = movie_subtitle_service.import_subtitle_content(
        movie.movie_number,
        _srt_bytes("plugin-sub"),
        "SSIS-501-plugin.srt",
        source_kind=Subtitle.SOURCE_KIND_PLUGIN,
    )
    assert plugin_res.subtitle_id is not None
    ext_row = Subtitle.get(
        (Subtitle.movie == movie)
        & (Subtitle.source_kind == Subtitle.SOURCE_KIND_EXTERNAL_SCAN)
    )
    ext_cached_path = Path(ext_row.file_path)
    assert ext_cached_path.is_file()

    # 从磁盘删除视频与字幕后再次扫描：Phase 4 标失效时同步清理外扫字幕，避免变成删不掉的僵尸字幕
    video_file.unlink()
    sub_file.unlink()
    external_scan_service.scan_library(library.id)

    remaining = movie_subtitle_service.get_movie_subtitles(movie.movie_number).items
    assert [item.file_name for item in remaining] == ["SSIS-501-plugin.srt"]
    assert not ext_cached_path.exists()


def test_metadata_refresh_does_not_return_false_200_when_single_dir_scan_unavailable(
    client, auth_headers, fake_external_env, monkeypatch
):
    library, scan_root, _asset_root, _state = fake_external_env
    monkeypatch.setattr(
        MetadataSourceService, "enabled_plugin_sources", classmethod(lambda cls: ())
    )

    movie_dir = scan_root / "SSIS-502"
    movie_dir.mkdir(parents=True)
    (movie_dir / "SSIS-502.mp4").write_bytes(b"\x00" * 100)
    (movie_dir / "movie.nfo").write_text(
        "<movie><num>SSIS-502</num><title>离线保护测试</title></movie>",
        encoding="utf-8",
    )
    external_scan_service.scan_library(library.id)

    # 1) 单目录扫描抛出 I/O 异常且无在线插件：不可假成功返回 200
    def _boom(self, *, media):
        raise OSError("disk offline")

    monkeypatch.setattr(_DiskFakeExternalStorage, "scan_external_media_directory", _boom)
    resp_err = client.post("/movies/SSIS-502/metadata-refresh", headers=auth_headers)
    assert resp_err.status_code == 503
    assert resp_err.json()["error"]["code"] == "metadata_source_unavailable"

    # 2) 旧版存储插件缺少单目录扫描方法且无在线插件：同样不可假成功返回 200
    monkeypatch.delattr(_DiskFakeExternalStorage, "scan_external_media_directory")
    resp_old = client.post("/movies/SSIS-502/metadata-refresh", headers=auth_headers)
    assert resp_old.status_code == 503
    assert resp_old.json()["error"]["code"] == "metadata_source_unavailable"


def test_metadata_refresh_nfo_unlock_bumps_revision_and_syncs_translation_owner(
    client, auth_headers, fake_external_env, monkeypatch
):
    from src.model import MovieTranslation

    library, scan_root, _asset_root, _state = fake_external_env
    monkeypatch.setattr(
        MetadataSourceService, "enabled_plugin_sources", classmethod(lambda cls: ())
    )

    movie_dir = scan_root / "SSIS-503"
    movie_dir.mkdir(parents=True)
    (movie_dir / "SSIS-503.mp4").write_bytes(b"\x00" * 100)
    nfo_file = movie_dir / "movie.nfo"
    nfo_file.write_text(
        "<movie><num>SSIS-503</num><title>初代NFO标题</title><plot>初代简介</plot></movie>",
        encoding="utf-8",
    )
    (movie_dir / "fanart.png").write_bytes(_png_bytes((15, 25, 35)))
    external_scan_service.scan_library(library.id)

    movie = Movie.get(Movie.movie_number == "SSIS-503")
    assert movie.field_owners.get("title") == ownership_gateway.NFO_FIELD_OWNER
    assert movie.field_owners.get("cover_image") == ownership_gateway.NFO_FIELD_OWNER

    # 构造一条已有翻译记录，随后用 lock_nfo_metadata=True 刷新新 NFO 原文：
    # 新写回的 field_owners 仍锁在 host:nfo，翻译同步不得将其误标为待翻。
    MovieTranslation.create(
        movie=movie,
        raw_title="初代NFO标题",
        raw_summary="初代简介",
        title_status="done",
        summary_status="done",
    )
    nfo_file.write_text(
        "<movie><num>SSIS-503</num><title>锁定态新标题</title><plot>锁定态新简介</plot></movie>",
        encoding="utf-8",
    )
    rev_before = movie.mutation_revision
    resp_locked = client.post("/movies/SSIS-503/metadata-refresh", headers=auth_headers)
    assert resp_locked.status_code == 200, resp_locked.text
    movie = Movie.get_by_id(movie.id)
    assert movie.title == "锁定态新标题"
    assert movie.mutation_revision == rev_before + 1
    assert MovieTranslation.get(MovieTranslation.movie == movie.id).title_status == "done"

    # 关闭 lock_nfo_metadata，并放一张独立 poster.png：刷新后应释放 host:nfo、递增 revision、持久化 poster
    updated_cfg = dict(library.scan_settings or {})
    updated_cfg["lock_nfo_metadata"] = False
    library.scan_settings = updated_cfg
    library.save(only=[MediaLibrary.scan_settings])
    (movie_dir / "poster.png").write_bytes(_png_bytes((90, 180, 90), size=(300, 450)))
    nfo_file.write_text(
        "<movie><num>SSIS-503</num><title>解锁态新标题</title><plot>解锁态新简介</plot></movie>",
        encoding="utf-8",
    )
    rev_before_unlock = movie.mutation_revision
    resp_unlocked = client.post("/movies/SSIS-503/metadata-refresh", headers=auth_headers)
    assert resp_unlocked.status_code == 200, resp_unlocked.text

    movie = Movie.get_by_id(movie.id)
    assert movie.title == "解锁态新标题"
    assert "title" not in (movie.field_owners or {})
    assert "cover_image" not in (movie.field_owners or {})
    assert movie.mutation_revision == rev_before_unlock + 1
    assert movie.thin_cover_image_id is not None
    assert movie.thin_cover_image_id != movie.cover_image_id
    # 解锁后内存 locked.field_owners 已实时清除 host:nfo，翻译原文变更会触发重标待翻
    assert MovieTranslation.get(MovieTranslation.movie == movie.id).title_status == "pending"
