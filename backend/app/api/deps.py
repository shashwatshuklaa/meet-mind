from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import constant_time_equals, hash_token, utcnow
from app.db.session import get_db_session
from app.models.meeting import Meeting
from app.models.user import User, UserSession
from app.models.workspace import ROLE_RANK, Membership, Workspace, WorkspaceRole
from app.services.audit import record_security_audit_event, reset_security_audit_rate_limiter
from app.services.storage import LocalAudioStorage

# Module-level single-process rate limiters keyed by (scope, max_attempts, window_seconds).
_rate_limiter_cache: dict[tuple[str, int, int], SlidingWindowRateLimiter] = {}


def _get_scoped_limiter(
    scope: str, *, max_attempts: int, window_seconds: int
) -> SlidingWindowRateLimiter:
    key = (scope, max_attempts, window_seconds)
    limiter = _rate_limiter_cache.get(key)
    if limiter is None:
        limiter = SlidingWindowRateLimiter(
            max_attempts=max_attempts,
            window_seconds=window_seconds,
        )
        _rate_limiter_cache[key] = limiter
    return limiter


def get_auth_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "auth",
        max_attempts=settings.auth_rate_limit_max_attempts,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )


def get_login_ip_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "auth_login_ip",
        max_attempts=settings.auth_rate_limit_max_attempts,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )


def get_login_email_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "auth_login_email",
        max_attempts=settings.auth_rate_limit_max_attempts,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )


def get_register_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "auth_register",
        max_attempts=settings.auth_rate_limit_max_attempts,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )


def get_upload_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "upload",
        max_attempts=settings.upload_rate_limit_max_attempts,
        window_seconds=settings.upload_rate_limit_window_seconds,
    )


def get_transcribe_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "transcribe",
        max_attempts=settings.transcribe_rate_limit_max_attempts,
        window_seconds=settings.transcribe_rate_limit_window_seconds,
    )


def get_extract_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "extract",
        max_attempts=settings.extract_rate_limit_max_attempts,
        window_seconds=settings.extract_rate_limit_window_seconds,
    )


def get_embed_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "embed",
        max_attempts=settings.extract_rate_limit_max_attempts,
        window_seconds=settings.extract_rate_limit_window_seconds,
    )


def get_search_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "search",
        max_attempts=settings.search_rate_limit_max_attempts,
        window_seconds=settings.search_rate_limit_window_seconds,
    )


def get_job_retry_rate_limiter(
    settings: Settings = Depends(get_settings),
) -> SlidingWindowRateLimiter:
    return _get_scoped_limiter(
        "job_retry",
        max_attempts=settings.job_retry_rate_limit_max_attempts,
        window_seconds=settings.job_retry_rate_limit_window_seconds,
    )


def enforce_rate_limit(
    limiter: SlidingWindowRateLimiter,
    key: str,
    *,
    message: str = "Too many requests. Please try again shortly.",
) -> None:
    """Enforce a sliding-window limit and raise a standard HTTP 429 AppError."""
    allowed, retry_after = limiter.check_and_record(key)
    if not allowed:
        raise AppError(
            status_code=429,
            code="rate_limit_exceeded",
            message=message,
            headers={"Retry-After": str(retry_after)},
        )


def reset_auth_rate_limiters() -> None:
    """Clear in-memory rate limiters (used by automated tests)."""
    for limiter in _rate_limiter_cache.values():
        limiter.reset()
    reset_security_audit_rate_limiter()


def get_audio_storage(settings: Settings = Depends(get_settings)) -> LocalAudioStorage:
    return LocalAudioStorage(settings.storage_dir)


def get_client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_origin_header(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """Defense-in-depth Origin check for unauthenticated auth mutations."""
    origin = request.headers.get("origin")
    if origin is None:
        return
    if origin.rstrip("/") not in {o.rstrip("/") for o in settings.cors_origins_list}:
        raise AppError(
            status_code=403,
            code="origin_not_allowed",
            message="Request origin is not permitted.",
        )


@dataclass(frozen=True)
class AuthContext:
    user: User
    session: UserSession


def get_auth_context(
    request: Request,
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    raw_token = request.cookies.get(settings.session_cookie_name)
    if not raw_token:
        raise AppError(
            status_code=401,
            code="authentication_required",
            message="Authentication required.",
        )

    token_digest = hash_token(raw_token)
    row = db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(UserSession.token_hash == token_digest)
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=401,
            code="invalid_session",
            message="Session is invalid or has expired.",
        )

    user_session, user = row
    now = utcnow()
    if (
        user_session.revoked_at is not None
        or user_session.expires_at <= now
        or user.disabled_at is not None
    ):
        raise AppError(
            status_code=401,
            code="session_expired",
            message="Session is invalid or has expired.",
        )

    return AuthContext(user=user, session=user_session)


def require_csrf(
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    """Require a valid session-bound CSRF token on mutating cookie requests."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return auth

    header_token = request.headers.get(settings.csrf_header_name)
    if not header_token or not constant_time_equals(auth.session.csrf_token_hash, header_token):
        record_security_audit_event(
            db,
            event_type="security.csrf_failed",
            resource_type="session",
            rate_limit_key=f"csrf:{auth.user.id}",
            workspace_id=None,
            actor_id=auth.user.id,
            actor_type="user",
            outcome="denied",
            resource_id=auth.session.id,
            ip_address=get_client_ip(request),
            metadata={"reason": "csrf_validation_failed", "http_method": request.method},
        )
        raise AppError(
            status_code=403,
            code="csrf_validation_failed",
            message="Missing or invalid CSRF token.",
        )
    return auth


def require_workspace_access(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    min_role: WorkspaceRole = "viewer",
) -> tuple[Workspace, Membership]:
    """Verify user belongs to workspace and meets minimum role.

    Returns 404 for unknown workspace or non-membership to avoid cross-tenant
    existence disclosure, and 403 when an existing member lacks permission.
    """
    row = db.execute(
        select(Workspace, Membership)
        .join(Membership, Membership.workspace_id == Workspace.id)
        .where(Workspace.id == workspace_id, Membership.user_id == user_id)
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=404,
            code="workspace_not_found",
            message="Workspace not found.",
        )

    workspace, membership = row
    if ROLE_RANK[membership.role] < ROLE_RANK[min_role]:
        record_security_audit_event(
            db,
            event_type="security.access_denied",
            resource_type="workspace",
            rate_limit_key=f"authz:{user_id}:{workspace.id}",
            workspace_id=workspace.id,
            actor_id=user_id,
            actor_type="user",
            outcome="denied",
            resource_id=workspace.id,
            metadata={
                "reason": "insufficient_permissions",
                "required_role": min_role,
                "actual_role": membership.role,
            },
        )
        raise AppError(
            status_code=403,
            code="insufficient_permissions",
            message=f"This action requires the '{min_role}' role or higher.",
        )
    return workspace, membership


def require_meeting_access(
    db: Session,
    *,
    meeting_id: uuid.UUID,
    user_id: uuid.UUID,
    min_role: WorkspaceRole = "viewer",
) -> tuple[Meeting, Workspace, Membership]:
    """Verify meeting exists in a workspace accessible to the caller."""
    row = db.execute(
        select(Meeting, Workspace, Membership)
        .join(Workspace, Workspace.id == Meeting.workspace_id)
        .join(Membership, Membership.workspace_id == Workspace.id)
        .where(
            Meeting.id == meeting_id,
            Meeting.deleted_at.is_(None),
            Membership.user_id == user_id,
        )
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=404,
            code="meeting_not_found",
            message="Meeting not found.",
        )

    meeting, workspace, membership = row
    if ROLE_RANK[membership.role] < ROLE_RANK[min_role]:
        record_security_audit_event(
            db,
            event_type="security.access_denied",
            resource_type="meeting",
            rate_limit_key=f"authz:{user_id}:{workspace.id}",
            workspace_id=workspace.id,
            actor_id=user_id,
            actor_type="user",
            outcome="denied",
            resource_id=meeting.id,
            metadata={
                "reason": "insufficient_permissions",
                "required_role": min_role,
                "actual_role": membership.role,
            },
        )
        raise AppError(
            status_code=403,
            code="insufficient_permissions",
            message=f"This action requires the '{min_role}' role or higher.",
        )
    return meeting, workspace, membership
