from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from adbandit.api.deps import Admin, CurrentUser, Db, Editor, Owner, Viewer
from adbandit.audit import record
from adbandit.changes import pause_everything
from adbandit.crypto import encrypt
from adbandit.db import set_context
from adbandit.guardrails import lock_workspace
from adbandit.models import (
    AdAccount,
    AuditEvent,
    Connection,
    Membership,
    Role,
    User,
    Workspace,
)
from adbandit.networks import get_network
from adbandit.worker import schedule_sync

router = APIRouter(tags=["workspaces"])

Micros = Field(gt=0, le=10**15, description="Millionths of one currency unit")


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    currency: str = Field(pattern="^[A-Z]{3}$")
    monthly_cap_micros: int = Micros
    campaign_daily_cap_micros: int = Micros


class LimitsIn(BaseModel):
    monthly_cap_micros: int = Micros
    campaign_daily_cap_micros: int = Micros


class WorkspaceOut(Out):
    id: UUID
    name: str
    currency: str
    monthly_cap_micros: int
    campaign_daily_cap_micros: int
    paused: bool


@router.post("/workspaces", status_code=201, response_model=WorkspaceOut)
def create_workspace(body: WorkspaceIn, session: Db, user: CurrentUser) -> Workspace:
    workspace = Workspace(id=uuid4(), paused=False, **body.model_dump())
    set_context(session, workspace_id=workspace.id)
    session.add(workspace)
    session.flush()
    session.add(Membership(workspace_id=workspace.id, user_id=user.id, role=Role.OWNER))
    record(session, workspace.id, f"user:{user.id}", "workspace.created", workspace.id)
    session.commit()
    return workspace


@router.get("/workspaces", response_model=list[WorkspaceOut])
def list_workspaces(session: Db, user: CurrentUser) -> Any:
    return session.scalars(select(Workspace).order_by(Workspace.created_at)).all()


@router.get("/workspaces/{workspace_id}", response_model=WorkspaceOut)
def get_workspace(access: Viewer) -> Workspace:
    return access.session.get_one(Workspace, access.workspace_id)


@router.put("/workspaces/{workspace_id}/limits", response_model=WorkspaceOut)
def set_limits(body: LimitsIn, access: Admin) -> Workspace:
    workspace = lock_workspace(access.session, access.workspace_id)
    before = {k: getattr(workspace, k) for k in LimitsIn.model_fields}
    for key, value in body.model_dump().items():
        setattr(workspace, key, value)
    record(
        access.session,
        workspace.id,
        access.actor,
        "limits.changed",
        workspace.id,
        {"before": before, "after": body.model_dump()},
    )
    access.session.commit()
    return workspace


class PauseIn(BaseModel):
    reason: str = Field(default="Paused by hand", max_length=500)


@router.post("/workspaces/{workspace_id}/pause", response_model=WorkspaceOut)
def pause_all(body: PauseIn, access: Editor) -> Workspace:
    """Stop every running campaign and block new spending."""
    pause_everything(
        access.session, access.workspace_id, reason=body.reason, user_id=access.user.id
    )
    access.session.commit()
    return access.session.get_one(Workspace, access.workspace_id)


@router.post("/workspaces/{workspace_id}/unpause", response_model=WorkspaceOut)
def allow_spending(access: Admin) -> Workspace:
    """Allow spending again. Campaigns stay paused until each one is resumed."""
    workspace = lock_workspace(access.session, access.workspace_id)
    workspace.paused = False
    record(access.session, workspace.id, access.actor, "workspace.unpaused", workspace.id)
    access.session.commit()
    return workspace


# --- Members ---------------------------------------------------------------------------------


class MemberIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)
    role: Role


class MemberOut(BaseModel):
    user_id: UUID
    email: str
    role: Role


@router.get("/workspaces/{workspace_id}/members")
def list_members(access: Viewer) -> list[MemberOut]:
    rows = access.session.execute(
        select(User.id, User.email, Membership.role)
        .join(Membership, Membership.user_id == User.id)
        .where(Membership.workspace_id == access.workspace_id)
        .order_by(User.email)
    )
    return [MemberOut(user_id=i, email=e, role=r) for i, e, r in rows]


@router.put("/workspaces/{workspace_id}/members")
def set_member(body: MemberIn, access: Owner) -> MemberOut:
    """Invite someone by email, or change the role they have."""
    session, email = access.session, body.email.lower()
    lock_workspace(session, access.workspace_id)
    session.execute(insert(User).values(email=email).on_conflict_do_nothing())
    user = session.scalars(select(User).where(User.email == email)).one()
    member = session.scalars(
        select(Membership).where(
            Membership.workspace_id == access.workspace_id, Membership.user_id == user.id
        )
    ).first()
    if member is None:
        member = Membership(workspace_id=access.workspace_id, user_id=user.id, role=body.role)
        session.add(member)
    else:
        if member.role == Role.OWNER and body.role != Role.OWNER:
            _keep_an_owner(access)
        member.role = body.role
    record(
        session,
        access.workspace_id,
        access.actor,
        "member.set",
        user.id,
        {"role": body.role},
    )
    session.commit()
    return MemberOut(user_id=user.id, email=user.email, role=body.role)


@router.delete("/workspaces/{workspace_id}/members/{user_id}", status_code=204)
def remove_member(user_id: UUID, access: Owner) -> None:
    lock_workspace(access.session, access.workspace_id)
    member = access.session.scalars(
        select(Membership).where(
            Membership.workspace_id == access.workspace_id, Membership.user_id == user_id
        )
    ).first()
    if member is None:
        raise HTTPException(404, "member not found")
    if member.role == Role.OWNER:
        _keep_an_owner(access)
    access.session.delete(member)
    record(access.session, access.workspace_id, access.actor, "member.removed", user_id)
    access.session.commit()


def _keep_an_owner(access: Owner) -> None:
    owners = access.session.scalars(
        select(Membership.id).where(
            Membership.workspace_id == access.workspace_id, Membership.role == Role.OWNER
        )
    ).all()
    if len(owners) == 1:
        raise HTTPException(409, "a workspace needs at least one owner")


# --- Network connections ---------------------------------------------------------------------


class ConnectionIn(BaseModel):
    network: str
    label: str = Field(min_length=1, max_length=100)


class AdAccountOut(Out):
    id: UUID
    network: str
    external_id: str
    name: str
    currency: str
    timezone: str


@router.post("/workspaces/{workspace_id}/connections", status_code=201)
def connect(body: ConnectionIn, access: Admin) -> list[AdAccountOut]:
    """Connect an ad network. Real networks will use their own sign-in page in phase 2."""
    try:
        network = get_network(body.network)
    except KeyError:
        raise HTTPException(422, f"{body.network} cannot be connected yet") from None
    session = access.session
    token = f"simulated-{uuid4().hex}"
    connection = Connection(
        workspace_id=access.workspace_id,
        network=body.network,
        label=body.label,
        token_encrypted=encrypt(token),
    )
    session.add(connection)
    session.flush()
    accounts = [
        AdAccount(
            workspace_id=access.workspace_id,
            connection_id=connection.id,
            network=body.network,
            external_id=info.external_id,
            name=info.name,
            currency=info.currency,
            timezone=info.timezone,
        )
        for info in network.accounts(token)
    ]
    session.add_all(accounts)
    session.flush()
    for account in accounts:
        schedule_sync(session, access.workspace_id, account.id)
    record(
        session,
        access.workspace_id,
        access.actor,
        "network.connected",
        connection.id,
        {"network": body.network},
    )
    session.commit()
    return [AdAccountOut.model_validate(a) for a in accounts]


@router.get("/workspaces/{workspace_id}/ad-accounts", response_model=list[AdAccountOut])
def list_ad_accounts(access: Viewer) -> Any:
    return access.session.scalars(select(AdAccount).order_by(AdAccount.created_at)).all()


# --- History ---------------------------------------------------------------------------------


class AuditOut(Out):
    created_at: datetime
    actor: str
    action: str
    subject: str
    data: dict[str, Any]


@router.get("/workspaces/{workspace_id}/audit", response_model=list[AuditOut])
def audit_log(access: Viewer, before: datetime | None = None) -> Any:
    """The newest 100 events, or the 100 before a given time."""
    query = select(AuditEvent).order_by(AuditEvent.created_at.desc(), AuditEvent.id).limit(100)
    if before:
        query = query.where(AuditEvent.created_at < before)
    return access.session.scalars(query).all()
