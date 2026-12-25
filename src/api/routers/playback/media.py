from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status

from src.api.exception.errors import ApiError
from src.api.routers._utils import parse_csv_positive_ints, require_signed_params
from src.api.routers.deps import db_deps, get_current_user
from src.config.optional_services import require_image_search
from src.schema.common.pagination import PageResponse
from src.schema.discovery import ImageSearchResultItemResource
from src.schema.playback.media import (
    DuplicateMediaGroupResource,
    InvalidMediaResource,
    MediaListItemResource,
    MediaPlaybackModeResource,
    MediaPointKind,
    MediaPointResource,
    MediaProgressResource,
    MediaProgressUpdateRequest,
    MediaThumbnailGenerationState,
    MediaThumbnailResetRequest,
    MediaThumbnailResetResponse,
    MediaThumbnailResource,
    MultiVersionMovieResource,
    MultiVersionProcessedRequest,
)
from src.schema.playback.media_tags import (
    MediaTagAssignmentRequest,
    MediaTagAssignmentResource,
)
from src.service.discovery import image_search_service
from src.service.playback import (
    media_playback_service,
    media_point_service,
    media_service,
    media_tag_service,
    media_thumbnail_service,
)

router = APIRouter(
    prefix="/media",
    tags=["media"],
    dependencies=[Depends(db_deps)],
)


@router.get("", response_model=PageResponse[MediaListItemResource])
def list_media(
    kind: MediaPointKind = Query(default=MediaPointKind.ALL),
    library_id: int | None = Query(default=None),
    actor_ids: str | None = Query(default=None),
    search: str | None = Query(default=None),
    thumbnail_generation_state: MediaThumbnailGenerationState | None = Query(default=None),
    sort: str | None = Query(default=None),
    page: int = 1,
    page_size: int = 20,
    current_user=Depends(get_current_user),
):
    return media_service.list_media(
        kind=kind,
        library_id=library_id,
        actor_ids=parse_csv_positive_ints(actor_ids, "actor_ids", error_code="invalid_media_filter"),
        search=search,
        thumbnail_generation_state=thumbnail_generation_state,
        sort=sort,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/thumbnails/reset",
    response_model=MediaThumbnailResetResponse,
)
def reset_media_thumbnails(
    payload: MediaThumbnailResetRequest,
    current_user=Depends(get_current_user),
):
    reset_count = media_thumbnail_service.reset_media_thumbnails(
        payload.media_ids, force=payload.force
    )
    return MediaThumbnailResetResponse(reset_count=reset_count)


@router.get("/invalid", response_model=PageResponse[InvalidMediaResource])
def list_invalid_media(
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    current_user=Depends(get_current_user),
):
    return media_service.list_invalid_media(page=page, page_size=page_size, search=search)


@router.get("/duplicates", response_model=PageResponse[DuplicateMediaGroupResource])
def list_duplicate_media_groups(
    kind: Literal["jav", "video"] = Query(...),
    page: int = 1,
    page_size: int = 20,
    current_user=Depends(get_current_user),
):
    return media_service.list_duplicate_media_groups(
        kind=kind,
        page=page,
        page_size=page_size,
    )


@router.get("/multi-version-movies", response_model=PageResponse[MultiVersionMovieResource])
def list_multi_version_movies(
    page: int = 1,
    page_size: int = 20,
    include_vr: bool = Query(False, description="包含番号含 VR 或拥有 VR 标签的影片"),
    include_fc2: bool = Query(False, description="包含番号以 FC2 开头的影片"),
    include_processed: bool = Query(False, description="包含已处理的多版本影片"),
    current_user=Depends(get_current_user),
):
    return media_service.list_multi_version_movies(
        page=page,
        page_size=page_size,
        include_vr=include_vr,
        include_fc2=include_fc2,
        include_processed=include_processed,
    )


@router.put(
    "/multi-version-movies/{movie_number}/processed",
    status_code=status.HTTP_204_NO_CONTENT,
)
def mark_multi_version_processed(
    movie_number: str,
    payload: MultiVersionProcessedRequest,
    current_user=Depends(get_current_user),
):
    media_service.mark_multi_version_processed(movie_number, payload.media_ids)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/multi-version-movies/{movie_number}/processed",
    status_code=status.HTTP_204_NO_CONTENT,
)
def clear_multi_version_processed(
    movie_number: str,
    current_user=Depends(get_current_user),
):
    media_service.clear_multi_version_processed(movie_number)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _parse_merged_media_ids(raw: str | None) -> tuple[int, ...]:
    media_ids = parse_csv_positive_ints(
        raw, "media_ids", error_code="invalid_merged_playback"
    )
    if media_ids is None or len(media_ids) < 2:
        raise ApiError(
            422,
            "merged_playback_need_at_least_two",
            "合并播放至少需要 2 个分段",
        )
    if len(set(media_ids)) != len(media_ids):
        raise ApiError(422, "invalid_merged_playback", "合并播放分段不可重复")
    return tuple(media_ids)


@router.get("/playback-attempts/{attempt_id}", response_model=MediaPlaybackModeResource)
async def get_playback_attempt_mode(
    attempt_id: str,
    current_user=Depends(get_current_user),
):
    return MediaPlaybackModeResource(
        mode=media_playback_service.get_playback_attempt_mode(attempt_id)
    )


@router.get("/{media_id}/points", response_model=list[MediaPointResource])
def list_media_points_for_media(
    media_id: int,
    current_user=Depends(get_current_user),
):
    return media_point_service.list_points(media_id)


@router.get("/{media_id}/tags", response_model=MediaTagAssignmentResource)
def get_media_tag_assignment(
    media_id: int,
    current_user=Depends(get_current_user),
):
    return media_tag_service.get_media_assignment(media_id)


@router.put("/{media_id}/tags", response_model=MediaTagAssignmentResource)
def set_media_tag_assignment(
    media_id: int,
    payload: MediaTagAssignmentRequest,
    current_user=Depends(get_current_user),
):
    return media_tag_service.set_manual_assignment(media_id, payload.tag_ids)


@router.post("/{media_id}/tags/reset", response_model=MediaTagAssignmentResource)
def reset_media_tag_assignment(
    media_id: int,
    current_user=Depends(get_current_user),
):
    return media_tag_service.reset_media_assignment_to_auto(media_id)


@router.api_route("/{media_id}/play/{resource_path:path}", methods=["GET", "HEAD"])
async def play_media(
    request: Request,
    media_id: int,
    resource_path: str,
    expires: int | None = None,
    signature: str | None = None,
    delivery: Literal["proxy", "redirect"] | None = None,
    playback_attempt_id: str | None = Query(
        default=None,
        min_length=20,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
    ),
):
    require_signed_params(expires, signature)
    return await media_playback_service.play_media(
        request=request,
        media_id=media_id,
        resource_path=resource_path,
        expires=expires,
        signature=signature,
        delivery=delivery,
        playback_attempt_id=playback_attempt_id,
    )


@router.get("/merged-play/{resource_path:path}")
async def play_merged_media(
    request: Request,
    resource_path: str,
    media_ids: str | None = Query(default=None),
    expires: int | None = None,
    signature: str | None = None,
):
    require_signed_params(expires, signature)
    return await media_playback_service.play_merged_media(
        request=request,
        resource_path=resource_path,
        ordered_ids=_parse_merged_media_ids(media_ids),
        expires=expires,
        signature=signature,
    )


@router.put("/{media_id}/progress", response_model=MediaProgressResource)
def update_media_progress(
    media_id: int,
    payload: MediaProgressUpdateRequest,
    current_user=Depends(get_current_user),
):
    return media_service.update_progress(media_id, payload)


@router.get("/{media_id}/thumbnails", response_model=list[MediaThumbnailResource])
def list_media_thumbnails(
    media_id: int,
    current_user=Depends(get_current_user),
):
    return media_service.list_thumbnails(media_id)


@router.get("/{media_id}/plot-similar-thumbnails", response_model=list[ImageSearchResultItemResource])
def list_plot_similar_thumbnails(
    media_id: int = Path(..., gt=0),
    image_id: int = Query(..., gt=0),
    limit: int = Query(default=8, ge=1, le=20),
    current_user=Depends(get_current_user),
    _image_search=Depends(require_image_search),
):
    return image_search_service.find_plot_similar_thumbnails(media_id=media_id, image_id=image_id, limit=limit)


@router.delete("/{media_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_media(
    media_id: int,
    current_user=Depends(get_current_user),
):
    media_service.delete_media(media_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
