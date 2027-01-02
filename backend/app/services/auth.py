from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError
from app.core.security import (
    generate_opaque_token,
    hash_password,
    hash_token,
    password_needs_rehash,
    slugify,
    utcnow,
    verify_dummy_password,
    verify_password,
)
from app.models.user import User, UserSession
from app.models.workspace import Membership, Workspace
from app.services.audit import record_audit_event


@dataclass(frozen=True)
class IssuedSession:
    session: UserSession
    raw_session_token: str
    raw_csrf_token: str


def create_user_session(
    db: Session,
    *,
    user: User,
    settings: Settings,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> IssuedSession:
    """Create a revocable opaque session and session-bound CSRF token."""
    raw_session_token = generate_opaque_token(32)
    raw_csrf_token = generate_opaque_token(32)
    now = utcnow()
    user_session = UserSession(
        user_id=user.id,
        token_hash=hash_token(raw_session_token),
        csrf_token_hash=hash_token(raw_csrf_token),
        expires_at=now + timedelta(hours=settings.session_ttl_hours),
        last_seen_at=now,
        ip_address=ip_address[:64] if ip_address else None,
        user_agent=user_agent[:255] if user_agent else None,
    )
    db.add(user_session)
    db.flush()
    return IssuedSession(
        session=user_session,
        raw_session_token=raw_session_token,
        raw_csrf_token=raw_csrf_token,
    )


def create_workspace_with_owner(
    db: Session,
    *,
    name: str,
    owner: User,
) -> Workspace:
    """Create a workspace with a unique slug and assign ``owner`` role."""
    suffix = uuid.uuid4().hex[:8]
    workspace = Workspace(
        name=name.strip(),
        slug=slugify(name, suffix=suffix),
        created_by=owner.id,
    )
    db.add(workspace)
    db.flush()

    membership = Membership(
        workspace_id=workspace.id,
        user_id=owner.id,
        role="owner",
    )
    db.add(membership)
    db.flush()
    return workspace


def register_user(
    db: Session,
    *,
    email: str,
    password: str,
    display_name: str,
    workspace_name: str | None,
    settings: Settings,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[User, IssuedSession, Workspace]:
    """Register a user, create their default workspace, and issue a session."""
    existing = db.execute(select(User.id).where(User.email == email)).scalar_one_or_none()
    if existing is not None:
        raise AppError(
            status_code=409,
            code="email_already_registered",
            message="An account with that email address already exists.",
        )

    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name.strip(),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise AppError(
            status_code=409,
            code="email_already_registered",
            message="An account with that email address already exists.",
        ) from exc

    default_ws_name = (
        workspace_name.strip() if workspace_name else f"{display_name.strip()}'s Space"
    )
    workspace = create_workspace_with_owner(db, name=default_ws_name, owner=user)
    issued = create_user_session(
        db,
        user=user,
        settings=settings,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    record_audit_event(
        db,
        event_type="auth.register",
        resource_type="user",
        workspace_id=workspace.id,
        actor_id=user.id,
        actor_type="user",
        outcome="succeeded",
        resource_id=user.id,
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(user)
    db.refresh(issued.session)
    db.refresh(workspace)
    return user, issued, workspace


def authenticate_user(
    db: Session,
    *,
    email: str,
    password: str,
    settings: Settings,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> tuple[User, IssuedSession]:
    """Verify credentials and issue a fresh revocable session."""
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None:
        verify_dummy_password(password)
        record_audit_event(
            db,
            event_type="auth.login_failed",
            resource_type="user",
            actor_type="anonymous",
            outcome="failed",
            ip_address=ip_address,
            metadata={"reason": "invalid_credentials"},
        )
        db.commit()
        raise AppError(
            status_code=401,
            code="invalid_credentials",
            message="Invalid email or password.",
        )

    if user.disabled_at is not None or not verify_password(user.password_hash, password):
        record_audit_event(
            db,
            event_type="auth.login_failed",
            resource_type="user",
            actor_id=user.id,
            actor_type="user",
            outcome="failed",
            resource_id=user.id,
            ip_address=ip_address,
            metadata={"reason": "disabled" if user.disabled_at else "invalid_credentials"},
        )
        db.commit()
        raise AppError(
            status_code=401,
            code="invalid_credentials",
            message="Invalid email or password.",
        )

    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)

    issued = create_user_session(
        db,
        user=user,
        settings=settings,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    record_audit_event(
        db,
        event_type="auth.login_succeeded",
        resource_type="session",
        actor_id=user.id,
        actor_type="user",
        outcome="succeeded",
        resource_id=issued.session.id,
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(user)
    db.refresh(issued.session)
    return user, issued


def revoke_session(
    db: Session,
    *,
    user_session: UserSession,
    ip_address: str | None = None,
) -> None:
    if user_session.revoked_at is None:
        user_session.revoked_at = utcnow()
        record_audit_event(
            db,
            event_type="auth.logout",
            resource_type="session",
            actor_id=user_session.user_id,
            actor_type="user",
            outcome="succeeded",
            resource_id=user_session.id,
            ip_address=ip_address,
        )
        db.commit()


def rotate_csrf_token(
    db: Session,
    *,
    user_session: UserSession,
    ip_address: str | None = None,
) -> str:
    raw_csrf = generate_opaque_token(32)
    user_session.csrf_token_hash = hash_token(raw_csrf)
    user_session.last_seen_at = utcnow()
    record_audit_event(
        db,
        event_type="auth.csrf_rotated",
        resource_type="session",
        actor_id=user_session.user_id,
        actor_type="user",
        outcome="succeeded",
        resource_id=user_session.id,
        ip_address=ip_address,
    )
    db.commit()
    return raw_csrf
