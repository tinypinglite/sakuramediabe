from types import SimpleNamespace

import pytest
from starlette.responses import Response

from src.common.strm_signatures import sign_strm_actor, sign_strm_media
from src.config.config import settings
from src.model import Actor, Image, Media, Movie, StrmExportSettings, VideoItem
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    LocalFilePlaybackSource,
    PlaybackLanePolicy,
)
from src.service.playback.playback_slice_lane import reset_playback_registry


def _enable_strm(tmp_path) -> StrmExportSettings:
    return StrmExportSettings.create(
        id=1,
        enabled=True,
        export_root_path=str(tmp_path / "strm"),
        base_url="https://media.example.com",
        library_ids=[],
        export_extrafanart=False,
    )


@pytest.fixture()
def patch_provider(monkeypatch):
    def _patch(*, playback_deliveries=("proxy",), storage=None):
        bundle = SimpleNamespace(playback_deliveries=playback_deliveries)
        monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
        if storage is not None:
            monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: storage)

    return _patch


def test_strm_media_proxy_uses_empty_resource_path_proxy_and_header_fallbacks(
    client, make_library, patch_provider, tmp_path
):
    cfg = _enable_strm(tmp_path)
    library = make_library("Proxy Library")
    movie = Movie.create(movie_number="ABC-123", title="Sample")
    media = Media.create(movie=movie, library=library, file_name="ABC-123.mkv")

    seen = []

    class Storage:
        async def handle_playback(self, *, media, context):
            seen.append(
                {
                    "method": context.request.method,
                    "media_id": media.media_id,
                    "resource_path": context.resource_path,
                    "delivery": context.delivery,
                    "range": context.request.headers.get("range"),
                }
            )
            if context.request.headers.get("range") == "bytes=0-3":
                return Response(
                    content=b"data",
                    status_code=206,
                    media_type="application/octet-stream",
                    headers={"Content-Range": "bytes 0-3/10"},
                )
            if context.request.headers.get("range") == "bytes=999-1000":
                return Response(
                    content=b"",
                    status_code=416,
                    headers={"Content-Range": "bytes */10"},
                )
            body = b"" if context.request.method == "HEAD" else b"0123456789"
            return Response(
                content=body,
                status_code=200,
                media_type="application/octet-stream",
                headers={"Content-Length": "10"},
            )

    patch_provider(playback_deliveries=("redirect", "proxy"), storage=Storage())
    sig = sign_strm_media(cfg.signing_secret, media.id)
    url = f"/strm/media/{media.id}/{sig}/ABC-123.mkv"

    # GET 200：兜底 video/x-matroska、Content-Disposition、Accept-Ranges，无须 Bearer Token。
    get_res = client.get(url)
    assert get_res.status_code == 200
    assert get_res.content == b"0123456789"
    assert get_res.headers["content-type"].startswith("video/x-matroska")
    assert get_res.headers["content-disposition"] == 'inline; filename="ABC-123.mkv"'
    assert get_res.headers["accept-ranges"] == "bytes"

    # GET 206 Range
    range_res = client.get(url, headers={"Range": "bytes=0-3"})
    assert range_res.status_code == 206
    assert range_res.content == b"data"
    assert range_res.headers["content-type"].startswith("video/x-matroska")
    assert range_res.headers["accept-ranges"] == "bytes"

    # GET 416 不被兜底头误污染
    invalid_range = client.get(url, headers={"Range": "bytes=999-1000"})
    assert invalid_range.status_code == 416
    assert "content-disposition" not in invalid_range.headers

    # HEAD
    head_res = client.head(url)
    assert head_res.status_code == 200
    assert head_res.content == b""
    assert head_res.headers["content-type"].startswith("video/x-matroska")
    assert head_res.headers["content-length"] == "10"

    # 确认传给 provider 的全部调用都固定 resource_path="" 且 delivery="proxy"
    assert all(
        call["resource_path"] == "" and call["delivery"] == "proxy" and call["media_id"] == media.id
        for call in seen
    )

    # 非 ASCII 展示名在 Content-Disposition 中必须降级为纯 ASCII 安全名。
    non_ascii_res = client.get(f"/strm/media/{media.id}/{sig}/中文 测试.mkv")
    assert non_ascii_res.status_code == 200
    disposition = non_ascii_res.headers["content-disposition"]
    assert disposition.isascii()
    assert disposition.startswith('inline; filename="')
    assert disposition.endswith('.mkv"')


def test_strm_media_security_boundaries_and_secret_rotation(
    client, auth_headers, make_library, patch_provider, tmp_path
):
    cfg = _enable_strm(tmp_path)
    library = make_library("Security Library")
    ok_movie = Movie.create(movie_number="OK-001", title="OK")
    ok_media = Media.create(movie=ok_movie, library=library, file_name="OK-001.mp4")
    other_media = Media.create(movie=ok_movie, library=library, file_name="OK-001-b.mp4")
    invalid_media = Media.create(
        movie=ok_movie, library=library, file_name="OK-001-bad.mp4", valid=False
    )
    blacklisted_movie = Movie.create(
        movie_number="BLK-001", title="Blacklisted", is_blacklisted=True
    )
    blacklisted_media = Media.create(
        movie=blacklisted_movie, library=library, file_name="BLK-001.mp4"
    )
    video_item = VideoItem.create(title="Plain Video")
    video_media = Media.create(
        video_item=video_item, library=library, file_name="plain.mp4"
    )

    class Storage:
        async def handle_playback(self, *, media, context):
            return Response(content=b"ok", status_code=200, media_type="video/mp4")

    patch_provider(storage=Storage())
    ok_sig = sign_strm_media(cfg.signing_secret, ok_media.id)

    # 非法签名 & 跨 media_id 伪造签名 -> 403
    bad_sig_res = client.get(f"/strm/media/{ok_media.id}/deadbeef/OK-001.mp4")
    assert bad_sig_res.status_code == 403
    assert bad_sig_res.json()["error"]["code"] == "strm_signature_invalid"

    forged_res = client.get(f"/strm/media/{other_media.id}/{ok_sig}/OK-001-b.mp4")
    assert forged_res.status_code == 403
    assert forged_res.json()["error"]["code"] == "strm_signature_invalid"

    # 失效 / 屏蔽 / 非 JAV VideoItem / 不存在的 media -> 404 media_not_found
    for target_id in (invalid_media.id, blacklisted_media.id, video_media.id, 999999):
        sig = sign_strm_media(cfg.signing_secret, target_id)
        res = client.get(f"/strm/media/{target_id}/{sig}/video.mp4")
        assert res.status_code == 404, f"expected 404 for media {target_id}"
        assert res.json()["error"]["code"] == "media_not_found"

    # provider 不支持 proxy -> 422
    patch_provider(playback_deliveries=("redirect",), storage=Storage())
    unsupported = client.get(f"/strm/media/{ok_media.id}/{ok_sig}/OK-001.mp4")
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "provider_playback_delivery_unsupported"
    patch_provider(playback_deliveries=("proxy",), storage=Storage())

    # 密钥重置后旧签名立刻失效，新签名生效
    reset = client.post("/strm-export/secret/reset", headers=auth_headers)
    assert reset.status_code == 200
    assert client.get(f"/strm/media/{ok_media.id}/{ok_sig}/OK-001.mp4").status_code == 403

    new_secret = StrmExportSettings.get_by_id(1).signing_secret
    new_sig = sign_strm_media(new_secret, ok_media.id)
    assert client.get(f"/strm/media/{ok_media.id}/{new_sig}/OK-001.mp4").status_code == 200

    # 收窄 library_ids 后，范围外媒体库的旧签名立即被拒（404 media_not_found）
    other_library = make_library("Other Allowed Library")
    narrow = client.patch(
        "/strm-export",
        headers=auth_headers,
        json={"library_ids": [other_library.id]},
    )
    assert narrow.status_code == 200
    out_of_scope = client.get(f"/strm/media/{ok_media.id}/{new_sig}/OK-001.mp4")
    assert out_of_scope.status_code == 404
    assert out_of_scope.json()["error"]["code"] == "media_not_found"

    # 总开关关闭 -> 404 strm_export_disabled
    disable = client.patch("/strm-export", headers=auth_headers, json={"enabled": False})
    assert disable.status_code == 200
    disabled_res = client.get(f"/strm/media/{ok_media.id}/{new_sig}/OK-001.mp4")
    assert disabled_res.status_code == 404
    assert disabled_res.json()["error"]["code"] == "strm_export_disabled"


def test_strm_actor_avatar_canonical_override_head_and_errors(
    client, monkeypatch, tmp_path
):
    image_root = tmp_path / "assets"
    monkeypatch.setattr(settings.media, "import_image_root_path", str(image_root))
    cfg = _enable_strm(tmp_path)

    base_rel = "actors/base.jpg"
    override_rel = "actors/override.webp"
    (image_root / "actors").mkdir(parents=True, exist_ok=True)
    (image_root / base_rel).write_bytes(b"base-jpeg-bytes")
    (image_root / override_rel).write_bytes(b"override-webp-bytes")

    base_image = Image.create(origin=base_rel)
    override_image = Image.create(origin=override_rel)
    canonical = Actor.create(
        name="Canonical Actor",
        profile_image=base_image,
        profile_image_override=override_image,
    )
    tombstone = Actor.create(name="Merged Alias", merged_into=canonical)
    no_avatar = Actor.create(name="No Avatar")
    missing_file_image = Image.create(origin="actors/missing.png")
    missing_file_actor = Actor.create(name="Missing File", profile_image=missing_file_image)

    # 通过合并墓碑 actor_id 访问，沿 resolve_canonical 命中规范演员的 override 头像。
    tombstone_sig = sign_strm_actor(cfg.signing_secret, tombstone.id)
    get_res = client.get(f"/strm/actors/{tombstone.id}/{tombstone_sig}/avatar.webp")
    assert get_res.status_code == 200
    assert get_res.content == b"override-webp-bytes"
    assert get_res.headers["content-type"] == "image/webp"
    assert get_res.headers["content-length"] == str(len(b"override-webp-bytes"))
    assert get_res.headers["cache-control"] == "public, max-age=86400"

    # HEAD 返回空 body + 完整头
    head_res = client.head(f"/strm/actors/{tombstone.id}/{tombstone_sig}/avatar.webp")
    assert head_res.status_code == 200
    assert head_res.content == b""
    assert head_res.headers["content-type"] == "image/webp"
    assert head_res.headers["content-length"] == str(len(b"override-webp-bytes"))
    assert head_res.headers["cache-control"] == "public, max-age=86400"

    # 无头像 / 缺失文件 / 不存在演员 -> 404 actor_image_not_found
    for actor_id in (no_avatar.id, missing_file_actor.id, 999999):
        sig = sign_strm_actor(cfg.signing_secret, actor_id)
        res = client.get(f"/strm/actors/{actor_id}/{sig}/avatar.jpg")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "actor_image_not_found"

    # 非法签名 -> 403
    bad_sig = client.get(f"/strm/actors/{canonical.id}/bad-sig/avatar.webp")
    assert bad_sig.status_code == 403
    assert bad_sig.json()["error"]["code"] == "strm_signature_invalid"

    # 关闭总开关 -> 404 strm_export_disabled
    cfg.enabled = False
    cfg.save(only=[StrmExportSettings.enabled])
    disabled = client.get(f"/strm/actors/{tombstone.id}/{tombstone_sig}/avatar.webp")
    assert disabled.status_code == 404
    assert disabled.json()["error"]["code"] == "strm_export_disabled"


def test_strm_media_uses_open_playback_source_with_consistent_head_and_range(
    client, make_library, patch_provider, tmp_path
):
    reset_playback_registry()
    cfg = _enable_strm(tmp_path)
    library = make_library("Source Proxy Library")
    movie = Movie.create(movie_number="STRM-001", title="Sample")
    media = Media.create(movie=movie, library=library, file_name="STRM-001.mkv")
    sample_path = tmp_path / "STRM-001.mkv"
    sample_path.write_bytes(b"abcdefghij")

    class Storage:
        async def open_playback_source(self, *, media, context):
            return LocalFilePlaybackSource(
                identity=("strm-local", media.media_id),
                file_path=sample_path,
                file_size=10,
                content_type="application/octet-stream",
                policy=PlaybackLanePolicy(),
            )

        async def handle_playback(self, *, media, context):
            raise AssertionError("should not fall back when open_playback_source exists")

    patch_provider(playback_deliveries=("redirect", "proxy"), storage=Storage())
    sig = sign_strm_media(cfg.signing_secret, media.id)
    url = f"/strm/media/{media.id}/{sig}/STRM-001.mkv"

    head_res = client.head(url)
    assert head_res.status_code == 200
    assert head_res.headers["content-length"] == "10"
    assert head_res.headers["content-type"].startswith("video/x-matroska")
    assert head_res.headers["content-disposition"] == 'inline; filename="STRM-001.mkv"'

    range_res = client.get(url, headers={"Range": "bytes=3-6"})
    assert range_res.status_code == 206
    assert range_res.content == b"defg"
    assert range_res.headers["content-range"] == "bytes 3-6/10"
    reset_playback_registry()
