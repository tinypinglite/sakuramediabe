"""订阅影片状态判定（``movie_subscription_service._status_expression``）。"""

import pytest

from src.common.media_import_status import (
    IMPORT_STATUS_COMPLETED,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_RUNNING,
    IMPORT_STATUS_SKIPPED,
)
from src.common.runtime_time import utc_now_for_db
from src.model import DownloadClient, DownloadTask, Media, MediaLibrary, Movie
from src.schema.catalog.subscriptions import MovieSubscriptionStatus
from src.service.catalog import movie_subscription_service
from src.service.catalog.movie_subscription_service import (
    ERROR_CODE_FILTERED_BY_POLICY,
    ERROR_CODE_NO_CANDIDATE,
    STATE_EXHAUSTED,
    STATE_FAILED_RETRYABLE,
    STATE_SUCCEEDED,
)


@pytest.fixture()
def client(test_db):
    library = MediaLibrary.create(name="library", provider_key="test", provider_config={})
    return DownloadClient.create(name="client", library=library, provider_config={})


def _subscribe(movie_number: str) -> Movie:
    return Movie.create(
        movie_number=movie_number, title=f"title {movie_number}", is_subscribed=True
    )


def _task(client, movie_number: str, *, state: str, import_status: str, seq: int = 0):
    return DownloadTask.create(
        client=client,
        movie=movie_number,
        name=f"{movie_number}.mkv",
        remote_id=f"remote-{movie_number}-{seq}",
        progress=1.0,
        state=state,
        completed_source_ref={"source": movie_number} if state == "completed" else None,
        import_status=import_status,
    )


def _status_map() -> dict[str, str]:
    page = movie_subscription_service.list_subscriptions(page=1, page_size=50)
    return {item.movie_number: item.status for item in page.items}


@pytest.mark.parametrize(
    ("state", "import_status", "expected"),
    [
        ("completed", IMPORT_STATUS_FAILED, MovieSubscriptionStatus.IMPORT_FAILED.value),
        ("completed", IMPORT_STATUS_COMPLETED, MovieSubscriptionStatus.IMPORT_FAILED.value),
        ("downloading", IMPORT_STATUS_PENDING, MovieSubscriptionStatus.DOWNLOADING.value),
        ("queued", IMPORT_STATUS_PENDING, MovieSubscriptionStatus.DOWNLOADING.value),
        ("completed", IMPORT_STATUS_PENDING, MovieSubscriptionStatus.DOWNLOADING.value),
        ("completed", IMPORT_STATUS_RUNNING, MovieSubscriptionStatus.DOWNLOADING.value),
        # 判死的任务不算活跃，即便 import_status=failed 也回到 pending。
        ("failed", IMPORT_STATUS_FAILED, MovieSubscriptionStatus.PENDING.value),
    ],
)
def test_single_task_status_classification(client, state, import_status, expected):
    _subscribe("ABP-001")
    _task(client, "ABP-001", state=state, import_status=import_status)

    assert _status_map()["ABP-001"] == expected


def test_precedence_counts_filter_and_active_partition(client):
    # 混合任务：同时存在导入失败与下载中 -> downloading。
    _subscribe("MIX-001")
    _task(client, "MIX-001", state="completed", import_status=IMPORT_STATUS_FAILED, seq=0)
    _task(client, "MIX-001", state="downloading", import_status=IMPORT_STATUS_PENDING, seq=1)

    # 已入库优先级高于导入失败旧任务 -> imported。
    _subscribe("IMP-001")
    _task(client, "IMP-001", state="completed", import_status=IMPORT_STATUS_FAILED)
    Media.create(movie="IMP-001", library=client.library, file_name="IMP-001.mkv")

    # 跳过任务 -> import_failed 且暴露 import_status_label。
    skipped_movie = _subscribe("SKIP-001")
    _task(client, "SKIP-001", state="completed", import_status=IMPORT_STATUS_SKIPPED)

    # 排队中但带 failed 历史 -> import_failed（仍属活跃集合）；无任务 / 死任务 -> pending。
    _subscribe("QUE-001")
    _task(client, "QUE-001", state="queued", import_status=IMPORT_STATUS_FAILED)
    _subscribe("DEAD-001")
    _task(client, "DEAD-001", state="failed", import_status=IMPORT_STATUS_FAILED)
    _subscribe("NONE-001")

    statuses = _status_map()
    assert statuses == {
        "MIX-001": MovieSubscriptionStatus.DOWNLOADING.value,
        "IMP-001": MovieSubscriptionStatus.IMPORTED.value,
        "SKIP-001": MovieSubscriptionStatus.IMPORT_FAILED.value,
        "QUE-001": MovieSubscriptionStatus.IMPORT_FAILED.value,
        "DEAD-001": MovieSubscriptionStatus.PENDING.value,
        "NONE-001": MovieSubscriptionStatus.PENDING.value,
    }

    counts = movie_subscription_service.count_by_status()
    assert counts.imported == 1
    assert counts.import_failed == 2
    assert counts.downloading == 1
    assert counts.pending == 2
    assert (
        counts.imported
        + counts.import_failed
        + counts.downloading
        + counts.pending
        + counts.missing
        + counts.exhausted
        + counts.failed
    ) == counts.total == 6

    filtered = movie_subscription_service.list_subscriptions(
        page=1, page_size=50, status=MovieSubscriptionStatus.IMPORT_FAILED
    )
    assert filtered.total == 2
    skipped_item = next(
        item for item in filtered.items if item.movie_id == skipped_movie.id
    )
    assert skipped_item.import_status == IMPORT_STATUS_SKIPPED
    assert skipped_item.import_status_label == "已跳过：没有符合条件的媒体文件"


def test_search_state_branches_restore_subscription_statuses(client):
    now = utc_now_for_db()
    rows = [
        ("SRCH-001", {"subscription_search_state": STATE_EXHAUSTED, "subscription_search_attempt_count": 3}, MovieSubscriptionStatus.EXHAUSTED.value),
        ("SRCH-002", {"subscription_search_state": STATE_FAILED_RETRYABLE, "subscription_search_attempt_count": 1, "subscription_search_error_code": ERROR_CODE_NO_CANDIDATE}, MovieSubscriptionStatus.MISSING.value),
        ("SRCH-003", {"subscription_search_state": STATE_FAILED_RETRYABLE, "subscription_search_error_code": "indexer_search_failed", "subscription_search_last_error": "indexer timeout"}, MovieSubscriptionStatus.FAILED.value),
        ("SRCH-004", {"subscription_search_state": STATE_SUCCEEDED}, MovieSubscriptionStatus.MISSING.value),
        ("SRCH-005", {"subscription_search_state": STATE_FAILED_RETRYABLE, "subscription_search_attempt_count": 0, "subscription_search_error_code": ERROR_CODE_FILTERED_BY_POLICY, "subscription_search_last_error": "policy filtered"}, MovieSubscriptionStatus.MISSING.value),
    ]
    for number, updates, _expected in rows:
        movie = _subscribe(number)
        Movie.update(subscription_search_last_attempted_at=now, **updates).where(
            Movie.id == movie.id
        ).execute()

    page = movie_subscription_service.list_subscriptions(page=1, page_size=20)
    by_number = {item.movie_number: item for item in page.items}
    for number, _updates, expected in rows:
        assert by_number[number].status == expected
    assert by_number["SRCH-003"].last_error == "indexer timeout"
    assert by_number["SRCH-005"].last_error_code == ERROR_CODE_FILTERED_BY_POLICY


def test_set_subscription_updates_movie_updated_at(test_db):
    from datetime import timedelta

    old_time = utc_now_for_db() - timedelta(days=1)
    movie = Movie.create(
        movie_number="UPD-001",
        title="title UPD-001",
        is_subscribed=False,
        updated_at=old_time,
    )
    Movie.update(updated_at=old_time).where(Movie.id == movie.id).execute()

    movie_subscription_service.set_subscription("UPD-001", True)

    refreshed = Movie.get_by_id(movie.id)
    assert refreshed.is_subscribed is True
    assert refreshed.updated_at > old_time


def test_media_replacement_pending_exposes_search_status_over_old_completed_task(client):
    now = utc_now_for_db()
    cases = [
        ("REP-PEND", {}, MovieSubscriptionStatus.PENDING.value),
        (
            "REP-MISS",
            {
                "subscription_search_state": STATE_FAILED_RETRYABLE,
                "subscription_search_error_code": ERROR_CODE_NO_CANDIDATE,
                "subscription_search_last_attempted_at": now,
            },
            MovieSubscriptionStatus.MISSING.value,
        ),
        (
            "REP-FAIL",
            {
                "subscription_search_state": STATE_FAILED_RETRYABLE,
                "subscription_search_error_code": "indexer_search_failed",
                "subscription_search_last_error": "timeout",
                "subscription_search_last_attempted_at": now,
            },
            MovieSubscriptionStatus.FAILED.value,
        ),
        (
            "REP-EXH",
            {
                "subscription_search_state": STATE_EXHAUSTED,
                "subscription_search_attempt_count": 3,
                "subscription_search_last_attempted_at": now,
            },
            MovieSubscriptionStatus.EXHAUSTED.value,
        ),
    ]
    for number, updates, _expected in cases:
        movie = _subscribe(number)
        _task(client, number, state="completed", import_status=IMPORT_STATUS_COMPLETED)
        Movie.update(media_replacement_pending=True, **updates).where(
            Movie.id == movie.id
        ).execute()

    # 新发起的在途下载任务仍优先于补库查询态 -> downloading。
    downloading = _subscribe("REP-DL")
    _task(client, "REP-DL", state="completed", import_status=IMPORT_STATUS_COMPLETED, seq=0)
    _task(client, "REP-DL", state="downloading", import_status=IMPORT_STATUS_PENDING, seq=1)
    Movie.update(media_replacement_pending=True).where(Movie.id == downloading.id).execute()

    # 已有新媒体入库仍最高优 -> imported。
    imported = _subscribe("REP-IMP")
    _task(client, "REP-IMP", state="completed", import_status=IMPORT_STATUS_COMPLETED)
    Media.create(movie="REP-IMP", library=client.library, file_name="REP-IMP.mkv")
    Movie.update(media_replacement_pending=True).where(Movie.id == imported.id).execute()

    statuses = _status_map()
    for number, _updates, expected in cases:
        assert statuses[number] == expected
    assert statuses["REP-DL"] == MovieSubscriptionStatus.DOWNLOADING.value
    assert statuses["REP-IMP"] == MovieSubscriptionStatus.IMPORTED.value


def test_reset_search_state_filters_by_visible_status_and_handles_empty_ids(client):
    now = utc_now_for_db()
    failed = _subscribe("RST-FAIL")
    Movie.update(
        subscription_search_state=STATE_FAILED_RETRYABLE,
        subscription_search_error_code="indexer_search_failed",
        subscription_search_last_error="indexer timeout",
        subscription_search_last_attempted_at=now,
    ).where(Movie.id == failed.id).execute()

    missing = _subscribe("RST-MISS")
    Movie.update(
        subscription_search_state=STATE_FAILED_RETRYABLE,
        subscription_search_error_code=ERROR_CODE_NO_CANDIDATE,
        subscription_search_attempt_count=2,
        subscription_search_last_attempted_at=now,
    ).where(Movie.id == missing.id).execute()

    exhausted = _subscribe("RST-EXH")
    _task(client, "RST-EXH", state="completed", import_status=IMPORT_STATUS_COMPLETED)
    Movie.update(
        media_replacement_pending=True,
        subscription_search_state=STATE_EXHAUSTED,
        subscription_search_attempt_count=3,
        subscription_search_last_attempted_at=now,
    ).where(Movie.id == exhausted.id).execute()

    # 已入库但库列仍残留 failed/exhausted 历史值，按状态全量重置不应误计入。
    imported_stale = _subscribe("RST-IMP")
    Media.create(movie="RST-IMP", library=client.library, file_name="RST-IMP.mkv")
    Movie.update(
        subscription_search_state=STATE_FAILED_RETRYABLE,
        subscription_search_error_code="indexer_search_failed",
    ).where(Movie.id == imported_stale.id).execute()

    assert movie_subscription_service.reset_search_state([]) == 0
    assert _status_map()["RST-EXH"] == MovieSubscriptionStatus.EXHAUSTED.value

    assert (
        movie_subscription_service.reset_search_state(
            status=MovieSubscriptionStatus.FAILED
        )
        == 1
    )
    assert _status_map()["RST-FAIL"] == MovieSubscriptionStatus.PENDING.value
    assert _status_map()["RST-MISS"] == MovieSubscriptionStatus.MISSING.value
    assert _status_map()["RST-EXH"] == MovieSubscriptionStatus.EXHAUSTED.value
    assert Movie.get_by_id(imported_stale.id).subscription_search_state == STATE_FAILED_RETRYABLE

    assert movie_subscription_service.reset_search_state() == 1
    refreshed_exh = Movie.get_by_id(exhausted.id)
    assert _status_map()["RST-EXH"] == MovieSubscriptionStatus.PENDING.value
    # 重置补库影片不清除 media_replacement_pending。
    assert refreshed_exh.media_replacement_pending is True
