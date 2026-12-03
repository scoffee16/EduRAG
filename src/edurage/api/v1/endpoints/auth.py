"""Authentication endpoints for admin login and session discovery."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from edurage.api.auth import (
    AuthenticatedUser,
    authenticate_user,
    create_access_token,
    get_auth_session_factory,
    get_auth_settings,
    get_current_user_optional,
)
from edurage.api.errors import APIError
from edurage.api.middleware import IPRateLimiter, extract_client_ip
from edurage.core.config import Settings

router = APIRouter(prefix="/auth", tags=["auth"])
_FALLBACK_LOGIN_LIMITER: IPRateLimiter | None = None


def _get_login_limiter(request: Request, settings: Settings) -> IPRateLimiter:
    limiter = getattr(request.app.state, "login_limiter", None)
    if isinstance(limiter, IPRateLimiter):
        return limiter
    global _FALLBACK_LOGIN_LIMITER
    if _FALLBACK_LOGIN_LIMITER is None:
        _FALLBACK_LOGIN_LIMITER = IPRateLimiter(
            settings.auth_login_rate_limit_per_minute,
            max_ips=settings.rate_limit_max_ips,
        )
    return _FALLBACK_LOGIN_LIMITER


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class UserSummary(BaseModel):
    id: str
    username: str
    role: str


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserSummary


class AuthStatusResponse(BaseModel):
    authenticated: bool
    auth_required: bool
    user: UserSummary | None = None


@router.post("/login", response_model=LoginResponse)
def login(
    http_request: Request,
    payload: LoginRequest,
    settings: Annotated[Settings, Depends(get_auth_settings)],
    session_factory: Annotated[sessionmaker[Session], Depends(get_auth_session_factory)],
) -> LoginResponse:
    client_ip = extract_client_ip(
        http_request, trust_proxy_headers=settings.trust_proxy_headers
    )
    limiter = _get_login_limiter(http_request, settings)
    if not limiter.allow(client_ip):
        raise APIError(
            429,
            "login_rate_limited",
            "登录尝试过于频繁，请 1 分钟后再试",
            headers={"Retry-After": "60"},
        )
    user = authenticate_user(
        session_factory, settings, payload.username, payload.password
    )
    token = create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        settings=settings,
    )
    return LoginResponse(
        access_token=token,
        user=UserSummary(id=user.id, username=user.username, role=user.role),
    )


@router.get("/me", response_model=AuthStatusResponse)
def auth_status(
    settings: Annotated[Settings, Depends(get_auth_settings)],
    user: Annotated[AuthenticatedUser | None, Depends(get_current_user_optional)] = None,
) -> AuthStatusResponse:
    return AuthStatusResponse(
        authenticated=user is not None,
        auth_required=settings.auth_required,
        user=(
            UserSummary(id=user.id, username=user.username, role=user.role)
            if user is not None
            else None
        ),
    )
