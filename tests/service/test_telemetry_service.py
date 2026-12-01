import json
import platform

import pytest

from src.config.config import Settings
from src.model import Media, MediaLibrary, Movie
from src.service.system import telemetry_service


def test_report_posts_valid_media_metrics_and_persists_instance_id(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.delenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, raising=False)
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")
    library = MediaLibrary.create(
        name="telemetry-library", provider_key="test", provider_config={}
    )
    valid_movie = Movie.create(movie_number="TELEMETRY-001", title="valid media")
    invalid_movie = Movie.create(movie_number="TELEMETRY-002", title="invalid media")
    Media.create(
        movie=valid_movie,
        library=library,
        file_name="valid.mp4",
        file_size_bytes=100,
        valid=True,
    )
    Media.create(
        movie=invalid_movie,
        library=library,
        file_name="invalid.mp4",
        file_size_bytes=200,
        valid=False,
    )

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

    expected_count = len(telemetry_service.TELEMETRY_ENDPOINTS)
    assert len(sent) == expected_count * 2
    first = sent[0]["json"]
    second = sent[expected_count]["json"]
    assert [entry["url"] for entry in sent[:expected_count]] == list(
        telemetry_service.TELEMETRY_ENDPOINTS
    )
    assert all(entry["timeout"] == 10.0 for entry in sent)
    assert first["schema_version"] == 2
    assert first["instance_id"] == second["instance_id"]
    assert first["platform"] == platform.system().lower()
    assert first["cpu_architecture"] == platform.machine()
    assert first["managed_media_file_count"] == 1
    assert first["managed_media_total_bytes"] == 100
    assert isinstance(first["plugins"], list)
    assert json.loads((tmp_path / "telemetry.json").read_text(encoding="utf-8")) == {
        "instance_id": first["instance_id"]
    }


def test_build_payload_reports_zero_metrics_for_empty_library(
    test_db, tmp_path, monkeypatch
):
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")

    payload = telemetry_service._build_payload()

    assert payload["managed_media_file_count"] == 0
    assert payload["managed_media_total_bytes"] == 0


def test_disabled_report_does_not_send_or_create_instance_id(tmp_path, monkeypatch):
    monkeypatch.setenv(telemetry_service.TELEMETRY_ENABLED_ENV_KEY, " false ")
    monkeypatch.setitem(Settings.model_config, "toml_file", tmp_path / "config.toml")
    monkeypatch.setattr(
        "src.service.system.telemetry_service.httpx.post",
        lambda *args, **kwargs: pytest.fail("disabled telemetry must not post"),
    )

    telemetry_service.report()

    assert not (tmp_path / "telemetry.json").exists()
