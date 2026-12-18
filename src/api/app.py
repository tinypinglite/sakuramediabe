import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.api.exception.errors import ApiError
from src.api.exception.exception import (
    all_exception_handler,
    api_error_handler,
    http_exception_handler,
    validation_exception_handler,
)
from src.api.landing import LANDING_HEADERS, render_landing_html
from src.api.middleware.language import LanguageContextMiddleware
from src.api.middleware.slow_requests import SlowRequestLoggingMiddleware
from src.api.routers.catalog.actors import router as actors_router
from src.api.routers.catalog.movie_ratings import (
    dimensions_router as movie_rating_dimensions_router,
)
from src.api.routers.catalog.movie_ratings import (
    ratings_router as movie_ratings_router,
)
from src.api.routers.catalog.movies import router as movies_router
from src.api.routers.catalog.subscriptions import router as movie_subscriptions_router
from src.api.routers.catalog.tags import router as tags_router
from src.api.routers.catalog.view_history import router as view_history_router
from src.api.routers.collections.clip_collections import (
    router as clip_collections_router,
)
from src.api.routers.collections.moment_collections import (
    router as moment_collections_router,
)
from src.api.routers.collections.playlists import router as playlists_router
from src.api.routers.discovery.daily_recommendations import (
    router as daily_recommendations_router,
)
from src.api.routers.discovery.hot_actress_releases import (
    router as hot_actress_releases_router,
)
from src.api.routers.discovery.image_search import router as image_search_router
from src.api.routers.discovery.moment_recommendations import (
    router as moment_recommendations_router,
)
from src.api.routers.discovery.ranking_sources import router as ranking_sources_router
from src.api.routers.discovery.roam import router as roam_router
from src.api.routers.discovery.taste_profile import router as taste_profile_router
from src.api.routers.files.images import router as file_images_router
from src.api.routers.files.subtitles import router as file_subtitles_router
from src.api.routers.playback.media import router as media_router
from src.api.routers.playback.media_clips import router as media_clips_router
from src.api.routers.playback.media_libraries import router as media_libraries_router
from src.api.routers.playback.media_library_browse import (
    router as media_library_browse_router,
)
from src.api.routers.playback.media_points import router as media_points_router
from src.api.routers.playback.media_tags import router as media_tags_router
from src.api.routers.playback.storage_connections import (
    router as storage_connections_router,
)
from src.api.routers.playback.strm import router as strm_router
from src.api.routers.playback.strm_export import router as strm_export_router
from src.api.routers.system.account import router as account_router
from src.api.routers.system.activity import router as activity_router
from src.api.routers.system.auth import router as auth_router
from src.api.routers.system.batch_operations import router as batch_operations_router
from src.api.routers.system.config import router as config_router
from src.api.routers.system.indexer_settings import router as indexer_settings_router
from src.api.routers.system.jobs import router as jobs_router
from src.api.routers.system.logs import router as logs_router
from src.api.routers.system.metadata_sources import router as metadata_sources_router
from src.api.routers.system.movie_translation import router as movie_translation_router
from src.api.routers.system.plugins import router as plugins_router
from src.api.routers.system.status import router as status_router
from src.api.routers.transfers.download_selection import (
    router as download_selection_router,
)
from src.api.routers.transfers.downloads import router as downloads_router
from src.api.routers.transfers.media_import import router as media_import_router
from src.api.routers.transfers.media_transfer import router as media_transfer_router
from src.api.routers.videos.collections import router as video_collections_router
from src.api.routers.videos.items import router as videos_router
from src.api.web_static import register_web_static_routes, serve_web_index
from src.common.logging import configure_logging
from src.common.perf import slow_log_enabled
from src.common.runtime_identity import BOOT_ID
from src.config.config import ensure_runtime_config, settings
from src.model.base import ensure_database_ready
from src.scheduler.registry import bootstrap_plugins
from src.scheduler.runtime import start_embedded_scheduler, stop_embedded_scheduler
from src.service.playback.playback_slice_lane import close_all_playback_slots


def _create_lifespan():
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.getLogger(__name__).info("Starting FastAPI runtime jobs")
        # 服务对外前确保运行配置、数据库与已启用插件就绪。
        ensure_runtime_config()
        ensure_database_ready()
        bootstrap_plugins()
        scheduler_runtime = start_embedded_scheduler()
        try:
            yield
        finally:
            await close_all_playback_slots()
            stop_embedded_scheduler(scheduler_runtime)

    return lifespan


def create_app() -> FastAPI:
    configure_logging()
    if settings.enable_docs:
        app = FastAPI(lifespan=_create_lifespan())
    else:
        app = FastAPI(docs_url=None, redoc_url=None, lifespan=_create_lifespan())

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 语言上下文放在 CORS 之后，保证错误/插件等读时文案也带 Vary。
    app.add_middleware(LanguageContextMiddleware)

    # 开发用慢请求日志，默认关闭；SAKURAMEDIA_SLOW_LOG=1 时启用。
    if slow_log_enabled():
        app.add_middleware(SlowRequestLoggingMiddleware)

    # 容器探活：免鉴权、不查库，供部署侧 healthcheck 使用。
    # boot_id 每次进程启动变化，前端可据此确认重启真正完成。
    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "boot_id": BOOT_ID}

    # 根路径：静态 Web 包存在时直接托管 Flutter Web；否则回退轻量着陆页。
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def landing_page(request: Request):
        web_response = serve_web_index(request)
        if web_response is not None:
            return web_response
        return HTMLResponse(content=render_landing_html(), headers=LANDING_HEADERS)

    app.include_router(actors_router)
    app.include_router(movies_router)
    app.include_router(movie_rating_dimensions_router)
    app.include_router(movie_ratings_router)
    app.include_router(movie_subscriptions_router)
    app.include_router(tags_router)
    app.include_router(view_history_router)
    app.include_router(playlists_router)
    app.include_router(clip_collections_router)
    app.include_router(moment_collections_router)
    app.include_router(file_images_router)
    app.include_router(file_subtitles_router)
    app.include_router(media_router)
    app.include_router(media_clips_router)
    app.include_router(media_points_router)
    app.include_router(storage_connections_router)
    app.include_router(media_libraries_router)
    app.include_router(media_library_browse_router)
    app.include_router(media_tags_router)
    app.include_router(strm_export_router)
    app.include_router(strm_router)
    app.include_router(daily_recommendations_router)
    app.include_router(hot_actress_releases_router)
    app.include_router(image_search_router)
    app.include_router(moment_recommendations_router)
    app.include_router(taste_profile_router)
    app.include_router(ranking_sources_router)
    app.include_router(roam_router)
    app.include_router(downloads_router)
    app.include_router(download_selection_router)
    app.include_router(media_import_router)
    app.include_router(media_transfer_router)
    app.include_router(status_router)
    app.include_router(activity_router)
    app.include_router(batch_operations_router)
    app.include_router(jobs_router)
    app.include_router(logs_router)
    app.include_router(metadata_sources_router)
    app.include_router(movie_translation_router)
    app.include_router(account_router)
    app.include_router(auth_router)
    app.include_router(indexer_settings_router)
    app.include_router(plugins_router)

    app.include_router(config_router)

    app.include_router(videos_router)
    app.include_router(video_collections_router)

    # 必须位于所有 API 路由之后，确保 API 路径优先匹配。
    register_web_static_routes(app)

    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, all_exception_handler)
    return app


app = create_app()
