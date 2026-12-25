"""统一后台任务注册表与显式插件引导。

内建任务与队列任务作为纯静态声明存在；插件不再在模块 import 阶段偷偷加载，
改由进程入口（服务 lifespan / CLI aps 子命令）显式调用 ``bootstrap_plugins()``。
"""

from __future__ import annotations

from threading import RLock
from typing import Any

from loguru import logger

from src.config.config import settings
from src.plugins.contracts import PluginRegistration
from src.plugins.loader import PLUGIN_LOAD_ERRORS, load_enabled_plugins
from src.plugins.provider_protocol import refresh_media_provider_registry
from src.scheduler.contracts import JobDefinition
from src.scheduler.ranking_plugin_adapter import apply_plugin_ranking_sources
from src.service.catalog import (
    image_pack_service,
    movie_collection_rule_service,
    movie_stats_sync_service,
    movie_subscription_service,
    movie_translation_service,
    subscribed_actor_movie_sync_service,
    tag_service,
)
from src.service.catalog.plugin_sources import (
    MetadataSourceService,
    MovieReviewSourceService,
    MovieStatsSourceService,
)
from src.service.catalog.subscribed_actor_movie_sync_service import (
    ActorSubscriptionSyncParams,
    SingleActorSubscriptionSyncParams,
)
from src.service.discovery import (
    daily_recommendation_service,
    image_search_index_service,
    moment_recommendation_service,
    recommendation_service,
)
from src.service.playback import (
    external_scan_service,
    media_maintenance_service,
    media_point_claim_service,
    media_tag_service,
    media_thumbnail_service,
    strm_export_sync_service,
    unmatched_media_service,
)
from src.service.system import activity_cleanup_service
from src.service.system.activity.task_runs import register_cancellable_resolver
from src.service.system.plugin_test_service import PluginTestService
from src.service.system.task_queue_service import register_lane_resolver
from src.service.transfers.downloads import auto_download_service, sync_service

# ---------------------------------------------------------------------------
# 并发道定义
# ---------------------------------------------------------------------------

LANE_DEFAULT = "default"
LANE_IMPORT = "import"
LANE_TRANSFER = "transfer"
LANE_BATCH = "batch"
LANE_REDOWNLOAD = "redownload"
LANE_SCAN = "scan"

# batch / redownload 道各自单并发：避免长耗时批量重投堵死常规批量操作。
LANE_CONCURRENCY: dict[str, int] = {
    LANE_DEFAULT: 4,
    LANE_IMPORT: 2,
    LANE_TRANSFER: 1,
    LANE_BATCH: 1,
    LANE_REDOWNLOAD: 1,
    LANE_SCAN: 2,
}


# ---------------------------------------------------------------------------
# 队列专属任务处理器与恢复钩子
# ---------------------------------------------------------------------------


def _run_library_import(reporter, params: dict[str, Any]) -> dict:
    from src.service.transfers.imports import task_service as import_task_service

    result = import_task_service.execute(reporter, params)
    if isinstance(result, dict) and (
        int(result.get("imported_count") or 0) > 0
        or result.get("media_id") is not None
    ):
        from src.service.system.job_service import trigger_pipeline_job

        trigger_pipeline_job(
            JOB_REGISTRY_BY_KEY.get(
                media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY
            )
        )
    return result


def _run_external_library_scan(reporter, params: dict[str, Any]) -> dict[str, Any]:
    result = external_scan_service.execute_scan_task(reporter, params)
    if isinstance(result, dict) and int(result.get("matched_media_added") or 0) > 0:
        from src.service.system.job_service import trigger_pipeline_job

        trigger_pipeline_job(
            JOB_REGISTRY_BY_KEY.get(
                media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY
            )
        )
    return result


def _run_external_unmatched_retry(reporter, params: dict[str, Any]) -> dict[str, Any]:
    result = unmatched_media_service.execute_retry_task(reporter, params)
    if isinstance(result, dict) and int(result.get("matched_media_added") or 0) > 0:
        from src.service.system.job_service import trigger_pipeline_job

        trigger_pipeline_job(
            JOB_REGISTRY_BY_KEY.get(
                media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY
            )
        )
    return result


def _should_record_external_auto_scan_tick(result: Any) -> bool:
    return isinstance(result, dict) and int(result.get("queued_scans") or 0) > 0


def _run_download_task_sync(_reporter, _params: dict[str, Any]) -> dict[str, object]:
    result = sync_service.sync_all_clients()
    if int(result.get("completed_count") or 0) > 0:
        from src.service.system.job_service import trigger_pipeline_job

        trigger_pipeline_job(JOB_REGISTRY_BY_KEY.get("download_task_auto_import"))
    return result


def _run_media_thumbnail_generation(
    reporter, _params: dict[str, Any]
) -> dict[str, Any]:
    result = media_thumbnail_service.generate_pending_thumbnails(reporter=reporter)
    if isinstance(result, dict) and (
        int(result.get("generated_thumbnails") or 0) > 0
        or int(result.get("adopted_thumbnails") or 0) > 0
    ):
        from src.service.system.job_service import trigger_pipeline_job

        trigger_pipeline_job(JOB_REGISTRY_BY_KEY.get("image_search_index"))
    return result


def _should_record_download_task_sync(result: Any) -> bool:
    return isinstance(result, dict) and (
        int(result.get("state_changed_count") or 0) > 0
        or int(result.get("removed_count") or 0) > 0
        or int(result.get("failed_count") or 0) > 0
    )


def _should_record_download_auto_import(result: Any) -> bool:
    return isinstance(result, dict) and (
        int(result.get("queued_count") or 0) > 0
        or int(result.get("recovered_count") or 0) > 0
    )


def _recover_library_imports() -> dict[str, int]:
    from src.service.transfers.imports import task_service as import_task_service

    return import_task_service.recover_interrupted_downloads()


def _run_media_storage_transfer(reporter, params: dict[str, Any]) -> dict:
    from src.service.transfers import media_transfer_service

    return media_transfer_service.execute(reporter, params)


def _recover_media_storage_transfers() -> dict[str, int]:
    from src.service.transfers import media_transfer_service

    return media_transfer_service.recover_interrupted_transfers()


def _run_batch_operation(reporter, params: dict[str, Any]) -> dict:
    from src.service.system import batch_operation_service

    return batch_operation_service.execute(reporter, params)


def _run_download_resource_batch_redownload(reporter, params: dict[str, Any]) -> dict:
    from src.service.transfers.downloads import resource_library_service

    return resource_library_service.execute_batch_redownload(reporter, params)


def _run_gfriends_filetree_refresh(_reporter, params: dict[str, Any]) -> dict:
    from src.metadata.gfriends import refresh_gfriends_filetree

    # cron 的 NULL 参数表示强制刷新；启动预热显式传 false。
    force = params.get("force", True)
    if not isinstance(force, bool):
        raise TypeError("gfriends_filetree_refresh.force 必须是布尔值")
    return refresh_gfriends_filetree(force=force)


# ---------------------------------------------------------------------------
# 队列专属任务（不暴露到 /system/jobs 和 CLI，但与内建任务共享同一套声明和恢复机制）
# ---------------------------------------------------------------------------

QUEUE_TASK_REGISTRY: dict[str, JobDefinition] = {
    definition.task_key: definition
    for definition in (
        JobDefinition(
            task_key="library_import",
            log_name="library-import",
            cli_name="library-import",
            cli_help="执行一次媒体库导入",
            manual_only=True,
            handler=_run_library_import,
            business_recovery=_recover_library_imports,
            lane=LANE_IMPORT,
        ),
        JobDefinition(
            task_key=external_scan_service.EXTERNAL_LIBRARY_SCAN_TASK_KEY,
            log_name="external-library-scan",
            cli_name="external-library-scan",
            cli_help="执行一次外部扫描媒体库增量对账",
            manual_only=True,
            handler=_run_external_library_scan,
            lane=LANE_SCAN,
        ),
        JobDefinition(
            task_key=unmatched_media_service.EXTERNAL_LIBRARY_UNMATCHED_RETRY_TASK_KEY,
            log_name="external-library-unmatched-retry",
            cli_name="external-library-unmatched-retry",
            cli_help="重试外部扫描媒体库未匹配媒体",
            manual_only=True,
            handler=_run_external_unmatched_retry,
            lane=LANE_SCAN,
        ),
        JobDefinition(
            task_key="media_storage_transfer",
            log_name="media-storage-transfer",
            cli_name="media-storage-transfer",
            cli_help="执行一次媒体存储迁移",
            manual_only=True,
            handler=_run_media_storage_transfer,
            business_recovery=_recover_media_storage_transfers,
            lane=LANE_TRANSFER,
        ),
        JobDefinition(
            task_key="batch_operation",
            log_name="batch-operation",
            cli_name="batch-operation",
            cli_help="执行一次用户批量操作（批量删除、合集成员增删等）",
            manual_only=True,
            handler=_run_batch_operation,
            lane=LANE_BATCH,
        ),
        JobDefinition(
            task_key="download_resource_batch_redownload",
            log_name="download-resource-batch-redownload",
            cli_name="download-resource-batch-redownload",
            cli_help="从资源库批量重新提交下载任务",
            manual_only=True,
            handler=_run_download_resource_batch_redownload,
            lane=LANE_REDOWNLOAD,
        ),
        JobDefinition(
            task_key=subscribed_actor_movie_sync_service.ACTOR_SUBSCRIPTION_SINGLE_SYNC_TASK_KEY,
            log_name="actor-subscription-single-sync",
            cli_name="sync-single-subscribed-actor-movies",
            cli_help="同步单名订阅演员的影片列表",
            manual_only=True,
            params_schema=SingleActorSubscriptionSyncParams,
            scope_key=subscribed_actor_movie_sync_service.ACTOR_SUBSCRIPTION_SYNC_SCOPE_KEY,
            handler=lambda reporter, params: (
                subscribed_actor_movie_sync_service.sync_single_subscribed_actor_movies(
                    reporter=reporter, params=params
                )
            ),
        ),
    )
}


# ---------------------------------------------------------------------------
# 内建定时/手动任务注册表
# ---------------------------------------------------------------------------

BUILTIN_JOB_REGISTRY: list[JobDefinition] = [
    JobDefinition(
        task_key=subscribed_actor_movie_sync_service.ACTOR_SUBSCRIPTION_SYNC_TASK_KEY,
        log_name="actor-subscription-sync",
        cli_name="sync-subscribed-actor-movies",
        cli_help="执行一次订阅演员影片列表同步",
        cron_setting="actor_subscription_sync_cron",
        params_schema=ActorSubscriptionSyncParams,
        scope_key=subscribed_actor_movie_sync_service.ACTOR_SUBSCRIPTION_SYNC_SCOPE_KEY,
        cancellable=True,
        handler=lambda reporter, params: (
            subscribed_actor_movie_sync_service.sync_subscribed_actor_movies(
                reporter=reporter, params=params
            )
        ),
    ),
    JobDefinition(
        task_key="subscribed_movie_auto_download",
        log_name="subscribed-movie-auto-download",
        cli_name="auto-download-subscribed-movies",
        cli_help="执行一次已订阅缺失影片自动下载",
        cron_setting="subscribed_movie_auto_download_cron",
        handler=lambda reporter, _params: auto_download_service.run(reporter=reporter),
        business_recovery=lambda: {
            "recovered_running_movies": (
                movie_subscription_service.recover_interrupted_running_movies()
            )
        },
    ),
    JobDefinition(
        task_key=movie_stats_sync_service.MOVIE_STATS_SYNC_TASK_KEY,
        log_name="movie-stats-sync",
        cli_name="sync-movie-stats",
        cli_help="按绑定插件刷新影片互动数与热度",
        cron_setting="movie_stats_sync_cron",
        handler=lambda reporter, params: movie_stats_sync_service.run(
            reporter=reporter, params=params
        ),
    ),
    JobDefinition(
        task_key="download_task_sync",
        log_name="download-task-sync",
        cli_name="sync-download-tasks",
        cli_help="执行一次下载任务状态同步",
        cron_setting="download_task_sync_cron",
        handler=_run_download_task_sync,
        should_enqueue=sync_service.has_syncable_download_tasks,
        scheduled_mode="lightweight_poll",
        should_record_run=_should_record_download_task_sync,
    ),
    JobDefinition(
        task_key="download_task_auto_import",
        log_name="download-task-auto-import",
        cli_name="auto-import-download-tasks",
        cli_help="执行一次已完成下载自动导入",
        cron_setting="download_task_auto_import_cron",
        handler=lambda _reporter, _params: sync_service.enqueue_auto_imports(),
        should_enqueue=sync_service.has_pending_auto_imports,
        scheduled_mode="lightweight_poll",
        should_record_run=_should_record_download_auto_import,
    ),
    JobDefinition(
        task_key=media_maintenance_service.MEDIA_FILE_HASH_BACKFILL_TASK_KEY,
        log_name="media-file-hash-backfill",
        cli_name="backfill-media-file-hashes",
        cli_help="执行一次空媒体文件哈希补算",
        cron_setting="media_file_hash_backfill_cron",
        cancellable=True,
        handler=lambda reporter, _params: media_maintenance_service.backfill_missing_file_hashes(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=media_maintenance_service.MEDIA_CONTENT_HASH_BACKFILL_TASK_KEY,
        log_name="media-content-hash-backfill",
        cli_name="backfill-media-content-hashes",
        cli_help="执行一次媒体原生内容哈希补齐",
        cron_setting="media_content_hash_backfill_cron",
        cancellable=True,
        handler=lambda reporter, _params: media_maintenance_service.backfill_missing_content_hashes(
            reporter=reporter,
        ),
        should_enqueue=media_maintenance_service.has_missing_content_hashes,
    ),
    JobDefinition(
        task_key=media_tag_service.MEDIA_TAG_RETAG_TASK_KEY,
        log_name="media-tag-retag",
        cli_name="retag-media",
        cli_help="按当前标签规则重算媒体文件标签",
        manual_only=True,
        handler=lambda reporter, _params: media_tag_service.retag_all_jav_media(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=media_maintenance_service.MEDIA_VIDEO_INFO_BACKFILL_TASK_KEY,
        log_name="media-video-info-backfill",
        cli_name="backfill-media-video-info",
        cli_help="媒体信息回填",
        manual_only=True,
        handler=lambda reporter, _params: media_maintenance_service.backfill_missing_video_infos(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=media_maintenance_service.MEDIA_FILE_SCAN_TASK_KEY,
        log_name="media-file-scan",
        cli_name="scan-media-files",
        cli_help="执行一次媒体文件巡检",
        cron_setting="media_file_scan_cron",
        cancellable=True,
        handler=lambda reporter, _params: media_maintenance_service.scan_media_validity(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=external_scan_service.EXTERNAL_LIBRARY_AUTO_SCAN_TICK_TASK_KEY,
        log_name="external-library-auto-scan",
        cli_name="auto-scan-external-libraries",
        cli_help="检查并入队到期的外部扫描媒体库",
        cron_setting="external_library_auto_scan_cron",
        handler=lambda _reporter, _params: external_scan_service.enqueue_due_auto_scans(),
        should_enqueue=external_scan_service.has_due_auto_scan_libraries,
        scheduled_mode="lightweight_poll",
        should_record_run=_should_record_external_auto_scan_tick,
    ),
    JobDefinition(
        task_key=media_point_claim_service.MEDIA_POINT_CLAIM_TASK_KEY,
        log_name="media-point-claim",
        cli_name="claim-media-points",
        cli_help="执行一次孤儿时刻认领，把失去媒体的时刻挂回同番号的有效媒体",
        cron_setting="media_point_claim_cron",
        handler=lambda reporter, _params: media_point_claim_service.claim_orphan_points(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=media_thumbnail_service.MEDIA_THUMBNAIL_GENERATION_TASK_KEY,
        log_name="media-thumbnail-generation",
        cli_name="generate-media-thumbnails",
        cli_help="执行一次媒体缩略图生成",
        cron_setting="media_thumbnail_cron",
        cancellable=True,
        handler=_run_media_thumbnail_generation,
        should_enqueue=media_thumbnail_service.has_pending_thumbnails,
    ),
    JobDefinition(
        task_key=media_maintenance_service.MEDIA_THUMBNAIL_PACK_BACKFILL_TASK_KEY,
        log_name="media-thumbnail-pack-backfill",
        cli_name="backfill-media-thumbnail-packs",
        cli_help="媒体缩略图打包回填（存量单文件 → thumbnails.zip）",
        manual_only=True,
        handler=lambda reporter, _params: media_maintenance_service.backfill_media_thumbnail_packs(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=image_pack_service.MOVIE_ASSET_PACK_BACKFILL_TASK_KEY,
        log_name="movie-asset-pack-backfill",
        cli_name="backfill-movie-asset-packs",
        cli_help="影片图片打包回填（封面/薄封面/剧情图 → assets.zip）",
        manual_only=True,
        handler=lambda reporter, _params: image_pack_service.backfill(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=movie_translation_service.MOVIE_SUMMARY_BACKFILL_TASK_KEY,
        log_name="movie-summary-backfill",
        cli_name="backfill-movie-summaries",
        cli_help="按元数据源简介能力为存量缺失简介影片补齐原文简介",
        cron_setting="movie_summary_backfill_cron",
        params_schema=movie_translation_service.MovieNumberOptionalParams,
        cancellable=True,
        handler=lambda reporter, params: movie_translation_service.run_summary_backfill(
            reporter=reporter,
            params=params,
        ),
    ),
    JobDefinition(
        task_key=movie_translation_service.MOVIE_TRANSLATION_SYNC_TASK_KEY,
        log_name="movie-translation-sync",
        cli_name="translate-movies",
        cli_help="每日按优先级翻译影片标题与简介",
        cron_setting="movie_translation_cron",
        params_schema=movie_translation_service.MovieNumberOptionalParams,
        cancellable=True,
        handler=lambda reporter, params: movie_translation_service.run_translation_sync(
            reporter=reporter,
            params=params,
        ),
    ),
    JobDefinition(
        task_key=tag_service.TAG_NAME_NORMALIZE_TASK_KEY,
        log_name="tag-name-normalize",
        cli_name="normalize-tag-names",
        cli_help="按当前账号语言统一影片标签",
        manual_only=True,
        handler=lambda reporter, _params: tag_service.normalize_tags(
            reporter=reporter,
        ),
    ),
    JobDefinition(
        task_key=movie_collection_rule_service.MOVIE_COLLECTION_RECALCULATE_TASK_KEY,
        log_name="movie-collection-recalculate",
        cli_name="recalculate-movie-collections",
        cli_help="按内置合集判定规则全库重算影片合集状态",
        manual_only=True,
        cancellable=True,
        handler=lambda reporter, _p: movie_collection_rule_service.recalculate_all_movies(reporter=reporter),
    ),
    JobDefinition(
        task_key="image_search_index",
        log_name="image-search-index",
        cli_name="index-image-search",
        cli_help="持续构建缩略图、剧情图和封面图的搜索向量索引，直到待处理队列为空",
        cron_setting="image_search_index_cron",
        cancellable=True,
        handler=lambda reporter, params: image_search_index_service.index_pending_images(
            progress_callback=reporter.progress_callback,
            cancel_check=reporter.raise_if_cancelled,
            reset=params.get("reset") is True,
        ),
        should_enqueue=image_search_index_service.has_pending_images,
    ),
    JobDefinition(
        task_key="movie_similarity_recompute",
        log_name="movie-similarity-recompute",
        cli_name="recompute-movie-similarities",
        cli_help="执行一次影片相似度全量重算",
        cron_setting="movie_similarity_recompute_cron",
        params_schema=recommendation_service.MovieSimilarityRecomputeParams,
        handler=lambda reporter, params: recommendation_service.recompute_all(
            progress_callback=reporter.progress_callback,
            force=bool((params or {}).get("force", False)),
        ),
    ),
    JobDefinition(
        task_key="moment_recommendation_generate",
        log_name="moment-recommendation-generate",
        cli_name="generate-moment-recommendations",
        cli_help="执行一次推荐时刻生成",
        cron_setting="moment_recommendation_generate_cron",
        handler=lambda reporter, _params: moment_recommendation_service.generate_recommendations(
            progress_callback=reporter.progress_callback,
        ),
    ),
    JobDefinition(
        task_key="daily_recommendation_generate",
        log_name="daily-recommendation-generate",
        cli_name="generate-daily-recommendations",
        cli_help="执行一次每日推荐快照生成",
        cron_setting="daily_recommendation_generate_cron",
        handler=lambda reporter, _params: daily_recommendation_service.generate_latest_snapshot(
            progress_callback=reporter.progress_callback,
        ),
    ),
    JobDefinition(
        task_key="gfriends_filetree_refresh",
        log_name="gfriends-filetree-refresh",
        cli_name="refresh-gfriends-filetree",
        cli_help="拉取一次 GFriends Filetree 并写入本地缓存",
        cron_setting="gfriends_filetree_refresh_cron",
        handler=_run_gfriends_filetree_refresh,
    ),
    JobDefinition(
        task_key="activity_record_cleanup",
        log_name="activity-record-cleanup",
        cli_name="cleanup-activity-records",
        cli_help="执行一次活动中心记录清理（任务运行 / 已读通知）",
        cron_setting="activity_cleanup_cron",
        handler=lambda _reporter, _params: activity_cleanup_service.cleanup(),
    ),
    JobDefinition(
        task_key=strm_export_sync_service.STRM_EXPORT_SYNC_TASK_KEY,
        log_name="strm-export-sync",
        cli_name="sync-strm-export",
        cli_help="执行一次 STRM 导出增量同步",
        cron_setting="strm_export_sync_cron",
        handler=lambda reporter, _params: strm_export_sync_service.run(
            reporter=reporter,
        ),
    ),
]


def _build_job_registry(
    builtin_jobs: list[JobDefinition],
    plugins: tuple[PluginRegistration, ...],
) -> list[JobDefinition]:
    """先校验全部唯一标识，再发布完整注册表。

    内建任务冲突属开发错误，直接抛；插件任务冲突记入 PLUGIN_LOAD_ERRORS
    并跳过该插件，保证坏插件不会拖垮服务启动。
    """
    jobs = [*builtin_jobs]
    for plugin in plugins:
        jobs.extend(plugin.jobs)

    queue_task_keys = set(QUEUE_TASK_REGISTRY)
    rejected_plugins: set[str] = set()

    for field_name in ("task_key", "cli_name", "log_name"):
        owners: dict[str, str] = {}
        for job in jobs:
            if job.plugin_id in rejected_plugins:
                continue
            value = getattr(job, field_name)
            owner = job.plugin_id or "core"
            previous_owner = owners.get(value)
            if previous_owner is not None:
                if owner == "core" and previous_owner == "core":
                    raise RuntimeError(
                        f"任务注册冲突 field={field_name} value={value} "
                        f"owners={previous_owner},{owner}"
                    )
                offender = owner if owner != "core" else previous_owner
                PLUGIN_LOAD_ERRORS[offender] = {
                    "stage": "registry_conflict",
                    "message": (
                        f"任务注册冲突 field={field_name} value={value} "
                        f"owners={previous_owner},{owner}"
                    ),
                }
                rejected_plugins.add(offender)
                continue
            owners[value] = owner

    result: list[JobDefinition] = [*builtin_jobs]
    for plugin in plugins:
        if plugin.plugin_id in rejected_plugins:
            continue
        for job in plugin.jobs:
            if job.task_key in queue_task_keys:
                PLUGIN_LOAD_ERRORS[plugin.plugin_id] = {
                    "stage": "registry_conflict",
                    "message": (
                        f"任务注册冲突 field=task_key value={job.task_key} "
                        f"owners={plugin.plugin_id},queue"
                    ),
                }
                rejected_plugins.add(plugin.plugin_id)
                break
        if plugin.plugin_id not in rejected_plugins:
            result.extend(plugin.jobs)
    return result


# import 期只发布内建静态任务，不触发任何插件执行。
JOB_REGISTRY: list[JobDefinition] = _build_job_registry(BUILTIN_JOB_REGISTRY, ())
JOB_REGISTRY_BY_KEY: dict[str, JobDefinition] = {
    job.task_key: job for job in JOB_REGISTRY
}

_BOOTSTRAP_LOCK = RLock()
_PLUGINS_BOOTSTRAPPED = False
_ACTIVE_PLUGINS: tuple[PluginRegistration, ...] = ()


def bootstrap_plugins(*, force: bool = False) -> tuple[PluginRegistration, ...]:
    """显式加载已启用插件并同步所有宿主注册表（幂等）。"""
    global _PLUGINS_BOOTSTRAPPED, _ACTIVE_PLUGINS
    with _BOOTSTRAP_LOCK:
        if _PLUGINS_BOOTSTRAPPED and not force:
            return _ACTIVE_PLUGINS
        loaded_plugins = load_enabled_plugins(
            settings.plugins,
            root_dir=settings.plugins.root_dir,
        )
        rejected_ranking_plugins = apply_plugin_ranking_sources(loaded_plugins)
        active = tuple(
            plugin
            for plugin in loaded_plugins
            if plugin.plugin_id not in rejected_ranking_plugins
        )
        built_jobs = _build_job_registry(BUILTIN_JOB_REGISTRY, active)
        filtered = tuple(
            plugin
            for plugin in active
            if PLUGIN_LOAD_ERRORS.get(plugin.plugin_id, {}).get("stage")
            != "registry_conflict"
        )
        # 若排行/任务冲突淘汰了部分插件，重刷 provider 与排行榜注册表剔除被拒插件。
        if len(filtered) != len(loaded_plugins):
            refresh_media_provider_registry(filtered)
        if len(filtered) != len(active):
            apply_plugin_ranking_sources(filtered)
        MetadataSourceService.register(filtered)
        MovieReviewSourceService.register(filtered)
        MovieStatsSourceService.register(filtered)
        PluginTestService.register(filtered)

        JOB_REGISTRY[:] = built_jobs
        JOB_REGISTRY_BY_KEY.clear()
        JOB_REGISTRY_BY_KEY.update({job.task_key: job for job in built_jobs})
        _ACTIVE_PLUGINS = filtered
        _PLUGINS_BOOTSTRAPPED = True
        return _ACTIVE_PLUGINS


def all_task_definitions() -> tuple[JobDefinition, ...]:
    """返回所有内建、插件与队列专属任务声明。"""
    return (*JOB_REGISTRY_BY_KEY.values(), *QUEUE_TASK_REGISTRY.values())


def get_task_definition(task_key: str) -> JobDefinition | None:
    return JOB_REGISTRY_BY_KEY.get(task_key) or QUEUE_TASK_REGISTRY.get(task_key)


def _resolve_task_lane(task_key: str) -> str:
    definition = get_task_definition(task_key)
    return definition.lane if definition is not None else LANE_DEFAULT


def _resolve_task_cancellable(task_key: str) -> bool:
    definition = get_task_definition(task_key)
    return bool(definition.cancellable) if definition is not None else False


register_lane_resolver(_resolve_task_lane)
register_cancellable_resolver(_resolve_task_cancellable)


def lane_task_keys(lane: str) -> set[str]:
    """扫描全部注册任务（含内建/插件/队列），按 lane 精确路由。"""
    return {
        definition.task_key
        for definition in all_task_definitions()
        if definition.lane == lane
    }


def non_default_lane_task_keys() -> set[str]:
    """default 道领取时排除的 key：专属道任务不允许被 default 道抢走。"""
    return {
        definition.task_key
        for definition in all_task_definitions()
        if definition.lane != LANE_DEFAULT
    }


def recover_business_states(task_keys: set[str]) -> None:
    """按任务声明的 business_recovery 钩子联动清理领域中断状态。"""
    for task_key in sorted(task_keys):
        job_def = get_task_definition(task_key)
        if job_def is None or job_def.business_recovery is None:
            continue
        try:
            logger.info(
                "Recovering business state task_key={} stats={}",
                task_key,
                job_def.business_recovery(),
            )
        except Exception:
            logger.exception("Business recovery failed task_key={}", task_key)
