from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    check_origin_header,
    enforce_rate_limit,
    get_auth_context,
    get_client_ip,
    get_login_email_rate_limiter,
    get_login_ip_rate_limiter,
    get_register_rate_limiter,
    require_csrf,
)
from app.core.config import Settings, get_settings
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.session import get_db_session
from app.schemas.auth import (
    AuthSessionResponse,
    CsrfResponse,
    LoginRequest,
    RegisterRequest,
    SessionInfoResponse,
    UserResponse,
)
from app.services.auth import (
    IssuedSession,
    authenticate_user,
    register_user,
    revoke_session,
    rotate_csrf_token,
)

router = APIRouter(prefix="/auth", tags=["auth"])


def _set_auth_cookies(response: Response, issued: IssuedSession, settings: Settings) -> None:
    max_age = settings.session_ttl_hours * 3600
    response.set_cookie(
        key=settings.session_cookie_name,
        value=issued.raw_session_token,
        max_age=max_age,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=issued.raw_csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )


def _clear_auth_cookies(response: Response, settings: Settings) -> None:
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    response.delete_cookie(key=settings.csrf_cookie_name, path="/")


def _enforce_rate_limit(limiter: SlidingWindowRateLimiter, key: str) -> None:
    enforce_rate_limit(
        limiter,
        key,
        message="Too many authentication attempts. Please try again shortly.",
    )


@router.post(
    "/register",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(check_origin_header)],
)
def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_register_rate_limiter),
) -> AuthSessionResponse:
    client_ip = get_client_ip(request)
    _enforce_rate_limit(limiter, f"register:{client_ip}")

    user, issued, _workspace = register_user(
        db,
        email=payload.email,
        password=payload.password,
        display_name=payload.display_name,
        workspace_name=payload.workspace_name,
        settings=settings,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    _set_auth_cookies(response, issued, settings)
    return AuthSessionResponse(
        user=UserResponse.model_validate(user),
        csrf_token=issued.raw_csrf_token,
        session_expires_at=issued.session.expires_at,
    )


@router.post(
    "/login",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(check_origin_header)],
)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    ip_limiter: SlidingWindowRateLimiter = Depends(get_login_ip_rate_limiter),
    email_limiter: SlidingWindowRateLimiter = Depends(get_login_email_rate_limiter),
) -> AuthSessionResponse:
    client_ip = get_client_ip(request)
    _enforce_rate_limit(ip_limiter, f"login_ip:{client_ip}")
    _enforce_rate_limit(email_limiter, f"login_email:{payload.email}")

    user, issued = authenticate_user(
        db,
        email=payload.email,
        password=payload.password,
        settings=settings,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    _set_auth_cookies(response, issued, settings)
    return AuthSessionResponse(
        user=UserResponse.model_validate(user),
        csrf_token=issued.raw_csrf_token,
        session_expires_at=issued.session.expires_at,
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> None:
    revoke_session(db, user_session=auth.session, ip_address=get_client_ip(request))
    _clear_auth_cookies(response, settings)


@router.get("/me", response_model=SessionInfoResponse)
def get_me(
    auth: AuthContext = Depends(get_auth_context),
    settings: Settings = Depends(get_settings),
) -> SessionInfoResponse:
    return SessionInfoResponse(
        user=UserResponse.model_validate(auth.user),
        session_expires_at=auth.session.expires_at,
        csrf_header_name=settings.csrf_header_name,
    )


@router.get("/csrf", response_model=CsrfResponse)
def refresh_csrf(
    request: Request,
    response: Response,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> CsrfResponse:
    raw_csrf = rotate_csrf_token(
        db,
        user_session=auth.session,
        ip_address=get_client_ip(request),
    )
    response.set_cookie(
        key=settings.csrf_cookie_name,
        value=raw_csrf,
        max_age=settings.session_ttl_hours * 3600,
        httponly=False,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )
    return CsrfResponse(csrf_token=raw_csrf, csrf_header_name=settings.csrf_header_name)
