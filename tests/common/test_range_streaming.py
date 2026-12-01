from itertools import islice

from src.api.routers._range_streaming import _send_bytes_range_requests


def test_range_stream_stops_when_file_is_empty(tmp_path) -> None:
    empty_file = tmp_path / "media.mp4"
    empty_file.write_bytes(b"")

    assert list(islice(_send_bytes_range_requests(str(empty_file), 0, 1), 2)) == []
