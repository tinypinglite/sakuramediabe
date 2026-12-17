"""Automatic download selection for subscribed movies."""

from __future__ import annotations

from typing import Any

from loguru import logger
from peewee import fn

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.i18n import translate
from src.model import (
    BackgroundTaskRun,
    DownloadClient,
    DownloadTask,
    IndexerDownloadClient,
    Media,
    Movie,
)
from src.schema.transfers.downloads import DownloadRequestCreateRequest
from src.service.catalog import movie_subscription_service
from src.service.catalog.movie_subscription_service import (
    ERROR_CODE_FILTERED_BY_POLICY,
    ERROR_CODE_NO_CANDIDATE,
    ERROR_CODE_QUOTA_EXHAUSTED,
    SubscriptionSearchError,
)
from src.service.helpers import (
    download_task_matches_movie_expression,
    media_exists_expression,
    unfinished_import_download_task_exists_expression,
)
from src.service.transfers.downloads import (
    request_service,
    search_service,
    selection_policy_service,
)
from src.service.transfers.downloads.common import (
    PROVIDER_QUOTA_EXCEEDED_CODE,
    is_client_quota_exhausted,
)
from src.service.transfers.downloads.selection_evaluator import evaluate_and_rank
from src.service.transfers.downloads.selection_policy_service import (
    MAX_REJECTED_CANDIDATES,
    MAX_SIZE_BYTES,
    MIN_SIZE_BYTES,
)
from src.service.transfers.imports import task_service as import_task_service

TASK_KEY = "subscribed_movie_auto_download"
CLIENT_ROLLOVER_STATUS_CODES = frozenset({401, 404, 422, 429, 503})
BLACKLISTED_CANDIDATE_CODE = "download_source_blacklisted"

__all__ = [
    "BLACKLISTED_CANDIDATE_CODE",
    "CLIENT_ROLLOVER_STATUS_CODES",
    "MAX_REJECTED_CANDIDATES",
    "MAX_SIZE_BYTES",
    "MIN_SIZE_BYTES",
    "TASK_KEY",
    "run",
]


def _setup_run() -> dict[str, Any]:
    return {
        "searched_movies": 0,
        "submitted_movies": 0,
        "no_candidate_movies": 0,
        "policy_filtered_movies": 0,
        "quota_exhausted_movies": 0,
        "skipped_movies": 0,
        "raw_candidate_count": 0,
        "system_candidate_count": 0,
        "policy_eligible_candidate_count": 0,
        "policy_rejection_counts": {},
        "submitted_movie_numbers": [],
        "no_candidate_movie_numbers": [],
        "policy_filtered_movie_numbers": [],
        "failed_items": [],
        "stopped_reason": None,
    }


def _active_bound_client_ids() -> set[int]:
    return {
        int(client_id)
        for client_id, in (
            IndexerDownloadClient.select(IndexerDownloadClient.download_client)
            .distinct()
            .tuples()
        )
    }


def _cooled_down_client_ids() -> set[int]:
    now = utc_now_for_db()
    return {
        int(client.id)
        for client in DownloadClient.select(
            DownloadClient.id, DownloadClient.quota_exhausted_until
        )
        if is_client_quota_exhausted(client, now=now)
    }


def _all_bound_clients_exhausted(
    bound_client_ids: set[int],
    exhausted_client_ids: set[int],
) -> bool:
    return bool(bound_client_ids) and bound_client_ids <= exhausted_client_ids


def _library_import_running() -> bool:
    return (
        BackgroundTaskRun.select(BackgroundTaskRun.id)
        .where(
            (BackgroundTaskRun.task_key == import_task_service.IMPORT_TASK_KEY)
            & (BackgroundTaskRun.state == "running")
        )
        .exists()
    )


def _media_exists(movie_number: str) -> bool:
    return Media.select(Media.id).where(Media.movie == movie_number).exists()


def _candidate_client_ids(candidate) -> list[int]:
    """按绑定顺序尝试候选的全部下载器，默认下载器始终排第一。"""
    client_ids = [int(candidate.resolved_client_id)]
    for client in getattr(candidate, "download_clients", ()) or ():
        client_id = int(client.id)
        if client_id not in client_ids:
            client_ids.append(client_id)
    return client_ids


def _select_candidate_ids() -> list[int]:
    movie_match = download_task_matches_movie_expression()
    ongoing_tasks = DownloadTask.select(DownloadTask.id).where(
        movie_match & DownloadTask.state.in_(("queued", "downloading"))
    )
    completed_tasks = DownloadTask.select(DownloadTask.id).where(
        movie_match & (DownloadTask.state == "completed")
    )
    query = (
        Movie.select(Movie.id)
        .where(Movie.is_subscribed == True)
        .where(~media_exists_expression())
        .where(~fn.EXISTS(ongoing_tasks))
        # 与订阅状态展示共用同一口径：只在途任务（含下完等导入）算"进行中"，
        # 下载失败的终态行不挡下一轮搜索。
        .where(~unfinished_import_download_task_exists_expression())
        .where(
            (Movie.media_replacement_pending == True)
            | ~fn.EXISTS(completed_tasks)
        )
        .where(
            movie_subscription_service.search_candidate_condition(now=utc_now_for_db())
        )
        .order_by(Movie.subscribed_at.asc(), Movie.id.asc())
    )
    return [int(movie_id) for movie_id, in query.tuples()]


def _process_one(
    shared: dict[str, Any],
    movie: Movie,
    *,
    selection_rules,
    search_candidates_fn,
    create_request_fn,
    exhausted_client_ids: set[int] | None = None,
) -> None:
    movie_number = movie.movie_number
    shared["searched_movies"] += 1
    try:
        search_result = search_candidates_fn(movie_number=movie_number)
    except Exception as exc:
        shared["failed_items"].append(
            {"movie_number": movie_number, "stage": "search", "detail": str(exc)}
        )
        raise SubscriptionSearchError(
            "indexer_search_failed", str(exc), consumes_budget=False
        ) from exc

    shared["raw_candidate_count"] += search_result.raw_candidate_count
    shared["system_candidate_count"] += search_result.system_candidate_count
    if not search_result.candidates:
        shared["no_candidate_movies"] += 1
        shared["no_candidate_movie_numbers"].append(movie_number)
        raise SubscriptionSearchError(
            ERROR_CODE_NO_CANDIDATE,
            translate(
                "download_selection.status.no_candidate",
                default="No downloadable resource found",
            ),
            consumes_budget=True,
        )

    selection_result = evaluate_and_rank(
        search_result.candidates,
        selection_rules,
        now=utc_now_for_db(),
    )
    shared["policy_eligible_candidate_count"] += selection_result.eligible_count
    for code, count in selection_result.rejection_counts.items():
        shared["policy_rejection_counts"][code] = (
            shared["policy_rejection_counts"].get(code, 0) + count
        )
    if not selection_result.ranked_eligible:
        shared["policy_filtered_movies"] += 1
        shared["policy_filtered_movie_numbers"].append(movie_number)
        raise SubscriptionSearchError(
            ERROR_CODE_FILTERED_BY_POLICY,
            translate(
                "download_selection.status.filtered_by_policy",
                default="Download candidates exist but none match the selection policy",
            ),
            consumes_budget=False,
        )

    if _media_exists(movie_number):
        # 候选是任务开始时一次性选出的，导入可能在搜索期间已写完 media。
        shared["skipped_movies"] += 1
        logger.info("Auto download skipped existing media movie_number={}", movie_number)
        return

    exhausted = exhausted_client_ids if exhausted_client_ids is not None else set()
    response = None
    saw_quota_exhausted = False
    for candidate in selection_result.ranked_eligible[:MAX_REJECTED_CANDIDATES]:
        candidate_saw_quota = False
        for client_id in _candidate_client_ids(candidate):
            if client_id in exhausted:
                candidate_saw_quota = True
                continue
            try:
                response = create_request_fn(
                    DownloadRequestCreateRequest(
                        client_id=client_id,
                        movie_number=movie_number,
                        candidate={
                            "source_uri": candidate.source_uri,
                            "indexer_name": candidate.indexer_name,
                            "title": candidate.title,
                            "release_title": candidate.release_title,
                            "description": candidate.description,
                            "size_bytes": candidate.size_bytes,
                            "seeders": candidate.seeders,
                        },
                    )
                )
            except ApiError as exc:
                if exc.code == BLACKLISTED_CANDIDATE_CODE:
                    logger.info(
                        "Auto download candidate rejected movie_number={} title={} code={}",
                        movie_number,
                        candidate.title,
                        exc.code,
                    )
                    break
                if exc.code == PROVIDER_QUOTA_EXCEEDED_CODE or exc.status_code == 429:
                    exhausted.add(client_id)
                    candidate_saw_quota = True
                    logger.info(
                        "Auto download client quota exhausted movie_number={} client_id={} "
                        "title={} code={}",
                        movie_number,
                        client_id,
                        candidate.title,
                        exc.code,
                    )
                    continue
                if exc.status_code in CLIENT_ROLLOVER_STATUS_CODES:
                    logger.info(
                        "Auto download client rejected movie_number={} client_id={} "
                        "title={} code={}",
                        movie_number,
                        client_id,
                        candidate.title,
                        exc.code,
                    )
                    continue
                shared["failed_items"].append(
                    {"movie_number": movie_number, "stage": "submit", "detail": str(exc)}
                )
                raise SubscriptionSearchError(
                    "download_submit_failed", str(exc), consumes_budget=False
                ) from exc
            if movie.media_replacement_pending and not response.created:
                # 补库时复用已有远端任务不会重新下载、也不会重跑导入，本轮拿不到媒体；
                # 该候选在本客户端不可用，换下一个候选。
                logger.info(
                    "Auto download replacement candidate already exists "
                    "movie_number={} client_id={} title={}",
                    movie_number,
                    client_id,
                    candidate.title,
                )
                response = None
                break
            break
        else:
            # 仅当该候选真正走完所有绑定客户端（未被全局黑名单或补库重复提前中止）时，
            # 才记为受配额耗尽阻塞，避免屏蔽有效失败结果。
            if candidate_saw_quota:
                saw_quota_exhausted = True
        if response is not None:
            break

    if response is None:
        if saw_quota_exhausted:
            shared["quota_exhausted_movies"] += 1
            raise SubscriptionSearchError(
                ERROR_CODE_QUOTA_EXHAUSTED,
                translate(
                    "download_selection.status.quota_exhausted",
                    default="Download client offline quota exhausted; waiting for recovery",
                ),
                consumes_budget=False,
            )
        shared["no_candidate_movies"] += 1
        shared["no_candidate_movie_numbers"].append(movie_number)
        raise SubscriptionSearchError(
            ERROR_CODE_NO_CANDIDATE,
            translate(
                "download_selection.status.no_candidate",
                default="No downloadable resource found",
            ),
            consumes_budget=True,
        )
    if response.created:
        shared["submitted_movies"] += 1
        shared["submitted_movie_numbers"].append(movie_number)
    else:
        shared["skipped_movies"] += 1


def run(
    *,
    reporter,
    search_candidates_fn=None,
    create_request_fn=None,
) -> dict[str, Any]:
    if _library_import_running():
        logger.info("Auto download skipped reason=library_import_running")
        summary = _setup_run()
        summary.update(
            {
                "candidate_movies": 0,
                "failed_movies": 0,
                "skipped": True,
                "reason": "library_import_running",
            }
        )
        return summary

    search_fn = search_candidates_fn or search_service.search_candidates_with_stats
    submit_fn = (
        create_request_fn
        if create_request_fn is not None
        else (
            lambda payload: request_service.create_request(
                payload, respect_quota_cooldown=True
            )
        )
    )
    selection_policy = selection_policy_service.get_resource()
    candidate_ids = _select_candidate_ids()
    bound_client_ids = _active_bound_client_ids()
    exhausted_client_ids = _cooled_down_client_ids()
    shared = _setup_run()
    shared["selection_policy_version"] = selection_policy.version
    total = len(candidate_ids)
    logger.info("Auto download started candidate_movies={}", total)
    step = max(total // 20, 1)

    def summary_patch() -> dict[str, Any]:
        patch: dict[str, Any] = {
            "searched_movies": shared["searched_movies"],
            "submitted_movies": shared["submitted_movies"],
            "no_candidate_movies": shared["no_candidate_movies"],
            "policy_filtered_movies": shared["policy_filtered_movies"],
            "quota_exhausted_movies": shared["quota_exhausted_movies"],
            "skipped_movies": shared["skipped_movies"],
            "failed_movies": len(shared["failed_items"]),
            "raw_candidate_count": shared["raw_candidate_count"],
            "system_candidate_count": shared["system_candidate_count"],
            "policy_eligible_candidate_count": shared["policy_eligible_candidate_count"],
            "policy_rejection_counts": dict(shared["policy_rejection_counts"]),
            "selection_policy_version": shared["selection_policy_version"],
        }
        if shared["stopped_reason"] is not None:
            patch["stopped_reason"] = shared["stopped_reason"]
        return patch

    def progress_text(completed: int, *, action: str | None = None) -> str:
        fragments = [translate("tasks.subscribed_movie_auto_download.progress.title")]
        if action:
            fragments.append(action)
        fragments.append(
            translate(
                "tasks.subscribed_movie_auto_download.progress.stats",
                current=completed,
                total=total,
                submitted=shared["submitted_movies"],
                no_candidate=shared["no_candidate_movies"],
                policy_filtered=shared["policy_filtered_movies"],
                failed=len(shared["failed_items"]),
            )
        )
        return " · ".join(fragments)

    completed = 0
    for current, movie_id in enumerate(candidate_ids, start=1):
        if _all_bound_clients_exhausted(bound_client_ids, exhausted_client_ids):
            shared["stopped_reason"] = "quota_exhausted"
            logger.info(
                "Auto download paused early reason=quota_exhausted completed={}/{} "
                "exhausted_client_ids={}",
                completed,
                total,
                sorted(exhausted_client_ids),
            )
            reporter.emit(
                current=completed,
                total=total,
                text=progress_text(
                    completed,
                    action=translate(
                        "tasks.subscribed_movie_auto_download.progress.quota_paused"
                    ),
                ),
                summary_patch=summary_patch(),
            )
            break
        movie = movie_subscription_service.begin_search_attempt(movie_id)
        if movie is None:
            shared["skipped_movies"] += 1
            completed = current
            reporter.emit(
                current=current,
                total=total,
                text=progress_text(current),
                summary_patch=summary_patch(),
            )
            continue
        reporter.emit(
            current=current - 1,
            total=total,
            text=progress_text(
                current - 1,
                action=translate(
                    "tasks.subscribed_movie_auto_download.progress.searching",
                    movie_number=movie.movie_number,
                ),
            ),
            summary_patch=summary_patch(),
        )
        try:
            _process_one(
                shared,
                movie,
                selection_rules=selection_policy.rules,
                search_candidates_fn=search_fn,
                create_request_fn=submit_fn,
                exhausted_client_ids=exhausted_client_ids,
            )
            movie_subscription_service.mark_search_succeeded(movie.id)
        except SubscriptionSearchError as exc:
            movie_subscription_service.mark_search_failed(movie, exc)
        except Exception as exc:
            logger.warning(
                "Auto download failed movie_number={} detail={}",
                movie.movie_number,
                exc,
            )
            shared["failed_items"].append(
                {"movie_number": movie.movie_number, "stage": "process", "detail": str(exc)}
            )
            movie_subscription_service.mark_search_failed(
                movie,
                SubscriptionSearchError(
                    "subscription_search_process_failed", str(exc), consumes_budget=False
                ),
            )
        completed = current
        reporter.emit(
            current=current,
            total=total,
            text=progress_text(current),
            summary_patch=summary_patch(),
        )
        if current == 1 or current % step == 0:
            logger.info(
                "Auto download progress completed={}/{} submitted={} no_candidate={} skipped={} failed={}",
                current,
                total,
                shared["submitted_movies"],
                shared["no_candidate_movies"],
                shared["skipped_movies"],
                len(shared["failed_items"]),
            )
    return {
        **summary_patch(),
        "candidate_movies": len(candidate_ids),
        "submitted_movie_numbers": shared["submitted_movie_numbers"],
        "no_candidate_movie_numbers": shared["no_candidate_movie_numbers"],
        "policy_filtered_movie_numbers": shared["policy_filtered_movie_numbers"],
        "failed_items": shared["failed_items"],
    }
