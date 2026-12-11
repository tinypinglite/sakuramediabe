from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import peewee
from loguru import logger

from src.common.errors import ApiError
from src.common.movie_numbers import (
    movie_number_lookup_values,
    normalize_movie_number,
)
from src.common.runtime_time import utc_now_for_db
from src.i18n.text import resolve_text
from src.model import Movie, RankingItem, get_database
from src.schema.catalog.movies import MovieRankingResource
from src.schema.discovery import (
    RankedMovieListItemResource,
    RankingBoardItemsResource,
    RankingBoardResource,
    RankingSourceResource,
)
from src.service.catalog.movie_metadata_service import CatalogImportService
from src.service.catalog.movie_query_service import load_movie_cards_by_ids
from src.service.catalog.plugin_sources import MetadataSourceService
from src.service.helpers import (
    apply_numeric_range_filters,
    emit_progress,
    resolve_sort_expression,
)


@dataclass(frozen=True)
class RankingBoardDefinition:
    key: str
    name: str
    supported_periods: tuple[str, ...] = ()
    default_period: str | None = None
    # 抓取前回调：(period, 该 board+period 是否已有数据) -> 是否抓。
    should_fetch: Callable[[str, bool], bool] | None = None
    # 动态周期提供者（如 top250 年份逐年滚动）；优先于 supported_periods。
    supported_periods_provider: Callable[[], tuple[str, ...]] | None = None
    # 番号抓取回调；由插件提供，宿主只负责编排与写库。
    fetch_numbers: Callable[[str], list[str]] | None = None
    # 可选多语言榜单名；缺失时回退 name。宿主在读取时解析。
    name_i18n: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RankingSourceDefinition:
    key: str
    name: str
    boards: tuple[RankingBoardDefinition, ...]
    # 来源归属插件 ID（内建来源为 None），仅用于 API 展示归属。
    plugin_id: str | None = None
    # 可选多语言来源名；缺失时回退 name。宿主在读取时解析。
    name_i18n: dict[str, str] = field(default_factory=dict)

    def board_by_key(self, board_key: str) -> RankingBoardDefinition | None:
        for board in self.boards:
            if board.key == board_key:
                return board
        return None


def board_supported_periods(board: RankingBoardDefinition) -> tuple[str, ...]:
    # 动态周期提供者优先；否则用静态 supported_periods。
    if board.supported_periods_provider is not None:
        return tuple(board.supported_periods_provider())
    return board.supported_periods


# 排行榜来源注册表：宿主不内置任何来源，全部由插件在启动时合并进来。
RANKING_SOURCES: dict[str, RankingSourceDefinition] = {}
# source_key -> plugin_id 归属表：插件只能同步自己声明的来源。
RANKING_SOURCE_OWNERS: dict[str, str] = {}

# 榜单条目允许的排序字段：rank 来自榜单本身，其余取自 Movie。
RANKING_BOARD_ITEMS_SORT_FIELD_MAP = {
    "rank": RankingItem.rank,
    "heat": Movie.heat,
}


def register_plugin_ranking_sources(
    sources: list[RankingSourceDefinition],
    owners: dict[str, str],
) -> None:
    """整体重建排行榜注册表与归属表；只由 scheduler adapter 调用。"""
    merged = {source.key: source for source in sources}
    RANKING_SOURCES.clear()
    RANKING_SOURCES.update(merged)
    RANKING_SOURCE_OWNERS.clear()
    RANKING_SOURCE_OWNERS.update(owners)


def _require_source(source_key: str) -> RankingSourceDefinition:
    source = RANKING_SOURCES.get(source_key)
    if source is None:
        raise ApiError(
            404,
            "ranking_source_not_found",
            "排行榜来源不存在",
            {"source_key": source_key},
        )
    return source


def _require_board(source_key: str, board_key: str) -> RankingBoardDefinition:
    source = _require_source(source_key)
    board = source.board_by_key(board_key)
    if board is None:
        raise ApiError(
            404,
            "ranking_board_not_found",
            "排行榜不存在",
            {"source_key": source_key, "board_key": board_key},
        )
    return board


def _resolve_period(board: RankingBoardDefinition, period: str | None) -> str:
    normalized_period = (period or "").strip().lower()
    supported_periods = board_supported_periods(board)
    if supported_periods:
        if not normalized_period:
            raise ApiError(
                422,
                "invalid_ranking_period",
                "period is required for this board",
                {"period": period},
            )
        if normalized_period not in supported_periods:
            raise ApiError(
                422,
                "invalid_ranking_period",
                "period is not supported",
                {
                    "period": period,
                    "supported_periods": list(supported_periods),
                },
            )
        return normalized_period
    if normalized_period:
        raise ApiError(
            422,
            "invalid_ranking_period",
            "period is not supported for this board",
            {"period": period},
        )
    return ""


def _build_board_items_sort(sort: str | None) -> list:
    """解析 ``field:direction`` 排序表达式；默认按榜单排名升序。"""
    return list(
        resolve_sort_expression(
            sort,
            RANKING_BOARD_ITEMS_SORT_FIELD_MAP,
            error_code="invalid_ranking_filter",
            tie_breaker=RankingItem.rank,
            default=[RankingItem.rank.asc()],
            extra_sort_builders={
                "rank": lambda _field, direction: [
                    RankingItem.rank.asc()
                    if direction == "asc"
                    else RankingItem.rank.desc()
                ]
            },
        )
    )


def list_movie_rankings(movie_id: int) -> list[MovieRankingResource]:
    """返回影片当前的全部上榜记录；未注册来源/榜单的残留数据不对外暴露。"""
    rows = list(
        RankingItem.select()
        .where(RankingItem.movie == movie_id)
        .order_by(
            RankingItem.source_key,
            RankingItem.board_key,
            RankingItem.period,
            RankingItem.rank,
        )
    )
    rankings: list[MovieRankingResource] = []
    for row in rows:
        source = RANKING_SOURCES.get(row.source_key)
        if source is None:
            continue
        board = source.board_by_key(row.board_key)
        if board is None:
            continue
        rankings.append(
            MovieRankingResource(
                source_key=source.key,
                source_name=resolve_text(source.name, source.name_i18n),
                board_key=board.key,
                board_name=resolve_text(board.name, board.name_i18n),
                period=row.period,
                rank=row.rank,
            )
        )
    return rankings


def list_sources() -> list[RankingSourceResource]:
    return [
        RankingSourceResource(
            source_key=source.key,
            name=resolve_text(source.name, source.name_i18n),
            plugin_id=source.plugin_id,
        )
        for source in RANKING_SOURCES.values()
    ]


def list_boards(source_key: str) -> list[RankingBoardResource]:
    source = _require_source(source_key)
    return [
        RankingBoardResource(
            source_key=source.key,
            board_key=board.key,
            name=resolve_text(board.name, board.name_i18n),
            supported_periods=list(board_supported_periods(board)),
            default_period=board.default_period,
        )
        for board in source.boards
    ]


def list_board_items(
    source_key: str,
    board_key: str,
    period: str | None,
    page: int = 1,
    page_size: int = 20,
    sort: str | None = None,
    heat_min: int | None = None,
    heat_max: int | None = None,
) -> RankingBoardItemsResource:
    board = _require_board(source_key, board_key)
    normalized_period = _resolve_period(board, period)
    safe_page = max(int(page), 1)
    safe_page_size = max(int(page_size), 1)
    start = (safe_page - 1) * safe_page_size

    order_expressions = _build_board_items_sort(sort)
    base_query = (
        RankingItem.select()
        .join(Movie, on=(RankingItem.movie == Movie.id))
        .where(
            RankingItem.source_key == source_key,
            RankingItem.board_key == board_key,
            RankingItem.period == normalized_period,
            Movie.is_blacklisted == False,
        )
    )
    base_query = apply_numeric_range_filters(
        base_query,
        (("heat", Movie.heat, heat_min, heat_max),),
        error_code="invalid_ranking_filter",
    )
    base_query = base_query.order_by(*order_expressions)
    total = base_query.count()
    # 该榜单+周期整批的抓取时间（整榜删旧插新，全批一致），与分页无关
    synced_at = (
        RankingItem.select(peewee.fn.MAX(RankingItem.updated_at))
        .where(
            RankingItem.source_key == source_key,
            RankingItem.board_key == board_key,
            RankingItem.period == normalized_period,
        )
        .scalar()
    )
    ranking_rows = list(base_query.offset(start).limit(safe_page_size))
    if not ranking_rows:
        return RankingBoardItemsResource(
            items=[],
            page=safe_page,
            page_size=safe_page_size,
            total=total,
            synced_at=synced_at,
        )

    movies_by_id = load_movie_cards_by_ids([item.movie_id for item in ranking_rows])

    items: list[RankedMovieListItemResource] = []
    for ranking_row in ranking_rows:
        movie_item = movies_by_id.get(ranking_row.movie_id)
        if movie_item is None:
            continue
        items.append(
            RankedMovieListItemResource.model_validate(
                {
                    **movie_item.model_dump(),
                    "rank": ranking_row.rank,
                }
            )
        )
    return RankingBoardItemsResource(
        items=items,
        page=safe_page,
        page_size=safe_page_size,
        total=total,
        synced_at=synced_at,
    )


def _get_rank_numbers(*, board: RankingBoardDefinition, period: str) -> list[str]:
    if board.fetch_numbers is None:
        raise ValueError(f"ranking board 缺少 fetch_numbers: {board.key}")
    numbers = board.fetch_numbers(period)
    if not isinstance(numbers, list) or not all(
        isinstance(number, str) for number in numbers
    ):
        raise ValueError(
            f"fetch_numbers 必须返回 list[str]: board={board.key} "
            f"got={type(numbers)}"
        )
    return numbers


def _replace_scope_items(
    source_key: str,
    board_key: str,
    period: str,
    rows: list[dict[str, Any]],
) -> int:
    with get_database().atomic():
        RankingItem.delete().where(
            RankingItem.source_key == source_key,
            RankingItem.board_key == board_key,
            RankingItem.period == period,
        ).execute()
        if not rows:
            return 0
        RankingItem.insert_many(rows).execute()
        return len(rows)


def _format_target_label(
    source: RankingSourceDefinition,
    board: RankingBoardDefinition,
    period: str,
) -> str:
    source_name = resolve_text(source.name, source.name_i18n)
    board_name = resolve_text(board.name, board.name_i18n)
    if period:
        return f"{source_name} · {board_name} ({period})"
    return f"{source_name} · {board_name}"


def _sync_board_period(
    *,
    source: RankingSourceDefinition,
    board: RankingBoardDefinition,
    normalized_period: str,
    on_progress: Callable[..., None] | None = None,
) -> dict[str, int | str]:
    now = utc_now_for_db()
    if on_progress is not None:
        on_progress(
            "fetching",
            processed=0,
            total=0,
            local_hit=0,
            imported=0,
            skipped=0,
            stored=0,
        )
    movie_numbers = _get_rank_numbers(board=board, period=normalized_period)
    total_movies = len(movie_numbers)

    # 批量查本地已有影片：榜单上大多数番号都已入库，命中后直接复用 Movie.id 写榜单条目，
    # 避免逐部走元数据插件。watched/want/comment/score 等会变化的互动字段由
    # 对应的来源插件任务负责刷新，排行榜任务不再重复拉详情。
    existing_movies: dict[str, Movie] = {}
    if movie_numbers:
        # 榜单源与元数据插件可能使用不同番号形态（如 FC2-* / FC2-PPV-*），
        # 用归一化 key 命中本地影片，避免同一部影片反复走元数据导入链。
        lookup_values = sorted(
            {
                candidate.upper()
                for movie_number in movie_numbers
                for candidate in movie_number_lookup_values(movie_number)
            }
        )
        if lookup_values:
            existing_movies = {
                normalize_movie_number(movie.movie_number) or movie.movie_number: movie
                for movie in Movie.select(
                    Movie.id, Movie.movie_number, Movie.metadata_source
                ).where(peewee.fn.UPPER(Movie.movie_number).in_(lookup_values))
            }

    if on_progress is not None and total_movies > 0:
        on_progress(
            "syncing",
            processed=0,
            total=total_movies,
            local_hit=0,
            imported=0,
            skipped=0,
            stored=0,
        )

    local_hit_count = 0
    imported_count = 0
    skipped_count = 0
    insert_rows: list[dict[str, Any]] = []
    import_service: CatalogImportService | None = None
    try:
        for rank, movie_number in enumerate(movie_numbers, start=1):
            movie = existing_movies.get(
                normalize_movie_number(movie_number) or movie_number
            )
            if movie is None:
                try:
                    if import_service is None:
                        import_service = CatalogImportService()
                    with MetadataSourceService.fetch(movie_number) as outcome:
                        movie, _created = import_service.import_movie(
                            outcome.detail, outcome.source
                        )
                except Exception as exc:
                    skipped_count += 1
                    logger.warning(
                        "Ranking sync item skipped source_key={} board_key={} period={} rank={} movie_number={} detail={}",
                        source.key,
                        board.key,
                        normalized_period,
                        rank,
                        movie_number,
                        exc,
                    )
                else:
                    imported_count += 1
            else:
                local_hit_count += 1

            if movie is not None:
                insert_rows.append(
                    {
                        "source_key": source.key,
                        "board_key": board.key,
                        "period": normalized_period,
                        "rank": rank,
                        "movie_number": movie.movie_number,
                        "movie": movie.id,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            if on_progress is not None:
                on_progress(
                    "syncing",
                    processed=rank,
                    total=total_movies,
                    local_hit=local_hit_count,
                    imported=imported_count,
                    skipped=skipped_count,
                    stored=0,
                )
    finally:
        if import_service is not None:
            import_service.close()

    stored_count = _replace_scope_items(
        source_key=source.key,
        board_key=board.key,
        period=normalized_period,
        rows=insert_rows,
    )
    if on_progress is not None:
        on_progress(
            "synced",
            processed=total_movies,
            total=total_movies,
            local_hit=local_hit_count,
            imported=imported_count,
            skipped=skipped_count,
            stored=stored_count,
        )
    return {
        "source_key": source.key,
        "board_key": board.key,
        "period": normalized_period,
        "fetched_numbers": total_movies,
        "imported_movies": imported_count,
        "local_hit_movies": local_hit_count,
        "skipped_movies": skipped_count,
        "stored_items": stored_count,
    }


def sync_board_period(
    source_key: str,
    board_key: str,
    period: str | None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, int | str]:
    source = _require_source(source_key)
    board = _require_board(source_key, board_key)
    normalized_period = _resolve_period(board, period)
    target_label = _format_target_label(source, board, normalized_period)

    def on_progress(
        stage: str,
        *,
        processed: int,
        total: int,
        local_hit: int,
        imported: int,
        skipped: int,
        stored: int,
    ) -> None:
        summary_patch = {
            "source_key": source_key,
            "board_key": board_key,
            "period": normalized_period,
            "fetched_numbers": total,
            "imported_movies": imported,
            "local_hit_movies": local_hit,
            "skipped_movies": skipped,
            "stored_items": stored,
        }
        if stage == "fetching":
            emit_progress(
                progress_callback,
                current=0,
                total=0,
                text_key="tasks.ranking_sync.progress.board_fetching",
                text_params={"target": target_label},
                summary_patch=summary_patch,
                force=True,
            )
            return
        if stage == "syncing":
            emit_progress(
                progress_callback,
                current=processed,
                total=total,
                text_key="tasks.ranking_sync.progress.board_syncing_movies",
                text_params={
                    "target": target_label,
                    "movie_current": processed,
                    "movie_total": total,
                    "local_hit_movies": local_hit,
                    "imported_movies": imported,
                    "skipped_movies": skipped,
                },
                summary_patch=summary_patch,
            )
            return
        emit_progress(
            progress_callback,
            current=total,
            total=total,
            text_key="tasks.ranking_sync.progress.board_synced",
            text_params={
                "target": target_label,
                "stored_items": stored,
                "local_hit_movies": local_hit,
                "imported_movies": imported,
                "skipped_movies": skipped,
            },
            summary_patch=summary_patch,
            force=True,
        )

    return _sync_board_period(
        source=source,
        board=board,
        normalized_period=normalized_period,
        on_progress=on_progress if progress_callback is not None else None,
    )


def _scope_has_items(source_key: str, board_key: str, period: str) -> bool:
    return (
        RankingItem.select()
        .where(
            RankingItem.source_key == source_key,
            RankingItem.board_key == board_key,
            RankingItem.period == period,
        )
        .exists()
    )


def _iter_sync_targets(
    source_keys: tuple[str, ...] | None = None,
) -> list[tuple[RankingSourceDefinition, RankingBoardDefinition, str]]:
    # 收敛出本次真正要同步的目标：
    #   should_fetch(period, has_items) 返回 False 则跳过；
    #   账号是否配置、历史年份是否已抓过等前置判断全部由插件回调表达。
    targets: list[tuple[RankingSourceDefinition, RankingBoardDefinition, str]] = []
    for source in RANKING_SOURCES.values():
        if source_keys is not None and source.key not in source_keys:
            continue
        for board in source.boards:
            for period in board_supported_periods(board) or ("",):
                if (
                    board.should_fetch is not None
                    and not board.should_fetch(
                        period,
                        _scope_has_items(source.key, board.key, period),
                    )
                ):
                    continue
                targets.append((source, board, period))
    return targets


def sync_all_rankings(
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    source_keys: tuple[str, ...] | None = None,
) -> dict[str, int]:
    targets = _iter_sync_targets(source_keys=source_keys)
    stats = {
        "total_targets": len(targets),
        "success_targets": 0,
        "failed_targets": 0,
        "fetched_numbers": 0,
        "imported_movies": 0,
        "local_hit_movies": 0,
        "skipped_movies": 0,
        "stored_items": 0,
    }
    total_targets = len(targets)
    if total_targets == 0:
        emit_progress(
            progress_callback,
            current=0,
            total=0,
            text_key="tasks.ranking_sync.progress.starting",
            summary_patch=dict(stats),
            force=True,
        )
        return stats

    completed_targets = 0
    for source, board, period in targets:
        target_label = _format_target_label(source, board, period)

        def on_board_progress(
            stage: str,
            *,
            processed: int,
            total: int,
            local_hit: int,
            imported: int,
            skipped: int,
            stored: int,
            _target_label: str = target_label,
            _completed_targets: int = completed_targets,
        ) -> None:
            if stage == "synced":
                # 目标级完成计数和文案统一在 _sync_board_period 返回后上报。
                return
            cumulative = {
                **stats,
                "fetched_numbers": stats["fetched_numbers"] + total,
                "imported_movies": stats["imported_movies"] + imported,
                "local_hit_movies": stats["local_hit_movies"] + local_hit,
                "skipped_movies": stats["skipped_movies"] + skipped,
            }
            if stage == "fetching":
                # 拉榜前强制落库，避免限流或慢请求等待期间界面停留在上一个目标。
                emit_progress(
                    progress_callback,
                    current=_completed_targets,
                    total=total_targets,
                    text_key="tasks.ranking_sync.progress.fetching",
                    text_params={
                        "target": _target_label,
                        "success_targets": stats["success_targets"],
                        "failed_targets": stats["failed_targets"],
                    },
                    summary_patch=cumulative,
                    force=True,
                )
                return
            emit_progress(
                progress_callback,
                current=_completed_targets,
                total=total_targets,
                text_key="tasks.ranking_sync.progress.syncing_movies",
                text_params={
                    "target": _target_label,
                    "movie_current": processed,
                    "movie_total": total,
                    "imported_movies": cumulative["imported_movies"],
                    "success_targets": stats["success_targets"],
                    "failed_targets": stats["failed_targets"],
                },
                summary_patch=cumulative,
            )

        try:
            target_stats = _sync_board_period(
                source=source,
                board=board,
                normalized_period=_resolve_period(board, period),
                on_progress=(
                    on_board_progress if progress_callback is not None else None
                ),
            )
        except Exception as exc:
            stats["failed_targets"] += 1
            logger.warning(
                "Ranking sync target failed source_key={} board_key={} period={} detail={}",
                source.key,
                board.key,
                period,
                exc,
            )
            completed_targets += 1
            emit_progress(
                progress_callback,
                current=completed_targets,
                total=total_targets,
                text_key="tasks.ranking_sync.progress.failed",
                text_params={
                    "target": target_label,
                    "success_targets": stats["success_targets"],
                    "failed_targets": stats["failed_targets"],
                },
                summary_patch=dict(stats),
            )
            continue
        stats["success_targets"] += 1
        stats["fetched_numbers"] += int(target_stats["fetched_numbers"])
        stats["imported_movies"] += int(target_stats["imported_movies"])
        stats["local_hit_movies"] += int(target_stats["local_hit_movies"])
        stats["skipped_movies"] += int(target_stats["skipped_movies"])
        stats["stored_items"] += int(target_stats["stored_items"])
        completed_targets += 1
        emit_progress(
            progress_callback,
            current=completed_targets,
            total=total_targets,
            text_key="tasks.ranking_sync.progress.synced",
            text_params={
                "target": target_label,
                "stored_items": int(target_stats["stored_items"]),
                "success_targets": stats["success_targets"],
                "failed_targets": stats["failed_targets"],
            },
            summary_patch=dict(stats),
        )
    return stats
