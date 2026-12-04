from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse

from src.api.routers._utils import (
    require_existing_file,
    require_signed_params,
    stream_local_file_response,
)
from src.api.routers.deps import db_deps, get_current_user
from src.common import verify_clip_signature
from src.schema.common.pagination import PageResponse
from src.schema.playback.clips import (
    MediaClipCreateRequest,
    MediaClipDetailResource,
    MediaClipResource,
    MediaClipThumbnailResource,
    MediaClipUpdateRequest,
)
from src.service.playback import media_clip_service

router = APIRouter(
    tags=["media-clips"],
    dependencies=[Depends(db_deps)],
)


@router.post("/media/{media_id}/clips", response_model=MediaClipResource)
def create_media_clip(
    media_id: int,
    payload: MediaClipCreateRequest,
    current_user=Depends(get_current_user),
):
    resource, created = media_clip_service.create_clip(media_id, payload)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        content=resource.model_dump(mode="json"),
    )


@router.get("/media/{media_id}/clips", response_model=list[MediaClipResource])
def list_clips_for_media(
    media_id: int,
    current_user=Depends(get_current_user),
):
    return media_clip_service.list_clips(media_id)


@router.get("/media-clips", response_model=PageResponse[MediaClipResource])
def list_media_clips(
    page: int = Query(default=1),
    page_size: int = Query(default=20),
    sort: str | None = Query(default=None),
    movie_number: str | None = Query(default=None),
    # 空格分词、词间 AND，命中番号或切片标题。
    keyword: str | None = Query(default=None),
    # 排除该切片合集已有成员，用于「仅未加入」选择器。
    exclude_collection_id: int | None = Query(default=None, ge=1),
    # 筛选是否已加入任意切片合集：True=已加入，False=未加入，None=全部。
    in_collection: bool | None = Query(default=None),
    current_user=Depends(get_current_user),
):
    return media_clip_service.list_media_clips(
        page=page,
        page_size=page_size,
        sort=sort,
        movie_number=movie_number,
        keyword=keyword,
        exclude_collection_id=exclude_collection_id,
        in_collection=in_collection,
    )


@router.get("/media-clips/{clip_id}", response_model=MediaClipDetailResource)
def get_media_clip(
    clip_id: int,
    current_user=Depends(get_current_user),
):
    return media_clip_service.get_clip_detail(clip_id)


@router.get("/media-clips/{clip_id}/thumbnails", response_model=list[MediaClipThumbnailResource])
def list_media_clip_thumbnails(
    clip_id: int,
    current_user=Depends(get_current_user),
):
    return media_clip_service.list_clip_thumbnails(clip_id)


@router.patch("/media-clips/{clip_id}", response_model=MediaClipResource)
def update_media_clip(
    clip_id: int,
    payload: MediaClipUpdateRequest,
    current_user=Depends(get_current_user),
):
    return media_clip_service.update_clip(clip_id, payload)


@router.delete("/media-clips/{clip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_media_clip(
    clip_id: int,
    current_user=Depends(get_current_user),
):
    media_clip_service.delete_clip(clip_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/media-clips/{clip_id}/stream")
def stream_media_clip(
    request: Request,
    clip_id: int,
    expires: int | None = None,
    signature: str | None = None,
):
    require_signed_params(expires, signature)

    verify_clip_signature(clip_id, expires, signature)
    absolute_path = media_clip_service.stream_file_path(clip_id)
    require_existing_file(absolute_path)

    return stream_local_file_response(request, absolute_path, "video/mp4")
