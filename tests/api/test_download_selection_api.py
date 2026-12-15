from datetime import datetime

from src.model import (
    DownloadResourceBlacklist,
    DownloadSelectionPolicy,
    DownloadSubmissionRecord,
)
from src.schema.transfers.downloads import DownloadCandidateResource
from src.service.transfers.downloads import search_service
from src.service.transfers.downloads.search_service import DownloadCandidateSearchResult


def _candidate(title: str = "ABC-001 1080p", *, size_gib: int = 5):
    return DownloadCandidateResource(
        source_uri=f"magnet:?xt={title}",
        indexer_name="indexer-a",
        indexer_kind="pt",
        resolved_client_id=1,
        resolved_client_name="client-a",
        download_clients=[],
        movie_number="ABC-001",
        title=title,
        release_title=title,
        description="",
        published_at=datetime(2026, 10, 29, 12, 0, 0),
        size_bytes=size_gib * 1024**3,
        seeders=10,
    )


def test_download_selection_policy_get_update_conflict_and_validation(client, auth_headers):
    initial = client.get("/download-selection-policy", headers=auth_headers)
    assert initial.status_code == 200
    assert initial.json()["version"] == 1
    assert initial.json()["rules"]["ranking"] == ["size_desc"]

    updated = client.put(
        "/download-selection-policy",
        headers=auth_headers,
        json={
            "expected_version": 1,
            "rules": {
                "required_groups": [{"label": "quality", "terms": ["1080p", "2160p"]}],
                "excluded_terms": ["sample"],
                "ranking": ["seeders_desc", "size_desc"],
            },
        },
    )
    assert updated.status_code == 200 and updated.json()["version"] == 2
    assert updated.json()["rules"]["excluded_terms"] == ["sample"]
    assert DownloadSelectionPolicy.get_by_id(1).version == 2

    conflict = client.put(
        "/download-selection-policy",
        headers=auth_headers,
        json={"expected_version": 1, "rules": {"ranking": ["size_desc"]}},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "download_selection_policy_version_conflict"

    unknown_indexer = client.put(
        "/download-selection-policy",
        headers=auth_headers,
        json={"expected_version": 2, "rules": {"indexer_names": ["missing-indexer"]}},
    )
    assert unknown_indexer.status_code == 422
    assert unknown_indexer.json()["error"]["code"] == "invalid_download_selection_indexers"


def test_download_selection_preview_uses_draft_without_persisting(
    client, auth_headers, monkeypatch
):
    candidates = [_candidate("ABC-001 1080p"), _candidate("ABC-001 1080p sample")]
    monkeypatch.setattr(
        search_service,
        "search_candidates_with_stats",
        lambda **_kwargs: DownloadCandidateSearchResult(
            candidates=candidates, raw_candidate_count=2, system_candidate_count=2
        ),
    )

    response = client.post(
        "/download-selection-policy/preview",
        headers=auth_headers,
        json={
            "movie_number": "ABC-001",
            "rules": {
                "required_groups": [{"label": "quality", "terms": ["1080p"]}],
                "excluded_terms": ["sample"],
            },
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["draft"] is True and body["policy_version"] is None
    assert (body["raw_candidate_count"], body["eligible_candidate_count"], body["policy_filtered_count"]) == (2, 1, 1)
    assert body["rejection_counts"] == {"excluded_term": 1}
    assert body["selected_source_uri"] == candidates[0].source_uri
    assert body["candidates"][0]["selection_evaluation"]["within_attempt_limit"] is True
    assert DownloadSelectionPolicy.select().count() == 0


def test_manual_candidate_search_is_annotated_but_not_blocked(
    client, auth_headers, monkeypatch
):
    client.get("/download-selection-policy", headers=auth_headers)
    client.put(
        "/download-selection-policy",
        headers=auth_headers,
        json={"expected_version": 1, "rules": {"excluded_terms": ["sample"]}},
    )
    monkeypatch.setattr(
        search_service, "search_candidates", lambda **_kwargs: [_candidate("ABC-001 sample")]
    )

    response = client.get(
        "/download-candidates", params={"movie_number": "ABC-001"}, headers=auth_headers
    )
    assert response.status_code == 200
    evaluation = response.json()[0]["selection_evaluation"]
    assert evaluation["eligible"] is False
    assert evaluation["rejection_reasons"][0]["code"] == "excluded_term"


def test_download_resource_blacklist_is_read_only_and_joined_to_latest_submission(
    client, auth_headers
):
    record = DownloadSubmissionRecord.create(
        client_id=9,
        movie_number="ABC-001",
        indexer_name="indexer-a",
        title="ABC-001 1080p",
        source_uri="magnet:?xt=abc",
        info_hash="a" * 40,
        source_kind="magnet",
        resource_key=f"bt:{'a' * 40}",
    )
    DownloadResourceBlacklist.create(
        resource_key=record.resource_key, info_hash=record.info_hash
    )
    ed2k_key = "ed2k:0123456789abcdef0123456789abcdef:2048"
    DownloadSubmissionRecord.create(
        client_id=9,
        movie_number="ABC-002",
        indexer_name="ltxlib",
        title="ABC-002-LTX",
        source_uri="ed2k://|file|ABC-002.mp4|2048|0123456789abcdef0123456789abcdef|/",
        info_hash="",
        source_kind="ed2k",
        resource_key=ed2k_key,
    )
    DownloadResourceBlacklist.create(resource_key=ed2k_key, info_hash=None)
    # 兼容老提交记录无 resource_key 且与黑名单 info_hash 大小写不同的历史数据。
    legacy_hash = "b" * 40
    DownloadSubmissionRecord.create(
        client_id=9,
        movie_number="ABC-003",
        indexer_name="legacy",
        title="ABC-003-LEGACY",
        source_uri=f"magnet:?xt=urn:btih:{legacy_hash}",
        info_hash=legacy_hash,
        source_kind="magnet",
        resource_key=None,
    )
    DownloadResourceBlacklist.create(
        resource_key=f"bt:{legacy_hash}", info_hash=legacy_hash.upper()
    )

    response = client.get("/download-resource-blacklist", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    by_key = {item["resource_key"]: item for item in body["items"]}
    assert by_key[record.resource_key]["info_hash"] == record.info_hash
    assert by_key[record.resource_key]["latest_submission"]["movie_number"] == "ABC-001"
    assert by_key[record.resource_key]["latest_submission"]["task_id"] is None
    assert by_key[ed2k_key]["info_hash"] is None
    assert by_key[ed2k_key]["latest_submission"]["movie_number"] == "ABC-002"
    assert by_key[f"bt:{legacy_hash}"]["latest_submission"]["movie_number"] == "ABC-003"
    assert client.delete("/download-resource-blacklist", headers=auth_headers).status_code == 405
