import pytest

from src.common.errors import ApiError
from src.common.strm_signatures import (
    build_strm_actor_url,
    build_strm_media_url,
    sign_strm_actor,
    sign_strm_media,
    validate_strm_display_name,
    verify_strm_actor_signature,
    verify_strm_media_signature,
)


def test_strm_media_signature_sign_verify_and_isolation():
    secret = "strm-secret-alpha"
    signature = sign_strm_media(secret, 42)
    assert len(signature) == 64

    verify_strm_media_signature(secret, 42, signature)

    # 不同 media_id、不同密钥、空签名、跨资源类型签名均必须拒绝。
    for bad_secret, bad_id, bad_sig in (
        (secret, 43, signature),
        ("other-secret", 42, signature),
        (secret, 42, ""),
        ("", 42, signature),
        (secret, 42, sign_strm_actor(secret, 42)),
    ):
        with pytest.raises(ApiError) as exc_info:
            verify_strm_media_signature(bad_secret, bad_id, bad_sig)
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "strm_signature_invalid"


def test_strm_actor_signature_sign_verify_and_isolation():
    secret = "strm-secret-beta"
    signature = sign_strm_actor(secret, 7)
    assert len(signature) == 64

    verify_strm_actor_signature(secret, 7, signature)

    for bad_secret, bad_id, bad_sig in (
        (secret, 8, signature),
        ("other-secret", 7, signature),
        (secret, 7, ""),
        (secret, 7, sign_strm_media(secret, 7)),
    ):
        with pytest.raises(ApiError) as exc_info:
            verify_strm_actor_signature(bad_secret, bad_id, bad_sig)
        assert exc_info.value.status_code == 403
        assert exc_info.value.code == "strm_signature_invalid"


def test_build_strm_urls_and_display_name_validation():
    secret = "strm-secret-url"
    media_url = build_strm_media_url(
        "https://media.example.com/sub///",
        secret,
        1024,
        "ABC-123.mkv",
    )
    assert media_url == (
        f"https://media.example.com/sub/strm/media/1024/"
        f"{sign_strm_media(secret, 1024)}/ABC-123.mkv"
    )
    assert "?" not in media_url

    actor_url = build_strm_actor_url(
        "https://media.example.com/",
        secret,
        99,
        "avatar.webp",
    )
    assert actor_url == (
        f"https://media.example.com/strm/actors/99/"
        f"{sign_strm_actor(secret, 99)}/avatar.webp"
    )

    for invalid_name in ("", "   ", ".", "..", "a/b.mp4", "a\\b.mp4", "bad\x00.mp4", "bad\n.mp4"):
        with pytest.raises(ApiError) as exc_info:
            validate_strm_display_name(invalid_name)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "file_path_invalid"
