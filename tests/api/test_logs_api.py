import io
import zipfile
from datetime import timedelta

import pytest

from src.common.runtime_time import runtime_now
from src.service.system import log_export_service


def _write_recent_logs(tmp_path):
    now = runtime_now().replace(tzinfo=None)
    recent = f"{now:%Y-%m-%d %H:%M:%S}.000 | INFO | recent"
    old = f"{now - timedelta(days=2):%Y-%m-%d %H:%M:%S}.000 | INFO | old"
    (tmp_path / "app.log").write_text(f"{recent} token=secret\n{old}\n", encoding="utf-8")
    (tmp_path / "app.log.1").write_text(
        f"{now - timedelta(hours=1):%Y-%m-%d %H:%M:%S}.000 | WARNING | rotated\n",
        encoding="utf-8",
    )


def test_log_archive_requires_authentication(client):
    response = client.get("/system/logs/archive")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_log_archive_returns_zip_and_toggles_redaction(
    client, auth_headers, tmp_path, monkeypatch
):
    monkeypatch.setattr(log_export_service, "LOG_DIR", tmp_path)
    _write_recent_logs(tmp_path)

    redacted = client.get(
        "/system/logs/archive",
        params={"range": "24h", "redact_sensitive": "true"},
        headers=auth_headers,
    )
    assert redacted.status_code == 200
    assert redacted.headers["content-type"] == "application/zip"
    assert redacted.headers["cache-control"] == "no-store"
    assert "sakuramedia-logs-24h-" in redacted.headers["content-disposition"]
    assert redacted.headers["content-length"] == str(len(redacted.content))
    with zipfile.ZipFile(io.BytesIO(redacted.content)) as archive:
        app_log = archive.read("app.log").decode("utf-8")
        assert archive.namelist() == ["app.log"]
        assert "rotated" in app_log and "recent" in app_log and "old" not in app_log
        assert "secret" not in app_log and "[REDACTED]" in app_log

    raw = client.get(
        "/system/logs/archive",
        params={"range": "24h", "redact_sensitive": "false"},
        headers=auth_headers,
    )
    assert raw.status_code == 200
    with zipfile.ZipFile(io.BytesIO(raw.content)) as archive:
        assert "token=secret" in archive.read("app.log").decode("utf-8")


@pytest.mark.parametrize(
    ("scenario", "expected_status", "expected_code"),
    [
        ("empty", 404, "log_entries_not_found"),
        ("missing_dir", 404, "logs_unavailable"),
        ("too_large", 413, "log_export_too_large"),
    ],
)
def test_log_archive_error_responses(
    client, auth_headers, tmp_path, monkeypatch, scenario, expected_status, expected_code
):
    if scenario == "missing_dir":
        monkeypatch.setattr(log_export_service, "LOG_DIR", tmp_path / "missing")
    else:
        monkeypatch.setattr(log_export_service, "LOG_DIR", tmp_path)
        if scenario == "empty":
            (tmp_path / "app.log").write_text("", encoding="utf-8")
        else:
            monkeypatch.setattr(log_export_service, "MAX_FILTERED_CONTENT_BYTES", 1)
            _write_recent_logs(tmp_path)

    response = client.get(
        "/system/logs/archive",
        headers={**auth_headers, "Accept-Language": "en"},
    )
    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == expected_code
    if scenario == "empty":
        assert (
            response.json()["error"]["message"]
            == "No logs are available in the selected time range"
        )
