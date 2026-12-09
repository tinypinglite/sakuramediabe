from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer

from src.api.exception.errors import ApiError
from src.i18n.locale import apply_user_language
from src.model.base import ensure_database_ready
from src.service.system import auth_service, telemetry_service
from src.service.system.auth_service import API_KEY_PREFIX

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/docs-token", auto_error=False)


def db_deps():
    return ensure_database_ready()


def get_current_user(
    request: Request,
    access_token: str | None = Depends(oauth2_scheme),
):
    if access_token is None:
        raise ApiError(401, "unauthorized", "Authentication required")
    # 外部集成的 API key（sk- 前缀）与 JWT 共用 Bearer 头，分支校验。
    if access_token.startswith(API_KEY_PREFIX):
        user = auth_service.authenticate_api_key(access_token)
    else:
        user = auth_service.get_current_user(access_token)
        telemetry_service.observe_client_headers(request.headers)
    # 请求头优先，用户偏好作为无 header 时的回退；原地修改可变 LanguageState。
    apply_user_language(getattr(user, "language", None))
    return user


def get_current_session_user(
    request: Request,
    access_token: str | None = Depends(oauth2_scheme),
):
    """只接受登录会话；API key 不能借道读出其它 key。"""
    if access_token is not None and access_token.startswith(API_KEY_PREFIX):
        raise ApiError(
            403,
            "session_required",
            "This endpoint requires a signed-in session",
        )
    return get_current_user(request=request, access_token=access_token)
