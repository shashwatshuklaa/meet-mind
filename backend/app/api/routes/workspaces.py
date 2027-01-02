from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    get_auth_context,
    get_client_ip,
    require_csrf,
    require_workspace_access,
)
from app.core.errors import AppError
from app.db.session import get_db_session
from app.models.user import User
from app.models.workspace import Membership, Workspace
from app.schemas.workspace import (
    MemberAddRequest,
    MemberResponse,
    MemberUpdateRequest,
    WorkspaceCreateRequest,
    WorkspaceResponse,
    WorkspaceUpdateRequest,
)
from app.services.audit import record_audit_event
from app.services.auth import create_workspace_with_owner

router = APIRouter(prefix="/workspaces", tags=["workspaces"])


def _to_workspace_response(workspace: Workspace, membership: Membership) -> WorkspaceResponse:
    return WorkspaceResponse(
        id=workspace.id,
        name=workspace.name,
        slug=workspace.slug,
        storage_quota_bytes=workspace.storage_quota_bytes,
        role=membership.role,  # type: ignore[arg-type]
        created_at=workspace.created_at,
        updated_at=workspace.updated_at,
    )


@router.get("", response_model=list[WorkspaceResponse])
def list_workspaces(
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[WorkspaceResponse]:
    rows = db.execute(
        select(Workspace, Membership)
        .join(Membership, Membership.workspace_id == Workspace.id)
        .where(Membership.user_id == auth.user.id)
        .order_by(Workspace.created_at.asc())
    ).all()
    return [_to_workspace_response(ws, mem) for ws, mem in rows]


@router.post("", response_model=WorkspaceResponse, status_code=status.HTTP_201_CREATED)
def create_workspace(
    payload: WorkspaceCreateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> WorkspaceResponse:
    workspace = create_workspace_with_owner(db, name=payload.name, owner=auth.user)
    record_audit_event(
        db,
        event_type="workspace.created",
        resource_type="workspace",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=workspace.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(workspace)
    membership = db.execute(
        select(Membership).where(
            Membership.workspace_id == workspace.id,
            Membership.user_id == auth.user.id,
        )
    ).scalar_one()
    return _to_workspace_response(workspace, membership)


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
def get_workspace(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> WorkspaceResponse:
    workspace, membership = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer"
    )
    return _to_workspace_response(workspace, membership)


@router.patch("/{workspace_id}", response_model=WorkspaceResponse)
def update_workspace(
    workspace_id: uuid.UUID,
    payload: WorkspaceUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> WorkspaceResponse:
    workspace, membership = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner"
    )
    new_name = payload.name.strip()
    changed = workspace.name != new_name
    workspace.name = new_name
    if changed:
        record_audit_event(
            db,
            event_type="workspace.updated",
            resource_type="workspace",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=workspace.id,
            ip_address=get_client_ip(request),
            metadata={"changed_fields": ["name"]},
        )
        db.commit()
        db.refresh(workspace)
    return _to_workspace_response(workspace, membership)


@router.get("/{workspace_id}/members", response_model=list[MemberResponse])
def list_members(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[MemberResponse]:
    require_workspace_access(db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer")
    rows = db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.workspace_id == workspace_id)
        .order_by(Membership.created_at.asc())
    ).all()
    return [
        MemberResponse(
            workspace_id=mem.workspace_id,
            user_id=user.id,
            email=user.email,
            display_name=user.display_name,
            role=mem.role,  # type: ignore[arg-type]
            created_at=mem.created_at,
        )
        for mem, user in rows
    ]


@router.post(
    "/{workspace_id}/members",
    response_model=MemberResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_member(
    workspace_id: uuid.UUID,
    payload: MemberAddRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MemberResponse:
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner"
    )
    target_user = db.execute(select(User).where(User.email == payload.email)).scalar_one_or_none()
    if target_user is None or target_user.disabled_at is not None:
        raise AppError(
            status_code=404,
            code="user_not_found",
            message="No active account found with that email address.",
        )

    existing = db.execute(
        select(Membership).where(
            Membership.workspace_id == workspace.id,
            Membership.user_id == target_user.id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise AppError(
            status_code=409,
            code="member_already_exists",
            message="That user is already a member of this workspace.",
        )

    membership = Membership(
        workspace_id=workspace.id,
        user_id=target_user.id,
        role=payload.role,
    )
    db.add(membership)
    record_audit_event(
        db,
        event_type="workspace.member_added",
        resource_type="membership",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=target_user.id,
        ip_address=get_client_ip(request),
        metadata={"role": payload.role},
    )
    db.commit()
    db.refresh(membership)
    return MemberResponse(
        workspace_id=membership.workspace_id,
        user_id=target_user.id,
        email=target_user.email,
        display_name=target_user.display_name,
        role=membership.role,  # type: ignore[arg-type]
        created_at=membership.created_at,
    )


def _count_owners(db: Session, workspace_id: uuid.UUID) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(Membership)
            .where(Membership.workspace_id == workspace_id, Membership.role == "owner")
        ).scalar_one()
    )


@router.patch("/{workspace_id}/members/{member_user_id}", response_model=MemberResponse)
def update_member_role(
    workspace_id: uuid.UUID,
    member_user_id: uuid.UUID,
    payload: MemberUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MemberResponse:
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner"
    )
    row = db.execute(
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.workspace_id == workspace.id, Membership.user_id == member_user_id)
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=404,
            code="member_not_found",
            message="Workspace member not found.",
        )

    membership, user = row
    if (
        membership.role == "owner"
        and payload.role != "owner"
        and _count_owners(db, workspace.id) <= 1
    ):
        raise AppError(
            status_code=409,
            code="last_owner_required",
            message="A workspace must retain at least one owner.",
        )

    previous_role = membership.role
    membership.role = payload.role
    record_audit_event(
        db,
        event_type="workspace.member_role_updated",
        resource_type="membership",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=user.id,
        ip_address=get_client_ip(request),
        metadata={"previous_role": previous_role, "new_role": payload.role},
    )
    db.commit()
    db.refresh(membership)
    return MemberResponse(
        workspace_id=membership.workspace_id,
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=membership.role,  # type: ignore[arg-type]
        created_at=membership.created_at,
    )


@router.delete(
    "/{workspace_id}/members/{member_user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def remove_member(
    workspace_id: uuid.UUID,
    member_user_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> None:
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner"
    )
    membership = db.execute(
        select(Membership).where(
            Membership.workspace_id == workspace.id,
            Membership.user_id == member_user_id,
        )
    ).scalar_one_or_none()
    if membership is None:
        raise AppError(
            status_code=404,
            code="member_not_found",
            message="Workspace member not found.",
        )

    if membership.role == "owner" and _count_owners(db, workspace.id) <= 1:
        raise AppError(
            status_code=409,
            code="last_owner_required",
            message="A workspace must retain at least one owner.",
        )

    removed_role = membership.role
    db.delete(membership)
    record_audit_event(
        db,
        event_type="workspace.member_removed",
        resource_type="membership",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=member_user_id,
        ip_address=get_client_ip(request),
        metadata={"removed_role": removed_role},
    )
    db.commit()
