from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.api.exception.errors import ApiError
from src.model import (
    BackgroundTaskRun,
    DownloadClient,
    DownloadSelectionPolicy,
    DownloadTask,
    Media,
    MediaLibrary,
    Movie,
)
from src.schema.transfers.download_selection import (
    DownloadSelectionKeywordGroup,
    DownloadSelectionRules,
)
from src.service.transfers.downloads import auto_download_service
from src.service.transfers.downloads.auto_download_service import MIN_SIZE_BYTES
from src.service.transfers.downloads.search_service import (
    DownloadCandidateSearchResult,
)


def _candidate(
    *,
    title: str,
    source_uri: str,
    source_kind: str | None = None,
    has_compatible_client: bool = True,
    client_ids: tuple[int, ...] = (1,),
    size_bytes: int = MIN_SIZE_BYTES,
    release_title: str | None = None,
    description: str = "",
):
    return SimpleNamespace(
        source_uri=source_uri,
        source_kind=source_kind,
        has_compatible_client=has_compatible_client,
        resolved_client_id=client_ids[0],
        download_clients=[
            SimpleNamespace(id=client_id, name=f"client-{client_id}")
            for client_id in client_ids
        ],
        indexer_name="indexer",
        indexer_kind="pt",
        release_title=release_title if release_title is not None else title,
        description=description,
        published_at=None,
        title=title,
        size_bytes=size_bytes,
        seeders=10,
    )


def _search_result(candidates) -> DownloadCandidateSearchResult:
    return DownloadCandidateSearchResult(
        candidates=candidates,
        raw_candidate_count=len(candidates),
        system_candidate_count=len(candidates),
    )


def _run_for_movie(
    *,
    candidates,
    submit_fn,
    movie_number: str = "ABC-001",
    media_replacement_pending: bool = False,
    policy_rules: DownloadSelectionRules | None = None,
):
    movie = Movie.create(
        movie_number=movie_number,
        title=movie_number,
        is_subscribed=True,
        media_replacement_pending=media_replacement_pending,
    )
    if policy_rules is not None:
        DownloadSelectionPolicy.create(
            id=1, version=2, rules=policy_rules.model_dump(mode="json")
        )
    summary = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=lambda **_kwargs: _search_result(candidates),
        create_request_fn=submit_fn,
    )
    return movie, summary


def test_auto_download_records_submit_failure_once(test_db):
    submit = Mock(side_effect=ApiError(500, "provider_submit_failed", "submit exploded"))
    _, summary = _run_for_movie(
        candidates=[_candidate(title="submit", source_uri="magnet:?xt=submit")],
        submit_fn=submit,
    )

    assert summary["failed_movies"] == 1
    assert len(summary["failed_items"]) == 1
    assert summary["failed_items"][0]["stage"] == "submit"


@pytest.mark.parametrize(
    ("code", "expected_clients"),
    [
        ("provider_source_blacklisted", [1, 2, 3]),
        ("download_source_blacklisted", [1, 3]),
    ],
)
def test_auto_download_blacklist_behavior_across_clients_and_candidates(
    test_db, code, expected_clients
):
    # 全局拉黑跳过同候选的其余客户端，客户端级拒绝则会继续轮转该候选的其余绑定客户端。
    side_effects = [ApiError(422, code, "rejected")]
    if code == "provider_source_blacklisted":
        side_effects.append(ApiError(422, code, "rejected"))
    side_effects.append(SimpleNamespace(created=True))
    submit = Mock(side_effect=side_effects)

    _, summary = _run_for_movie(
        candidates=[
            _candidate(title="first", source_uri="magnet:?xt=first", client_ids=(1, 2)),
            _candidate(title="second", source_uri="magnet:?xt=second", client_ids=(3,)),
        ],
        submit_fn=submit,
    )

    assert summary["failed_items"] == []
    assert summary["submitted_movies"] == 1
    assert [call.args[0].client_id for call in submit.call_args_list] == expected_clients
    assert submit.call_args_list[-1].args[0].candidate.source_uri == "magnet:?xt=second"


def test_auto_download_rolls_over_client_until_accepted_and_preserves_metadata(test_db):
    candidate = _candidate(
        title="ABC-001 1080p 中文字幕",
        release_title="ABC-001 1080p",
        description="中文字幕",
        source_uri="magnet:?xt=first",
        client_ids=(1, 2, 3),
    )
    submit = Mock(
        side_effect=[
            ApiError(503, "provider_unavailable", "A unavailable"),
            SimpleNamespace(created=True),
        ]
    )

    _, summary = _run_for_movie(candidates=[candidate], submit_fn=submit)

    assert summary["submitted_movies"] == 1
    assert [call.args[0].client_id for call in submit.call_args_list] == [1, 2]
    payload = submit.call_args_list[-1].args[0]
    assert payload.candidate.release_title == "ABC-001 1080p"
    assert payload.candidate.description == "中文字幕"


def test_auto_download_applies_policy_before_candidate_attempt_limit(test_db):
    candidates = [
        _candidate(
            title=f"ordinary-{index}",
            source_uri=f"magnet:?xt=ordinary-{index}",
            size_bytes=(10 - index) * MIN_SIZE_BYTES,
        )
        for index in range(1, 6)
    ]
    candidates.append(
        _candidate(title="target resource", source_uri="magnet:?xt=target")
    )
    submit = Mock(return_value=SimpleNamespace(created=True))

    _, summary = _run_for_movie(
        candidates=candidates,
        submit_fn=submit,
        policy_rules=DownloadSelectionRules(
            preferred_groups=[
                DownloadSelectionKeywordGroup(label="target", terms=["target"])
            ]
        ),
    )

    assert summary["submitted_movies"] == 1
    assert submit.call_args.args[0].candidate.source_uri == "magnet:?xt=target"


@pytest.mark.parametrize(
    ("replacement_pending", "expected_submitted", "expected_skipped", "expected_uris"),
    [
        (True, 1, 0, ["magnet:?xt=first", "magnet:?xt=second"]),
        (False, 0, 1, ["magnet:?xt=first"]),
    ],
)
def test_auto_download_reused_task_depends_on_replacement_flag(
    test_db, replacement_pending, expected_submitted, expected_skipped, expected_uris
):
    # 补库时复用已有远端任务不会重跑导入，必须换下一个候选；常规订阅直接视为跳过。
    submit = Mock(
        side_effect=[SimpleNamespace(created=False), SimpleNamespace(created=True)]
    )
    _, summary = _run_for_movie(
        candidates=[
            _candidate(title="first", source_uri="magnet:?xt=first"),
            _candidate(title="second", source_uri="magnet:?xt=second"),
        ],
        submit_fn=submit,
        media_replacement_pending=replacement_pending,
    )

    assert summary["submitted_movies"] == expected_submitted
    assert summary["skipped_movies"] == expected_skipped
    assert [
        call.args[0].candidate.source_uri for call in submit.call_args_list
    ] == expected_uris


@pytest.mark.parametrize(
    ("task_state", "import_status", "replacement_pending", "expected_selected"),
    [
        ("completed", "completed", True, True),
        ("completed", "completed", False, False),
        ("downloading", "pending", True, False),
        ("completed", "running", True, False),
        # 下载失败仍带初始 import_status=pending，不能挡住下一轮搜索。
        ("failed", "pending", False, True),
    ],
)
def test_auto_selector_filters_by_download_and_replacement_state(
    test_db, task_state, import_status, replacement_pending, expected_selected
):
    movie = Movie.create(
        movie_number="SELECT-001",
        title="selector",
        is_subscribed=True,
        media_replacement_pending=replacement_pending,
    )
    library = MediaLibrary.create(
        name="selector-lib", provider_key="test", provider_config={}
    )
    client = DownloadClient.create(
        name="selector-client", library=library, provider_config={}
    )
    DownloadTask.create(
        client=client,
        movie=movie.movie_number,
        remote_id="remote-1",
        name=movie.movie_number,
        state=task_state,
        progress=1,
        import_status=import_status,
    )

    selected = auto_download_service._select_candidate_ids()
    assert selected == ([movie.id] if expected_selected else [])


def test_auto_download_exhausts_movie_after_no_candidate_budget(test_db):
    movie = Movie.create(
        movie_number="STATE-001", title="state", is_subscribed=True
    )
    submit = Mock()
    for _ in range(3):
        auto_download_service.run(
            reporter=SimpleNamespace(emit=lambda **_kwargs: None),
            search_candidates_fn=lambda **_kwargs: _search_result([]),
            create_request_fn=submit,
        )

    stored = Movie.get_by_id(movie.id)
    assert stored.subscription_search_state == "exhausted"
    assert stored.subscription_search_attempt_count == 3
    assert stored.subscription_search_error_code == "no_candidate_found"


def test_auto_download_policy_filter_does_not_consume_retry_budget(test_db):
    submit = Mock()
    movie, summary = _run_for_movie(
        movie_number="POLICY-001",
        candidates=[
            _candidate(title="POLICY-001 ordinary", source_uri="magnet:?xt=ordinary")
        ],
        submit_fn=submit,
        policy_rules=DownloadSelectionRules(
            required_groups=[
                DownloadSelectionKeywordGroup(label="required", terms=["TARGET"])
            ]
        ),
    )

    stored = Movie.get_by_id(movie.id)
    assert stored.subscription_search_state == "failed_retryable"
    assert stored.subscription_search_attempt_count == 0
    assert stored.subscription_search_error_code == "filtered_by_policy"
    assert summary["policy_filtered_movies"] == 1
    assert summary["policy_filtered_movie_numbers"] == ["POLICY-001"]
    assert summary["no_candidate_movies"] == 0
    assert summary["policy_eligible_candidate_count"] == 0
    assert summary["policy_rejection_counts"] == {"required_group_missing": 1}
    submit.assert_not_called()


def test_auto_download_library_import_guard_only_blocks_running_state(test_db):
    Movie.create(movie_number="GUARD-001", title="guard", is_subscribed=True)
    BackgroundTaskRun.create(
        task_key="library_import",
        task_name="pending import",
        trigger_type="manual",
        state="pending",
    )
    submit = Mock(return_value=SimpleNamespace(created=True))
    first = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=lambda **_kwargs: _search_result(
            [_candidate(title="GUARD-001", source_uri="magnet:?xt=1")]
        ),
        create_request_fn=submit,
    )
    assert first["submitted_movies"] == 1

    BackgroundTaskRun.create(
        task_key="library_import",
        task_name="running import",
        trigger_type="manual",
        state="running",
    )
    second_submit = Mock()
    second = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=lambda **_kwargs: _search_result(
            [_candidate(title="GUARD-001", source_uri="magnet:?xt=2")]
        ),
        create_request_fn=second_submit,
    )
    assert second["skipped"] is True
    assert second["reason"] == "library_import_running"
    assert second["candidate_movies"] == 0
    second_submit.assert_not_called()


def test_auto_download_skips_submission_when_media_arrives_during_search(test_db):
    library = MediaLibrary.create(
        name="auto-download-media-library", provider_key="test", provider_config={}
    )
    movie = Movie.create(movie_number="MEDIA-001", title="media", is_subscribed=True)
    submit = Mock()

    def search_while_media_lands(**_kwargs):
        Media.create(
            library=library,
            movie=movie,
            file_name="MEDIA-001.mp4",
            file_size_bytes=100,
        )
        return _search_result(
            [_candidate(title="MEDIA-001", source_uri="magnet:?xt=candidate")]
        )

    summary = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=search_while_media_lands,
        create_request_fn=submit,
    )

    assert summary["searched_movies"] == 1
    assert summary["skipped_movies"] == 1
    assert summary["submitted_movies"] == 0
    submit.assert_not_called()


def test_auto_download_rolls_over_and_remembers_quota_exhausted_client(test_db):
    Movie.create(movie_number="QTA-001", title="qta1", is_subscribed=True)
    Movie.create(movie_number="QTA-002", title="qta2", is_subscribed=True)

    submit = Mock(
        side_effect=[
            ApiError(429, "provider_quota_exceeded", "client 1 quota exhausted"),
            SimpleNamespace(created=True),
            SimpleNamespace(created=True),
        ]
    )

    summary = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=lambda *, movie_number: _search_result(
            [
                _candidate(
                    title=f"{movie_number} 1080p",
                    source_uri=f"magnet:?xt={movie_number}",
                    client_ids=(1, 2),
                )
            ]
        ),
        create_request_fn=submit,
    )

    assert summary["submitted_movies"] == 2
    assert summary["failed_movies"] == 0
    # 第一部影片 client 1 报 429 后切到 client 2；第二部直接跳过 client 1 命中 client 2。
    assert [call.args[0].client_id for call in submit.call_args_list] == [1, 2, 2]


def test_auto_download_quota_exhausted_pauses_early_without_burning_budget(test_db):
    from src.model import Indexer, IndexerDownloadClient

    library = MediaLibrary.create(name="quota-lib", provider_key="test", provider_config={})
    client = DownloadClient.create(name="quota-client", library=library, provider_config={})
    indexer = Indexer.create(name="indexer", url="https://idx.test", kind="pt")
    IndexerDownloadClient.create(indexer=indexer, download_client=client)

    first = Movie.create(movie_number="QPA-001", title="first", is_subscribed=True)
    second = Movie.create(movie_number="QPA-002", title="second", is_subscribed=True)

    searched: list[str] = []
    progress_texts: list[str] = []

    def fake_search(*, movie_number):
        searched.append(movie_number)
        return _search_result(
            [
                _candidate(
                    title=f"{movie_number} 1080p",
                    source_uri=f"magnet:?xt={movie_number}",
                    client_ids=(client.id,),
                )
            ]
        )

    submit = Mock(
        side_effect=ApiError(429, "provider_quota_exceeded", "配额用尽")
    )
    summary = auto_download_service.run(
        reporter=SimpleNamespace(
            emit=lambda **kwargs: progress_texts.append(kwargs.get("text", ""))
        ),
        search_candidates_fn=fake_search,
        create_request_fn=submit,
    )

    assert searched == ["QPA-001"]
    assert summary["searched_movies"] == 1
    assert summary["quota_exhausted_movies"] == 1
    assert summary["no_candidate_movies"] == 0
    assert summary["failed_movies"] == 0
    assert summary["stopped_reason"] == "quota_exhausted"
    assert any("配额" in text or "quota" in text.lower() for text in progress_texts)

    first_stored = Movie.get_by_id(first.id)
    assert first_stored.subscription_search_state == "failed_retryable"
    assert first_stored.subscription_search_attempt_count == 0
    assert first_stored.subscription_search_error_code == "download_client_quota_exhausted"

    second_stored = Movie.get_by_id(second.id)
    assert second_stored.subscription_search_state == "pending"
    assert second_stored.subscription_search_attempt_count == 0


def test_auto_download_pre_cooled_clients_pause_with_zero_searches(test_db):
    from datetime import timedelta

    from src.common.runtime_time import utc_now_for_db
    from src.model import Indexer, IndexerDownloadClient

    library = MediaLibrary.create(name="cool-lib", provider_key="test", provider_config={})
    client = DownloadClient.create(
        name="cool-client",
        library=library,
        provider_config={},
        quota_exhausted_until=utc_now_for_db() + timedelta(hours=2),
        quota_exhausted_reason="配额用尽",
    )
    indexer = Indexer.create(name="cool-idx", url="https://idx.test", kind="pt")
    IndexerDownloadClient.create(indexer=indexer, download_client=client)
    movie = Movie.create(movie_number="COOL-001", title="cool", is_subscribed=True)

    search = Mock()
    submit = Mock()
    summary = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=search,
        create_request_fn=submit,
    )

    assert summary["searched_movies"] == 0
    assert summary["stopped_reason"] == "quota_exhausted"
    assert summary["failed_movies"] == 0
    search.assert_not_called()
    submit.assert_not_called()
    assert Movie.get_by_id(movie.id).subscription_search_state == "pending"


def test_auto_download_blacklisted_candidate_not_misclassified_as_quota_exhausted(test_db):
    from datetime import timedelta

    from src.common.runtime_time import utc_now_for_db

    library = MediaLibrary.create(name="mix-lib", provider_key="test", provider_config={})
    cooled_client = DownloadClient.create(
        name="cooled-client",
        library=library,
        provider_config={},
        quota_exhausted_until=utc_now_for_db() + timedelta(hours=2),
    )
    healthy_client = DownloadClient.create(
        name="healthy-client",
        library=library,
        provider_config={},
    )
    movie = Movie.create(movie_number="MIX-001", title="mix", is_subscribed=True)

    submit = Mock(side_effect=ApiError(422, "download_source_blacklisted", "拉黑"))
    summary = auto_download_service.run(
        reporter=SimpleNamespace(emit=lambda **_kwargs: None),
        search_candidates_fn=lambda **_kwargs: _search_result(
            [
                _candidate(
                    title="MIX-001 1080p",
                    source_uri="magnet:?xt=blacklisted",
                    client_ids=(cooled_client.id, healthy_client.id),
                )
            ]
        ),
        create_request_fn=submit,
    )

    assert [call.args[0].client_id for call in submit.call_args_list] == [healthy_client.id]
    assert summary["quota_exhausted_movies"] == 0
    assert summary["no_candidate_movies"] == 1
    stored = Movie.get_by_id(movie.id)
    assert stored.subscription_search_error_code == "no_candidate_found"
    assert stored.subscription_search_attempt_count == 1


def test_auto_download_skips_incompatible_ed2k_before_submission_and_submits_compatible_ed2k(
    test_db,
):
    ed2k_uri = (
        f"ed2k://|file|LTX-001.mp4|{MIN_SIZE_BYTES}|0123456789abcdef0123456789abcdef|/"
    )
    submit = Mock(return_value=SimpleNamespace(created=True))
    _, summary = _run_for_movie(
        candidates=[
            _candidate(
                title="LTX-001 incompatible",
                source_uri=ed2k_uri,
                source_kind="ed2k",
                has_compatible_client=False,
                size_bytes=MIN_SIZE_BYTES * 4,
            ),
            _candidate(
                title="LTX-001 compatible",
                source_uri=ed2k_uri,
                source_kind="ed2k",
                has_compatible_client=True,
                client_ids=(2,),
                size_bytes=MIN_SIZE_BYTES * 2,
            ),
        ],
        submit_fn=submit,
    )

    assert summary["submitted_movies"] == 1
    assert summary["policy_rejection_counts"] == {
        "download_client_unsupported_source": 1
    }
    assert submit.call_count == 1
    submitted_payload = submit.call_args.args[0]
    assert submitted_payload.client_id == 2
    assert submitted_payload.candidate.title == "LTX-001 compatible"
