"""JWT authentication, password hashing, session extraction, and fail-closed checks."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

import jwt
from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from edurage.api.errors import APIError
from edurage.core.config import Settings, get_settings
from edurage.db.engine import get_session_factory
from edurage.db.models import User

_PLACEHOLDER_PREFIX = "replace-with-"
_MIN_SECRET_LENGTH = 16
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthenticatedUser:
    id: str
    username: str
    role: str


def validate_auth_settings(settings: Settings) -> None:
    """Fail closed when auth is required but JWT secret is missing or placeholder."""

    if not settings.auth_required:
        return
    secret = (settings.jwt_secret or "").strip()
    if not secret or secret.startswith(_PLACEHOLDER_PREFIX) or len(secret) < _MIN_SECRET_LENGTH:
        raise RuntimeError(
            "EDURAGE_JWT_SECRET must be set to a strong non-placeholder secret "
            f"(>= {_MIN_SECRET_LENGTH} chars) when EDURAGE_AUTH_REQUIRED=true"
        )


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    parts = (stored_hash or "").split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except (ValueError, TypeError):
        return False
    candidate = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p)
    return hmac.compare_digest(candidate, expected)


def create_access_token(
    *,
    user_id: str,
    username: str,
    role: str,
    settings: Settings,
) -> str:
    now = datetime.now(UTC)
    expire_minutes = max(5, int(settings.jwt_expire_minutes))
    payload = {
        "sub": user_id,
        "username": username,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_access_token(token: str, settings: Settings) -> AuthenticatedUser:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise APIError(401, "unauthorized", "无效或已过期的登录凭据") from exc
    user_id = str(payload.get("sub") or "").strip()
    username = str(payload.get("username") or "").strip()
    role = str(payload.get("role") or "member").strip()
    if not user_id or not username:
        raise APIError(401, "unauthorized", "登录凭据载荷不完整")
    return AuthenticatedUser(id=user_id, username=username, role=role)


def ensure_bootstrap_admin(
    session_factory: sessionmaker[Session],
    settings: Settings,
) -> None:
    """Create or sync the configured bootstrap admin account when configured."""

    username = (settings.admin_username or "").strip()
    password = (settings.admin_password or "").strip()
    if not username or not password or password.startswith(_PLACEHOLDER_PREFIX):
        return
    with session_factory.begin() as session:
        existing = session.scalar(select(User).where(User.username == username))
        if existing is None:
            session.add(
                User(
                    username=username,
                    password_hash=hash_password(password),
                    role="admin",
                    is_active=True,
                )
            )
            return
        if not verify_password(password, existing.password_hash):
            existing.password_hash = hash_password(password)
        existing.role = "admin"
        existing.is_active = True


def extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise APIError(401, "unauthorized", "Authorization 请求头格式必须为 Bearer <token>")
    return token.strip()


def extract_client_session_id(x_session_id: str | None) -> str | None:
    if not x_session_id:
        return None
    cleaned = x_session_id.strip()
    if not cleaned:
        return None
    if not _SESSION_ID_RE.match(cleaned):
        return None
    return cleaned


def get_auth_settings() -> Settings:
    return get_settings()


def get_auth_session_factory() -> sessionmaker[Session]:
    return get_session_factory(get_settings())


def get_current_user_optional(
    authorization: Annotated[str | None, Header()] = None,
    settings: Annotated[Settings, Depends(get_auth_settings)] = None,
) -> AuthenticatedUser | None:
    token = extract_bearer_token(authorization)
    if token is None:
        return None
    resolved = settings or get_settings()
    return decode_access_token(token, resolved)


def require_admin(
    user: Annotated[AuthenticatedUser | None, Depends(get_current_user_optional)] = None,
    settings: Annotated[Settings, Depends(get_auth_settings)] = None,
) -> AuthenticatedUser | None:
    """Enforce Admin JWT on write endpoints when auth is enabled (or token is sent)."""

    resolved = settings or get_settings()
    if user is None:
        if resolved.auth_required:
            raise APIError(401, "unauthorized", "需要管理员登录后才能执行此操作")
        return None
    if user.role != "admin":
        raise APIError(403, "forbidden", "仅管理员可执行此操作")
    return user


def is_course_visible(
    *,
    visibility: str | None,
    owner_id: UUID | str | None,
    user: AuthenticatedUser | None,
) -> bool:
    if user is not None and user.role == "admin":
        return True
    if str(visibility or "public").lower() == "public":
        return True
    return bool(user is not None and owner_id is not None and str(owner_id) == user.id)


def authenticate_user(
    session_factory: sessionmaker[Session],
    settings: Settings,
    username: str,
    password: str,
) -> AuthenticatedUser:
    cleaned_user = (username or "").strip()
    if not cleaned_user or not password:
        raise APIError(401, "invalid_credentials", "用户名或密码错误")

    try:
        with session_factory() as session:
            user = session.scalar(select(User).where(User.username == cleaned_user))
            if user is not None:
                if not user.is_active:
                    raise APIError(403, "account_disabled", "账号已被禁用")
                if not verify_password(password, user.password_hash):
                    raise APIError(401, "invalid_credentials", "用户名或密码错误")
                return AuthenticatedUser(
                    id=str(user.id),
                    username=user.username,
                    role=user.role,
                )
    except APIError:
        raise
    except SQLAlchemyError as exc:
        logger.debug("auth DB lookup fell back to bootstrap config: %s", exc)
        user = None

    # Allow configured bootstrap admin fallback if DB bootstrap has not run yet.
    admin_user = (settings.admin_username or "").strip()
    admin_pass = (settings.admin_password or "").strip()
    if (
        admin_user
        and admin_pass
        and not admin_pass.startswith(_PLACEHOLDER_PREFIX)
        and hmac.compare_digest(cleaned_user, admin_user)
        and hmac.compare_digest(password, admin_pass)
    ):
        try:
            ensure_bootstrap_admin(session_factory, settings)
            with session_factory() as session:
                created = session.scalar(select(User).where(User.username == admin_user))
                if created is not None:
                    return AuthenticatedUser(
                        id=str(created.id),
                        username=created.username,
                        role=created.role,
                    )
        except SQLAlchemyError as exc:
            logger.debug("bootstrap admin persistence skipped: %s", exc)
        return AuthenticatedUser(
            id="00000000-0000-0000-0000-000000000001",
            username=admin_user,
            role="admin",
        )

    raise APIError(401, "invalid_credentials", "用户名或密码错误")


def get_session_identity(
    request: Request,
    x_session_id: Annotated[str | None, Header(alias="X-Session-ID")] = None,
    user: Annotated[AuthenticatedUser | None, Depends(get_current_user_optional)] = None,
) -> tuple[str | None, str | None]:
    del request
    return extract_client_session_id(x_session_id), (user.id if user is not None else None)


def parse_uuid_or_none(value: str | None) -> Any:
    if not value:
        return None
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None
