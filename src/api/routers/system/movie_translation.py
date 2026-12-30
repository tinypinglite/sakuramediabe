from fastapi import APIRouter, Body, Depends

from src.api.routers.deps import db_deps, get_current_user
from src.schema.system.movie_translation import (
    MovieTranslationResetResource,
    MovieTranslationSettingsResource,
    MovieTranslationSettingsUpdateRequest,
    MovieTranslationTestRequest,
    MovieTranslationTestResource,
)
from src.service.catalog import (
    movie_translation_service,
    movie_translation_settings_service,
)

router = APIRouter(
    prefix="/system/movie-translation",
    tags=["movie-translation"],
    dependencies=[Depends(db_deps), Depends(get_current_user)],
)


@router.get("/settings", response_model=MovieTranslationSettingsResource)
def get_movie_translation_settings():
    return movie_translation_settings_service.get_resource()


@router.put("/settings", response_model=MovieTranslationSettingsResource)
def update_movie_translation_settings(
    payload: MovieTranslationSettingsUpdateRequest,
):
    return movie_translation_settings_service.update(payload)


@router.post("/test", response_model=MovieTranslationTestResource)
def test_movie_translation_connection(
    payload: MovieTranslationTestRequest | None = Body(default=None),
):
    return movie_translation_service.test_translation_connection(payload)


@router.post("/reset", response_model=MovieTranslationResetResource)
def reset_movie_translations():
    return MovieTranslationResetResource(
        reset_count=movie_translation_service.reset_translation_states()
    )
