"""认证、单账号资料管理与 API Key 鉴权服务。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from jose import JWTError, jwt

from src.common.errors import ApiError
from src.common.runtime_time import (
    parse_external_datetime,
    to_db_utc_naive,
    utc_now_for_db,
)
from src.config.config import settings
from src.i18n.locale import current_language_state, normalize_language
from src.model import ApiKey, User, UserRefreshToken
from src.model.enums import RefreshTokenStatus
from src.schema.system.account import AccountResource, AccountUpdateRequest
from src.schema.system.api_key import (
    ApiKeyCreatedResource,
    ApiKeyResource,
    ApiKeySecretResource,
)
from src.schema.system.auth import AuthUserSummary, TokenResource

# Bearer 头里以该前缀开头的 token 按 API key 校验（JWT 为 eyJ... 三段式）。
API_KEY_PREFIX = "sk-"
_KEY_HINT_LENGTH = 11  # "sk-" + 8 位随机字符
_LAST_USED_REFRESH_INTERVAL = timedelta(minutes=5)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AuthService:
    @staticmethod
    def create_token_pair(
        username: str,
        password: str,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResource:
        user = User.get_or_none(User.username == username)
        if user is None or not bcrypt.checkpw(
            password.encode("utf-8"), user.password_hash.encode("utf-8")
        ):
            raise ApiError(401, "invalid_credentials", "Username or password is incorrect")

        now_utc = datetime.now(timezone.utc)
        access_expires_at = now_utc + timedelta(
            minutes=settings.auth.access_token_expire_minutes
        )
        refresh_expires_at = now_utc + timedelta(
            minutes=settings.auth.refresh_token_expire_minutes
        )
        access_token = AuthService._create_access_token(user, access_expires_at)
        refresh_token, token_id, token_hash = AuthService._create_refresh_token()
        UserRefreshToken.create(
            token_id=token_id,
            token_hash=token_hash,
            status=RefreshTokenStatus.ACTIVE.value,
            expires_at=to_db_utc_naive(refresh_expires_at),
            client_ip=client_ip,
            user_agent=user_agent,
        )
        # 首次登录：把请求头里的显式选择落库；已有偏好不被请求头覆盖。
        if user.language is None:
            language_state = current_language_state()
            if language_state is not None:
                user.language = language_state.header_language
        user.last_login_at = utc_now_for_db()
        user.save()
        return AuthService._build_token_resource(
            user,
            access_token,
            refresh_token,
            access_expires_at,
            refresh_expires_at,
        )

    @staticmethod
    def refresh_token_pair(
        refresh_token: str,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> TokenResource:
        token_record = UserRefreshToken.get_or_none(
            (UserRefreshToken.token_hash == _hash_secret(refresh_token))
            & (UserRefreshToken.status == RefreshTokenStatus.ACTIVE.value)
        )
        if token_record is None:
            raise ApiError(401, "invalid_refresh_token", "Refresh token is invalid")
        now_db = utc_now_for_db()
        if AuthService._coerce_datetime(token_record.expires_at) < now_db:
            raise ApiError(401, "invalid_refresh_token", "Refresh token is invalid")

        user = User.select().order_by(User.id).first()
        if user is None:
            raise ApiError(401, "unauthorized", "Invalid access token")

        now_utc = datetime.now(timezone.utc)
        access_expires_at = now_utc + timedelta(
            minutes=settings.auth.access_token_expire_minutes
        )
        refresh_expires_at = now_utc + timedelta(
            minutes=settings.auth.refresh_token_expire_minutes
        )
        access_token = AuthService._create_access_token(user, access_expires_at)
        new_refresh_token, token_id, new_token_hash = AuthService._create_refresh_token()

        token_record.status = RefreshTokenStatus.REVOKED.value
        token_record.revoked_at = now_db
        token_record.replaced_by_token_id = token_id
        token_record.save()

        UserRefreshToken.create(
            token_id=token_id,
            token_hash=new_token_hash,
            status=RefreshTokenStatus.ACTIVE.value,
            expires_at=to_db_utc_naive(refresh_expires_at),
            client_ip=client_ip,
            user_agent=user_agent,
        )
        return AuthService._build_token_resource(
            user,
            access_token,
            new_refresh_token,
            access_expires_at,
            refresh_expires_at,
        )

    @staticmethod
    def get_current_user(access_token: str) -> User:
        try:
            payload = jwt.decode(
                access_token,
                settings.auth.secret_key,
                algorithms=[settings.auth.algorithm],
            )
        except JWTError as exc:
            raise ApiError(401, "unauthorized", "Invalid access token") from exc

        if payload.get("type") != "access":
            raise ApiError(401, "unauthorized", "Invalid access token")

        user = User.get_or_none(User.id == int(payload["sub"]))
        if user is None:
            raise ApiError(401, "unauthorized", "Invalid access token")
        return user

    @staticmethod
    def _create_access_token(user: User, expires_at: datetime) -> str:
        payload = {
            "sub": str(user.id),
            "type": "access",
            "exp": int(expires_at.timestamp()),
        }
        return jwt.encode(
            payload,
            settings.auth.secret_key,
            algorithm=settings.auth.algorithm,
        )

    @staticmethod
    def _create_refresh_token() -> tuple[str, str, str]:
        plain_token = secrets.token_urlsafe(32)
        token_id = secrets.token_hex(16)
        return plain_token, token_id, _hash_secret(plain_token)

    @staticmethod
    def _build_token_resource(
        user: User,
        access_token: str,
        refresh_token: str,
        access_expires_at: datetime,
        refresh_expires_at: datetime,
    ) -> TokenResource:
        return TokenResource(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="Bearer",
            expires_in=settings.auth.access_token_expire_minutes * 60,
            expires_at=access_expires_at,
            refresh_expires_at=refresh_expires_at,
            user=AuthUserSummary.from_attributes_model(user),
        )

    @staticmethod
    def _coerce_datetime(value: datetime | str) -> datetime:
        if isinstance(value, datetime):
            return to_db_utc_naive(value)
        parsed = parse_external_datetime(value)
        if parsed is None:
            raise ValueError("datetime value cannot be empty")
        return parsed


class AccountService:
    @staticmethod
    def get_account(user: User) -> AccountResource:
        return AccountResource.from_attributes_model(user)

    @staticmethod
    def update_account(user: User, payload: AccountUpdateRequest) -> AccountResource:
        update_data = payload.model_dump(exclude_unset=True, by_alias=False)
        if "username" in update_data:
            username = update_data["username"]
            existing_user = User.get_or_none(User.username == username)
            if existing_user is not None and existing_user.id != user.id:
                raise ApiError(409, "username_conflict", "Username already exists")
            user.username = username

        if "language" in update_data:
            raw_language = update_data["language"]
            language = normalize_language(raw_language)
            if language is None:
                raise ApiError(
                    422,
                    "invalid_language",
                    "语言不受支持",
                    params={"language": raw_language},
                )
            user.language = language

        user.save()
        return AccountService.get_account(user)

    @staticmethod
    def change_password(user: User, current_password: str, new_password: str) -> None:
        if not bcrypt.checkpw(
            current_password.encode("utf-8"), user.password_hash.encode("utf-8")
        ):
            raise ApiError(401, "invalid_credentials", "Current password is incorrect")

        user.password_hash = bcrypt.hashpw(
            new_password.encode("utf-8"), bcrypt.gensalt()
        ).decode("utf-8")
        user.save()
        UserRefreshToken.delete().execute()


class ApiKeyService:
    @staticmethod
    def list_api_keys() -> list[ApiKeyResource]:
        rows = ApiKey.select().order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        return [
            ApiKeyResource.from_peewee_model(
                row, extra={"recoverable": bool(row.key_value)}
            )
            for row in rows
        ]

    @staticmethod
    def create_api_key(name: str) -> ApiKeyCreatedResource:
        raw_key = f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
        row = ApiKey.create(
            name=name.strip(),
            key_hint=raw_key[:_KEY_HINT_LENGTH],
            key_hash=_hash_secret(raw_key),
            key_value=raw_key,
        )
        resource = ApiKeyResource.from_peewee_model(row, extra={"recoverable": True})
        return ApiKeyCreatedResource(**resource.model_dump(), key=raw_key)

    @staticmethod
    def get_api_key_secret(key_id: int) -> ApiKeySecretResource:
        row = ApiKey.get_or_none(ApiKey.id == key_id)
        if row is None:
            raise ApiError(404, "api_key_not_found", "API key not found")
        if not row.key_value:
            raise ApiError(
                409,
                "api_key_secret_unavailable",
                "This API key was created before secret storage was enabled; "
                "create a new key instead",
            )
        return ApiKeySecretResource(key=row.key_value)

    @staticmethod
    def delete_api_key(key_id: int) -> None:
        deleted = ApiKey.delete().where(ApiKey.id == key_id).execute()
        if not deleted:
            raise ApiError(404, "api_key_not_found", "API key not found")

    @staticmethod
    def authenticate(raw_key: str) -> User:
        """校验 API key 并返回单账号用户；last_used_at 做节流更新。"""
        row = ApiKey.get_or_none(ApiKey.key_hash == _hash_secret(raw_key))
        if row is None:
            raise ApiError(401, "unauthorized", "Invalid access token")

        now = utc_now_for_db()
        if (
            row.last_used_at is None
            or now - row.last_used_at > _LAST_USED_REFRESH_INTERVAL
        ):
            row.last_used_at = now
            row.save(only=[ApiKey.last_used_at])

        user = User.select().order_by(User.id).first()
        if user is None:
            raise ApiError(401, "unauthorized", "Invalid access token")
        return user
