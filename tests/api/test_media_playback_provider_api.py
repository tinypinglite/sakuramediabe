from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.responses import PlainTextResponse

from src.common import build_signed_merged_media_url
from src.model import Media, Movie
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_REGISTRY,
    HttpUrlPlaybackSource,
    LocalFilePlaybackSource,
    PlaybackLanePolicy,
    ProviderOperationError,
)
from src.service.playback.playback_slice_lane import reset_playback_registry


def _media(make_library, test_name: str):
    library = make_library(f"{test_name}-library")
    movie = Movie.create(movie_number=f"{test_name}-001", title=test_name)
    return Media.create(movie=movie, library=library, file_name="media.mp4")


@pytest.fixture()
def patch_provider(monkeypatch):
    def _patch(
        *,
        playback_deliveries=("redirect", "proxy"),
        merged_playback_format=None,
        storage=None,
        storage_factory=None,
    ):
        bundle = SimpleNamespace(
            playback_deliveries=playback_deliveries,
            merged_playback_format=merged_playback_format,
        )
        monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "require", lambda _key: bundle)
        if storage_factory is not None:
            monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", storage_factory)
        elif storage is not None:
            monkeypatch.setattr(MEDIA_PROVIDER_REGISTRY, "storage_for", lambda _handle: storage)

    return _patch


@pytest.mark.parametrize(
    ("playback_deliveries", "expected_delivery"),
    (
        (("proxy", "redirect"), "proxy"),
        (("redirect", "proxy"), "redirect"),
        (("proxy",), "proxy"),
    ),
)
def test_media_playback_gateway_uses_provider_default_delivery(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
    playback_deliveries,
    expected_delivery,
):
    media = _media(make_library, "gateway")
    seen = {}

    class Storage:
        async def handle_playback(self, *, media, context):
            seen["media_id"] = media.media_id
            seen["resource_path"] = context.resource_path
            seen["delivery"] = context.delivery
            seen["child_url"] = context.url_for("hls/next.ts")
            return PlainTextResponse("provider response")

    patch_provider(playback_deliveries=playback_deliveries, storage=Storage())
    response = client.get(
        build_signed_media_url(media.id, "hls/segment.ts").replace("&delivery=proxy", "")
    )

    assert response.status_code == 200
    assert response.text == "provider response"
    assert seen == {
        "media_id": media.id,
        "resource_path": "hls/segment.ts",
        "delivery": expected_delivery,
        "child_url": build_signed_media_url(
            media.id, "hls/next.ts", delivery=expected_delivery
        ),
    }


@pytest.mark.parametrize("delivery", ("redirect", "proxy"))
def test_media_playback_gateway_records_attempt_and_exposes_attempt_id(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
    auth_headers,
    delivery,
):
    media = _media(make_library, "gateway-mode")
    seen = {}

    class Storage:
        async def handle_playback(self, *, media, context):
            seen["attempt_id"] = context.request.query_params.get("playback_attempt_id")
            seen["delivery"] = context.delivery
            return PlainTextResponse(context.delivery)

    patch_provider(storage=Storage())
    attempt_id = uuid4().hex

    response = client.get(
        f"{build_signed_media_url(media.id, delivery=delivery)}&playback_attempt_id={attempt_id}"
    )

    assert response.status_code == 200
    assert seen == {"attempt_id": attempt_id, "delivery": delivery}

    mode_response = client.get(
        f"/media/playback-attempts/{attempt_id}",
        headers=auth_headers,
    )
    assert mode_response.status_code == 200
    assert mode_response.json() == {"mode": "direct" if delivery == "redirect" else "proxy"}

    unknown_response = client.get(
        f"/media/playback-attempts/{uuid4().hex}",
        headers=auth_headers,
    )
    assert unknown_response.status_code == 200
    assert unknown_response.json() == {"mode": None}


@pytest.mark.parametrize(
    ("code", "retryable", "expected_status"),
    (
        ("source_not_found", False, 404),
        ("unsupported", False, 422),
        ("unavailable", True, 503),
    ),
)
def test_media_playback_gateway_maps_provider_error_without_changing_delivery(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
    code,
    retryable,
    expected_status,
):
    media = _media(make_library, "gateway-error")
    deliveries = []

    class Storage:
        async def handle_playback(self, *, media, context):
            deliveries.append(context.delivery)
            raise ProviderOperationError(
                provider_key="demo",
                operation="playback",
                code=code,
                safe_message="provider error",
                retryable=retryable,
            )

    patch_provider(storage=Storage())
    response = client.get(
        f"{build_signed_media_url(media.id, delivery='redirect')}&playback_attempt_id={uuid4().hex}"
    )

    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == f"provider_{code}"
    assert deliveries == ["redirect"]


def test_media_playback_gateway_rejects_unsupported_and_auto_delivery(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
):
    media = _media(make_library, "gateway-delivery")
    patch_provider(
        playback_deliveries=("proxy",),
        storage_factory=lambda _handle: (_ for _ in ()).throw(
            AssertionError("storage must not be built")
        ),
    )

    unsupported = client.get(build_signed_media_url(media.id, delivery="redirect"))
    assert unsupported.status_code == 422
    assert unsupported.json()["error"]["code"] == "provider_playback_delivery_unsupported"

    auto_url = build_signed_media_url(media.id).replace("delivery=proxy", "delivery=auto")
    assert client.get(auto_url).status_code == 422


def test_merged_media_playback_gateway_uses_ordered_group_and_proxy(
    client,
    make_library,
    patch_provider,
):
    first = _media(make_library, "merged-gateway")
    second = Media.create(movie=first.movie, library=first.library, file_name="media-cd2.mp4")
    seen = {}

    class Storage:
        async def handle_merged_playback(self, *, medias, context):
            seen["media_ids"] = [media.media_id for media in medias]
            seen["resource_path"] = context.resource_path
            seen["delivery"] = context.delivery
            seen["child_url"] = context.url_for("next.ts")
            return PlainTextResponse("merged provider response")

    patch_provider(
        playback_deliveries=("proxy",),
        merged_playback_format="mp4",
        storage=Storage(),
    )

    response = client.get(build_signed_merged_media_url((first.id, second.id), "stream.mp4"))

    assert response.status_code == 200
    assert response.text == "merged provider response"
    assert seen["media_ids"] == [first.id, second.id]
    assert seen["resource_path"] == "stream.mp4"
    assert seen["delivery"] == "proxy"
    assert f"media_ids={first.id},{second.id}" in seen["child_url"]


def test_merged_media_playback_gateway_rejects_cross_library_group(
    client,
    make_library,
):
    first = _media(make_library, "merged-cross-library")
    other_library = make_library("other-library")
    second = Media.create(movie=first.movie, library=other_library, file_name="media-cd2.mp4")

    response = client.get(build_signed_merged_media_url((first.id, second.id), "stream.mp4"))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "merged_playback_cross_library"


def test_media_playback_gateway_routes_proxy_to_open_playback_source_and_keeps_redirect(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
    tmp_path,
):
    reset_playback_registry()
    media = _media(make_library, "gateway-source")
    sample_path = tmp_path / "media.mkv"
    sample_path.write_bytes(b"0123456789abcdef")
    media.file_name = "media.mkv"
    media.save(only=[Media.file_name])
    calls = []

    class Storage:
        async def open_playback_source(self, *, media, context):
            calls.append(("source", context.delivery, context.request.method))
            return LocalFilePlaybackSource(
                identity=("test-local", media.media_id),
                file_path=sample_path,
                file_size=16,
                content_type="video/x-matroska",
                policy=PlaybackLanePolicy(),
            )

        async def handle_playback(self, *, media, context):
            calls.append(("legacy", context.delivery, context.request.method))
            return PlainTextResponse("redirected")

    patch_provider(playback_deliveries=("redirect", "proxy"), storage=Storage())
    proxy_url = build_signed_media_url(media.id, delivery="proxy")
    head_res = client.head(proxy_url)
    assert head_res.status_code == 200
    assert head_res.headers["content-length"] == "16"
    assert head_res.headers["accept-ranges"] == "bytes"

    range_res = client.get(proxy_url, headers={"Range": "bytes=2-7"})
    assert range_res.status_code == 206
    assert range_res.content == b"234567"
    assert range_res.headers["content-range"] == "bytes 2-7/16"

    bad_range_res = client.get(proxy_url, headers={"Range": "bytes=99-100"})
    assert bad_range_res.status_code == 416

    redirect_res = client.get(build_signed_media_url(media.id, delivery="redirect"))
    assert redirect_res.status_code == 200
    assert redirect_res.text == "redirected"
    assert calls == [
        ("source", "proxy", "HEAD"),
        ("source", "proxy", "GET"),
        ("source", "proxy", "GET"),
        ("legacy", "redirect", "GET"),
    ]
    reset_playback_registry()


def test_media_playback_gateway_surfaces_source_auth_error_before_headers_for_known_size_mkv(
    client,
    make_library,
    build_signed_media_url,
    patch_provider,
):
    reset_playback_registry()
    media = _media(make_library, "gateway-source-auth")
    media.file_name = "media.mkv"
    media.file_size_bytes = 1024
    media.save(only=[Media.file_name, Media.file_size_bytes])

    class Storage:
        async def open_playback_source(self, *, media, context):
            async def resolve_url(_force: bool):
                raise ProviderOperationError(
                    provider_key="demo",
                    operation="playback",
                    code="authentication_failed",
                    safe_message="expired",
                    retryable=False,
                )

            return HttpUrlPlaybackSource(
                identity=("test-auth", media.media_id),
                file_size=1024,
                content_type=None,
                policy=PlaybackLanePolicy(),
                resolve_url=resolve_url,
            )

        async def handle_playback(self, *, media, context):
            raise AssertionError("must not fall back to handle_playback")

    patch_provider(playback_deliveries=("proxy",), storage=Storage())
    proxy_url = build_signed_media_url(media.id, delivery="proxy")

    get_res = client.get(proxy_url)
    assert get_res.status_code == 401
    assert get_res.json()["error"]["code"] == "provider_authentication_failed"

    head_res = client.head(proxy_url)
    assert head_res.status_code == 401
    reset_playback_registry()
