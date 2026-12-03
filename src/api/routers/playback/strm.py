from fastapi import APIRouter, Depends, Request

from src.api.routers.deps import db_deps
from src.service.playback import strm_playback_service

router = APIRouter(
    prefix="/strm",
    tags=["strm"],
    dependencies=[Depends(db_deps)],
)


@router.api_route(
    "/media/{media_id}/{signature}/{display_name}",
    methods=["GET", "HEAD"],
)
async def play_strm_media(
    request: Request,
    media_id: int,
    signature: str,
    display_name: str,
):
    return await strm_playback_service.play_strm_media(
        request=request,
        media_id=media_id,
        signature=signature,
        display_name=display_name,
    )


@router.api_route(
    "/actors/{actor_id}/{signature}/{display_name}",
    methods=["GET", "HEAD"],
)
def get_strm_actor_image(
    request: Request,
    actor_id: int,
    signature: str,
    display_name: str,
):
    return strm_playback_service.get_strm_actor_image(
        request=request,
        actor_id=actor_id,
        signature=signature,
        display_name=display_name,
    )
