"""影片订阅状态、搜索预算及单条/批量订阅变更服务。"""

from __future__ import annotations

from datetime import datetime, timedelta

from peewee import Case, fn

from src.common.errors import ApiError
from src.common.runtime_time import utc_now_for_db
from src.config.config import settings
from src.model import DownloadTask, Image, Media, Movie, get_database
from src.schema.catalog.actors import ImageResource
from src.schema.catalog.movies import (
    MovieSubscriptionBatchResponse,
    MovieSubscriptionSkippedItem,
)
from src.schema.catalog.subscriptions import (
    MovieSubscriptionListItemResource,
    MovieSubscriptionSort,
    MovieSubscriptionStatus,
    MovieSubscriptionStatusCountsResource,
)
from src.schema.common.pagination import PageResponse
from src.service.catalog.movie_query_service import dedup_movie_number_keys
from src.service.helpers import (
    active_download_task_exists_expression,
    build_ordered_expressions,
    count_by_owner,
    media_exists_expression,
    require_record,
    unfinished_import_download_task_exists_expression,
    validate_page,
)

STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED_RETRYABLE = "failed_retryable"
STATE_EXHAUSTED = "exhausted"

ERROR_CODE_NO_CANDIDATE = "no_candidate_found"
ERROR_CODE_FILTERED_BY_POLICY = "filtered_by_policy"
INTERRUPTED_ERROR_MESSAGE = "订阅影片资源查询任务中断，等待重试"


class SubscriptionSearchError(RuntimeError):
    def __init__(self, code: str, message: str, *, consumes_budget: bool):
        super().__init__(message)
        self.code = code
        self.consumes_budget = consumes_budget


class MovieSubscriptionSearchStateService:
    """只保存订阅搜索真正需要的状态，不再借用通用任务台账。"""

    STATE_FIELDS = (
        Movie.subscription_search_state,
        Movie.subscription_search_attempt_count,
        Movie.subscription_search_retry_round,
        Movie.subscription_search_last_attempted_at,
        Movie.subscription_search_last_succeeded_at,
        Movie.subscription_search_next_retry_at,
        Movie.subscription_search_error_code,
        Movie.subscription_search_last_error,
        Movie.subscription_search_last_error_at,
    )

    @staticmethod
    def reset_updates() -> dict:
        return {
            "subscription_search_state": STATE_PENDING,
            "subscription_search_attempt_count": 0,
            "subscription_search_retry_round": Movie.subscription_search_retry_round + 1,
            "subscription_search_last_attempted_at": None,
            "subscription_search_last_succeeded_at": None,
            "subscription_search_next_retry_at": None,
            "subscription_search_error_code": None,
            "subscription_search_last_error": None,
            "subscription_search_last_error_at": None,
        }

    @staticmethod
    def reset_movie_instance(movie: Movie) -> None:
        movie.subscription_search_state = STATE_PENDING
        movie.subscription_search_attempt_count = 0
        movie.subscription_search_retry_round = (
            movie.subscription_search_retry_round or 0
        ) + 1
        movie.subscription_search_last_attempted_at = None
        movie.subscription_search_last_succeeded_at = None
        movie.subscription_search_next_retry_at = None
        movie.subscription_search_error_code = None
        movie.subscription_search_last_error = None
        movie.subscription_search_last_error_at = None

    @staticmethod
    def stale_attempt_limit() -> int:
        return settings.downloads.subscription_search_stale_attempt_limit

    @staticmethod
    def is_fresh(movie: Movie, *, now: datetime) -> bool:
        if movie.release_date is None:
            return False
        return movie.release_date > now - timedelta(
            days=settings.downloads.subscription_search_fresh_days
        )

    @classmethod
    def candidate_condition(cls, *, now: datetime):
        state = Movie.subscription_search_state
        return state.not_in((STATE_RUNNING, STATE_EXHAUSTED)) & (
            (state != STATE_FAILED_RETRYABLE)
            | Movie.subscription_search_next_retry_at.is_null(True)
            | (Movie.subscription_search_next_retry_at <= now)
        )

    @staticmethod
    def begin_attempt(movie_id: int) -> Movie | None:
        now = utc_now_for_db()
        updated = (
            Movie.update(
                subscription_search_state=STATE_RUNNING,
                subscription_search_last_attempted_at=now,
                subscription_search_next_retry_at=None,
            )
            .where(Movie.id == movie_id)
            .execute()
        )
        return Movie.get_or_none(Movie.id == movie_id) if updated else None

    @staticmethod
    def mark_succeeded(movie_id: int) -> None:
        Movie.update(
            subscription_search_state=STATE_SUCCEEDED,
            subscription_search_attempt_count=0,
            subscription_search_next_retry_at=None,
            subscription_search_error_code=None,
            subscription_search_last_error=None,
            subscription_search_last_error_at=None,
            subscription_search_last_succeeded_at=utc_now_for_db(),
        ).where(Movie.id == movie_id).execute()

    @classmethod
    def mark_failed(cls, movie: Movie, error: SubscriptionSearchError) -> str:
        now = utc_now_for_db()
        attempt_count = movie.subscription_search_attempt_count
        state = STATE_FAILED_RETRYABLE
        if error.consumes_budget and not cls.is_fresh(movie, now=now):
            attempt_count += 1
            if attempt_count >= cls.stale_attempt_limit():
                state = STATE_EXHAUSTED
        Movie.update(
            subscription_search_state=state,
            subscription_search_attempt_count=attempt_count,
            subscription_search_next_retry_at=None,
            subscription_search_error_code=error.code,
            subscription_search_last_error=str(error),
            subscription_search_last_error_at=now,
        ).where(Movie.id == movie.id).execute()
        return state

    @classmethod
    def reset(
        cls, movie_ids: list[int] | None = None, *, media_replacement: bool = False
    ) -> int:
        updates = cls.reset_updates()
        if media_replacement:
            updates["media_replacement_pending"] = True
        query = Movie.update(**updates).where(Movie.is_subscribed == True)
        if movie_ids:
            query = query.where(Movie.id.in_(list(dict.fromkeys(movie_ids))))
        else:
            query = query.where(Movie.subscription_search_state == STATE_EXHAUSTED)
        return query.execute()

    @staticmethod
    def recover_interrupted_running_movies() -> int:
        return (
            Movie.update(
                subscription_search_state=STATE_FAILED_RETRYABLE,
                subscription_search_next_retry_at=None,
                subscription_search_error_code="task_interrupted",
                subscription_search_last_error=INTERRUPTED_ERROR_MESSAGE,
                subscription_search_last_error_at=utc_now_for_db(),
            )
            .where(Movie.subscription_search_state == STATE_RUNNING)
            .execute()
        )


class MovieSubscriptionService:
    SUBSCRIPTION_SKIP_MOVIE_NOT_FOUND = "movie_not_found"
    SUBSCRIPTION_SKIP_HAS_MEDIA = "has_media"
    SUBSCRIPTION_SKIP_BLACKLISTED = "blacklisted"

    SORT_EXPRESSIONS = {
        MovieSubscriptionSort.SUBSCRIBED_AT_DESC: (Movie.subscribed_at, "desc"),
        MovieSubscriptionSort.SUBSCRIBED_AT_ASC: (Movie.subscribed_at, "asc"),
        MovieSubscriptionSort.RELEASE_DATE_DESC: (Movie.release_date, "desc"),
        MovieSubscriptionSort.RELEASE_DATE_ASC: (Movie.release_date, "asc"),
        MovieSubscriptionSort.LAST_SEARCHED_AT_DESC: (
            Movie.subscription_search_last_attempted_at,
            "desc",
        ),
        MovieSubscriptionSort.LAST_SEARCHED_AT_ASC: (
            Movie.subscription_search_last_attempted_at,
            "asc",
        ),
        MovieSubscriptionSort.ATTEMPT_COUNT_DESC: (
            Movie.subscription_search_attempt_count,
            "desc",
        ),
    }

    @staticmethod
    def _require_movie(movie_number: str) -> Movie:
        return require_record(
            Movie,
            Movie.movie_number == movie_number,
            error_code="movie_not_found",
            error_message="影片不存在",
            error_details={"movie_number": movie_number},
        )

    # ------------------------------------------------------------------ 写操作

    @classmethod
    def set_subscription(cls, movie_number: str, subscribed: bool) -> None:
        movie = cls._require_movie(movie_number)
        if subscribed and movie.is_blacklisted:
            raise ApiError(
                409,
                "movie_is_blacklisted",
                "影片已在黑名单中，请先解除黑名单",
                {"movie_number": movie.movie_number},
            )
        was_subscribed = bool(movie.is_subscribed)
        movie.is_subscribed = subscribed
        if subscribed:
            if not was_subscribed or movie.subscribed_at is None:
                movie.subscribed_at = utc_now_for_db()
                MovieSubscriptionSearchStateService.reset_movie_instance(movie)
        else:
            movie.subscribed_at = None
        movie.save(
            only=[
                Movie.is_subscribed,
                Movie.subscribed_at,
                *MovieSubscriptionSearchStateService.STATE_FIELDS,
            ]
        )

    @classmethod
    def unsubscribe_movie(cls, movie_number: str) -> None:
        movie = cls._require_movie(movie_number)
        media_count = Media.select(Media.id).where(Media.movie == movie).count()
        if media_count:
            raise ApiError(
                409,
                "movie_subscription_has_media",
                "影片存在媒体文件，无法取消订阅",
                {"movie_number": movie_number, "media_count": media_count},
            )
        movie.is_subscribed = False
        movie.subscribed_at = None
        movie.save(only=[Movie.is_subscribed, Movie.subscribed_at])

    @classmethod
    def batch_set_subscription(
        cls, movie_numbers: list[str]
    ) -> MovieSubscriptionBatchResponse:
        requested_count = len(movie_numbers)
        ordered_keys, display_by_key = dedup_movie_number_keys(movie_numbers)
        if not ordered_keys:
            return MovieSubscriptionBatchResponse(
                requested_count=requested_count, updated_count=0
            )

        matched_movies = list(
            Movie.select().where(fn.UPPER(Movie.movie_number).in_(ordered_keys))
        )
        matched_keys = {movie.movie_number.strip().upper() for movie in matched_movies}
        skipped = [
            MovieSubscriptionSkippedItem(
                movie_number=display_by_key[key],
                reason=cls.SUBSCRIPTION_SKIP_MOVIE_NOT_FOUND,
            )
            for key in ordered_keys
            if key not in matched_keys
        ]
        skipped.extend(
            MovieSubscriptionSkippedItem(
                movie_number=movie.movie_number,
                reason=cls.SUBSCRIPTION_SKIP_BLACKLISTED,
            )
            for movie in matched_movies
            if movie.is_blacklisted
        )

        eligible = [movie for movie in matched_movies if not movie.is_blacklisted]
        reset_ids = [
            movie.id
            for movie in eligible
            if not movie.is_subscribed or movie.subscribed_at is None
        ]
        if reset_ids:
            now = utc_now_for_db()
            with get_database().atomic():
                Movie.update(
                    is_subscribed=True,
                    subscribed_at=now,
                    **MovieSubscriptionSearchStateService.reset_updates(),
                ).where(Movie.id.in_(reset_ids)).execute()

        return MovieSubscriptionBatchResponse(
            requested_count=requested_count,
            updated_count=len(eligible),
            skipped_count=len(skipped),
            skipped=skipped,
        )

    @classmethod
    def batch_unsubscribe_movies(
        cls, movie_numbers: list[str]
    ) -> MovieSubscriptionBatchResponse:
        requested_count = len(movie_numbers)
        ordered_keys, display_by_key = dedup_movie_number_keys(movie_numbers)
        if not ordered_keys:
            return MovieSubscriptionBatchResponse(
                requested_count=requested_count, updated_count=0
            )

        matched_movies = list(
            Movie.select().where(fn.UPPER(Movie.movie_number).in_(ordered_keys))
        )
        matched_keys = {movie.movie_number.strip().upper() for movie in matched_movies}
        skipped = [
            MovieSubscriptionSkippedItem(
                movie_number=display_by_key[key],
                reason=cls.SUBSCRIPTION_SKIP_MOVIE_NOT_FOUND,
            )
            for key in ordered_keys
            if key not in matched_keys
        ]

        # Media.movie 外键对应 movie_number 字符串列，in_ 必须传番号列表。
        matched_numbers = [movie.movie_number for movie in matched_movies]
        numbers_with_media = (
            {
                row[0]
                for row in Media.select(Media.movie)
                .where(Media.movie.in_(matched_numbers))
                .distinct()
                .tuples()
            }
            if matched_numbers
            else set()
        )

        ids_to_unsubscribe: list[int] = []
        for movie in matched_movies:
            if movie.movie_number in numbers_with_media:
                skipped.append(
                    MovieSubscriptionSkippedItem(
                        movie_number=movie.movie_number,
                        reason=cls.SUBSCRIPTION_SKIP_HAS_MEDIA,
                    )
                )
            else:
                ids_to_unsubscribe.append(movie.id)

        if ids_to_unsubscribe:
            with get_database().atomic():
                Movie.update(is_subscribed=False, subscribed_at=None).where(
                    Movie.id.in_(ids_to_unsubscribe)
                ).execute()

        return MovieSubscriptionBatchResponse(
            requested_count=requested_count,
            updated_count=len(ids_to_unsubscribe),
            skipped_count=len(skipped),
            skipped=skipped,
        )

    # ------------------------------------------------------------------ 查询

    @classmethod
    def _status_expression(cls):
        """订阅状态的唯一 SQL 定义：筛选、计数与展示共用同一 CASE 表达式。"""
        return Case(
            None,
            (
                (media_exists_expression(), MovieSubscriptionStatus.IMPORTED.value),
                (
                    unfinished_import_download_task_exists_expression(),
                    MovieSubscriptionStatus.DOWNLOADING.value,
                ),
                (
                    active_download_task_exists_expression(),
                    MovieSubscriptionStatus.IMPORT_FAILED.value,
                ),
                (
                    Movie.subscription_search_state == STATE_EXHAUSTED,
                    MovieSubscriptionStatus.EXHAUSTED.value,
                ),
                (
                    (Movie.subscription_search_state == STATE_FAILED_RETRYABLE)
                    & (
                        Movie.subscription_search_error_code.is_null(True)
                        | (
                            (Movie.subscription_search_error_code != ERROR_CODE_NO_CANDIDATE)
                            & (
                                Movie.subscription_search_error_code
                                != ERROR_CODE_FILTERED_BY_POLICY
                            )
                        )
                    ),
                    MovieSubscriptionStatus.FAILED.value,
                ),
                (
                    Movie.subscription_search_last_attempted_at.is_null(False),
                    MovieSubscriptionStatus.MISSING.value,
                ),
            ),
            MovieSubscriptionStatus.PENDING.value,
        )

    @classmethod
    def _base_query(cls, *selections):
        return Movie.select(*selections).where(Movie.is_subscribed == True)

    @classmethod
    def _resolve_sort(cls, sort: MovieSubscriptionSort) -> list:
        sort_field, direction = cls.SORT_EXPRESSIONS[sort]
        return build_ordered_expressions(
            sort_field, direction, nullable=True, tie_breaker=Movie.id
        )

    @classmethod
    def list_subscriptions(
        cls,
        *,
        page: int = 1,
        page_size: int = 20,
        status: MovieSubscriptionStatus = MovieSubscriptionStatus.ALL,
        sort: MovieSubscriptionSort = MovieSubscriptionSort.SUBSCRIBED_AT_DESC,
        search: str | None = None,
    ) -> PageResponse[MovieSubscriptionListItemResource]:
        validate_page(page, page_size, error_code="invalid_movie_subscription_filter")
        now = utc_now_for_db()
        status_expression = cls._status_expression()
        query = cls._base_query(Movie.id, status_expression.alias("status"))
        if status != MovieSubscriptionStatus.ALL:
            query = query.where(status_expression == status.value)

        normalized_search = (search or "").strip()
        if normalized_search:
            keyword = f"%{normalized_search}%"
            query = query.where((Movie.movie_number**keyword) | (Movie.title**keyword))

        total = query.count()
        rows = list(
            query.order_by(*cls._resolve_sort(sort))
            .offset((page - 1) * page_size)
            .limit(page_size)
            .tuples()
        )
        status_by_movie_id = {row[0]: row[1] for row in rows}
        return PageResponse[MovieSubscriptionListItemResource](
            items=cls._build_items(
                [row[0] for row in rows], status_by_movie_id=status_by_movie_id, now=now
            ),
            page=page,
            page_size=page_size,
            total=total,
        )

    @classmethod
    def count_by_status(cls) -> MovieSubscriptionStatusCountsResource:
        status_expression = cls._status_expression()
        rows = (
            cls._base_query(status_expression.alias("status"), fn.COUNT(Movie.id))
            .group_by(status_expression)
            .tuples()
        )
        counts = {status_value: int(total or 0) for status_value, total in rows}
        return MovieSubscriptionStatusCountsResource(
            total=sum(counts.values()),
            **{
                status.value: counts.get(status.value, 0)
                for status in MovieSubscriptionStatus
                if status != MovieSubscriptionStatus.ALL
            },
        )

    @classmethod
    def get_subscription(
        cls, movie_id: int
    ) -> MovieSubscriptionListItemResource | None:
        status_expression = cls._status_expression()
        rows = list(
            cls._base_query(Movie.id, status_expression.alias("status"))
            .where(Movie.id == movie_id)
            .limit(1)
            .tuples()
        )
        if not rows:
            return None
        movie_id, status = rows[0]
        return cls._build_items(
            [movie_id], status_by_movie_id={movie_id: status}, now=utc_now_for_db()
        )[0]

    @classmethod
    def _build_items(
        cls,
        movie_ids: list[int],
        *,
        status_by_movie_id: dict[int, str],
        now,
    ) -> list[MovieSubscriptionListItemResource]:
        if not movie_ids:
            return []
        movies = {
            movie.id: movie for movie in Movie.select().where(Movie.id.in_(movie_ids))
        }
        ordered_movies = [
            movies[movie_id] for movie_id in movie_ids if movie_id in movies
        ]
        image_ids = {
            image_id
            for movie in ordered_movies
            for image_id in (movie.cover_image_id, movie.thin_cover_image_id)
            if image_id
        }
        cover_images = (
            {
                image.id: ImageResource.from_peewee_model(image)
                for image in Image.select().where(Image.id.in_(list(image_ids)))
            }
            if image_ids
            else {}
        )
        movie_numbers = [movie.movie_number for movie in ordered_movies]
        media_counts = count_by_owner(Media, Media.movie, movie_numbers)
        failed_task_counts = count_by_owner(
            DownloadTask,
            DownloadTask.movie,
            movie_numbers,
            DownloadTask.state == "failed",
        )
        import_status_by_movie = cls._latest_import_status(movie_numbers)
        attempt_limit = MovieSubscriptionSearchStateService.stale_attempt_limit()
        return [
            MovieSubscriptionListItemResource(
                movie_id=movie.id,
                movie_number=movie.movie_number,
                title=movie.title,
                cover_image=cover_images.get(movie.cover_image_id),
                thin_cover_image=cover_images.get(movie.thin_cover_image_id),
                release_date=movie.release_date,
                subscribed_at=movie.subscribed_at,
                status=status_by_movie_id[movie.id],
                is_fresh=MovieSubscriptionSearchStateService.is_fresh(movie, now=now),
                attempt_count=movie.subscription_search_attempt_count,
                attempt_limit=attempt_limit,
                last_searched_at=movie.subscription_search_last_attempted_at,
                last_error_code=movie.subscription_search_error_code,
                last_error=movie.subscription_search_last_error,
                import_status=import_status_by_movie.get(movie.movie_number),
                dead_download_task_count=failed_task_counts.get(movie.movie_number, 0),
                media_count=media_counts.get(movie.movie_number, 0),
            )
            for movie in ordered_movies
        ]

    @staticmethod
    def _latest_import_status(movie_numbers: list[str]) -> dict[str, str]:
        if not movie_numbers:
            return {}
        statuses: dict[str, str] = {}
        tasks = (
            DownloadTask.select(DownloadTask.movie, DownloadTask.import_status)
            .where(
                DownloadTask.movie.in_(movie_numbers),
                DownloadTask.state.in_(("queued", "downloading", "completed")),
            )
            .order_by(
                DownloadTask.movie,
                DownloadTask.created_at.desc(),
                DownloadTask.id.desc(),
            )
            .tuples()
        )
        for movie_number, import_status in tasks:
            statuses.setdefault(movie_number, import_status)
        return statuses
