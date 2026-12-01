from io import BytesIO

import pytest
from PIL import Image as PillowImage

from src.service.catalog.movie_image_service import (
    ImageDownloadError,
    MovieImageService,
)

GFRIENDS_PATH = "Content/z-DMM(%E9%AA%91)/AI-Fix-%E7%AD%A7%E3%82%B8%E3%83%A5%E3%83%B3.jpg"


class _Response:
    def __init__(self, content: bytes, status_code: int = 200) -> None:
        self.content = content
        self.status_code = status_code


class _Client:
    def __init__(self, responses: list[_Response]) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []

    def request(self, method: str, url: str) -> _Response:
        assert method == "GET"
        self.urls.append(url)
        return self.responses.pop(0)


def _png_bytes() -> bytes:
    output = BytesIO()
    PillowImage.new("RGB", (2, 2), (255, 0, 0)).save(output, format="PNG")
    return output.getvalue()


def _service(client: _Client, monkeypatch, retries: int = 1) -> MovieImageService:
    service = MovieImageService()
    service.http_client = client
    monkeypatch.setattr(MovieImageService, "IMAGE_DOWNLOAD_MAX_RETRIES", retries)
    monkeypatch.setattr(
        "src.service.catalog.movie_image_service.time.sleep", lambda _: None
    )
    return service


def test_download_image_rejects_invalid_bytes_without_writing(tmp_path, monkeypatch):
    service = _service(_Client([_Response(b"not-an-image")]), monkeypatch)
    target = tmp_path / "image.jpg"

    with pytest.raises(ImageDownloadError, match="invalid_image"):
        service._download_image("https://example.com/image.jpg", target)

    assert not target.exists()


@pytest.mark.parametrize(
    ("image_url", "expected_second_url", "retries", "fallback_status"),
    [
        (
            f"https://cdn.jsdelivr.net/gh/xinxin8816/gfriends/{GFRIENDS_PATH}?t=1607433759",
            f"https://raw.githubusercontent.com/xinxin8816/gfriends/HEAD/{GFRIENDS_PATH}?t=1607433759",
            1,
            200,
        ),
        (
            f"https://cdn.jsdelivr.net/gh/xinxin8816/gfriends@master/{GFRIENDS_PATH}",
            f"https://raw.githubusercontent.com/xinxin8816/gfriends/master/{GFRIENDS_PATH}",
            1,
            200,
        ),
        (
            f"https://cdn.jsdelivr.net/gh/xinxin8816/gfriends/{GFRIENDS_PATH}?t=1607433759",
            f"https://raw.githubusercontent.com/xinxin8816/gfriends/HEAD/{GFRIENDS_PATH}?t=1607433759",
            3,
            403,
        ),
        (
            "https://example.com/image.jpg",
            "https://example.com/image.jpg",
            2,
            200,
        ),
    ],
)
def test_download_image_403_jsdelivr_fallback_and_retry(
    tmp_path, monkeypatch, image_url, expected_second_url, retries, fallback_status
):
    valid = _png_bytes()
    second_response = (
        _Response(valid) if fallback_status == 200 else _Response(b"", status_code=403)
    )
    client = _Client([_Response(b"", status_code=403), second_response])
    service = _service(client, monkeypatch, retries=retries)
    target = tmp_path / "image.jpg"

    if fallback_status == 403:
        with pytest.raises(
            ImageDownloadError, match="fallback_unexpected_status_code:403"
        ):
            service._download_image(image_url, target)
        assert not target.exists()
    else:
        service._download_image(image_url, target)
        assert target.read_bytes() == valid

    assert client.urls == [image_url, expected_second_url]


def test_download_image_existing_file_validation(tmp_path, monkeypatch):
    valid = _png_bytes()
    target = tmp_path / "image.jpg"

    target.write_bytes(valid)
    keep_client = _Client([])
    _service(keep_client, monkeypatch)._download_image(
        "https://example.com/image.jpg", target
    )
    assert keep_client.urls == []
    assert target.read_bytes() == valid

    target.write_bytes(b"not-an-image")
    retry_client = _Client([_Response(valid)])
    _service(retry_client, monkeypatch)._download_image(
        "https://example.com/image.jpg", target
    )
    assert retry_client.urls == ["https://example.com/image.jpg"]
    assert target.read_bytes() == valid
