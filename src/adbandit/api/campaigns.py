from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from adbandit import changes
from adbandit.api.deps import Access, Admin, Editor, Viewer
from adbandit.api.workspaces import Micros, Out
from adbandit.audit import record
from adbandit.brief import Brief
from adbandit.errors import Conflict, NotFound
from adbandit.guardrails import lock_workspace
from adbandit.models import (
    AdAccount,
    CampaignPlan,
    CampaignStatus,
    Change,
    ChangeAction,
    ChangeSource,
    ChangeStatus,
    NetworkCampaign,
)
from adbandit.networks import get_network
from adbandit.networks.base import UnsupportedBrief

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["campaigns"])

IdempotencyKey = Annotated[
    str | None,
    Header(max_length=200, description="Send the same key when retrying to avoid a duplicate"),
]


class TargetIn(BaseModel):
    ad_account_id: UUID
    daily_budget_micros: int = Micros


class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    brief: Brief
    targets: list[TargetIn] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _one_target_per_account(self) -> "CampaignIn":
        if len({t.ad_account_id for t in self.targets}) != len(self.targets):
            raise ValueError("list each ad account once")
        return self


class NetworkCampaignOut(Out):
    id: UUID
    ad_account_id: UUID
    status: CampaignStatus
    daily_budget_micros: int
    objects: list[dict[str, Any]]
    warnings: list[str]
    error: str | None


class CampaignOut(BaseModel):
    id: UUID
    name: str
    brief: Brief
    networks: list[NetworkCampaignOut]


class ChangeOut(Out):
    id: UUID
    network_campaign_id: UUID
    action: ChangeAction
    source: ChangeSource
    reason: str
    before: dict[str, Any]
    after: dict[str, Any]
    status: ChangeStatus
    requested_by: UUID | None
    decided_by: UUID | None
    created_at: datetime
    finished_at: datetime | None
    error: str | None


def _campaign_out(access: Access, plan: CampaignPlan) -> CampaignOut:
    networks = access.session.scalars(
        select(NetworkCampaign)
        .where(NetworkCampaign.plan_id == plan.id)
        .order_by(NetworkCampaign.created_at, NetworkCampaign.id)
    ).all()
    return CampaignOut(
        id=plan.id,
        name=plan.name,
        brief=Brief.model_validate(plan.brief),
        networks=[NetworkCampaignOut.model_validate(n) for n in networks],
    )


def _plan(access: Access, campaign_id: UUID) -> CampaignPlan:
    plan = access.session.get(CampaignPlan, campaign_id)
    if plan is None:
        raise NotFound("campaign not found")
    return plan


@router.post("/campaigns", status_code=201)
def create_campaign(
    body: CampaignIn, access: Editor, idempotency_key: IdempotencyKey = None
) -> CampaignOut:
    """Save a draft and show exactly what each network would get. Nothing is sent yet."""
    session = access.session
    workspace = lock_workspace(session, access.workspace_id)
    brief = body.brief.model_dump(mode="json")
    if idempotency_key:
        earlier = session.scalars(
            select(CampaignPlan).where(CampaignPlan.idempotency_key == idempotency_key)
        ).first()
        if earlier:
            if (earlier.name, earlier.brief) != (body.name, brief):
                raise Conflict("this Idempotency-Key was used for a different request")
            return _campaign_out(access, earlier)

    plan = CampaignPlan(
        workspace_id=access.workspace_id,
        name=body.name,
        brief=brief,
        idempotency_key=idempotency_key,
        created_by=access.user.id,
    )
    session.add(plan)
    session.flush()
    problems = []
    for target in body.targets:
        account = session.get(AdAccount, target.ad_account_id)
        if account is None:
            raise NotFound("ad account not found")
        if account.currency != workspace.currency:
            problems.append(f"{account.name} uses {account.currency}, not {workspace.currency}")
            continue
        try:
            planned = get_network(account.network).plan(body.brief, target.daily_budget_micros)
        except UnsupportedBrief as e:
            problems += [f"{account.name}: {p}" for p in e.problems]
            continue
        session.add(
            NetworkCampaign(
                workspace_id=access.workspace_id,
                plan_id=plan.id,
                ad_account_id=account.id,
                daily_budget_micros=target.daily_budget_micros,
                objects=[vars(o) for o in planned.objects],
                warnings=planned.warnings,
            )
        )
    if problems:
        raise HTTPException(422, problems)
    record(session, access.workspace_id, access.actor, "campaign.created", plan.id)
    session.commit()
    return _campaign_out(access, plan)


@router.get("/campaigns")
def list_campaigns(access: Viewer) -> list[CampaignOut]:
    plans = access.session.scalars(
        select(CampaignPlan).order_by(CampaignPlan.created_at.desc()).limit(100)
    )
    return [_campaign_out(access, p) for p in plans.all()]


@router.get("/campaigns/{campaign_id}")
def get_campaign(campaign_id: UUID, access: Viewer) -> CampaignOut:
    return _campaign_out(access, _plan(access, campaign_id))


@router.post("/campaigns/{campaign_id}/launch", status_code=201, response_model=list[ChangeOut])
def request_launch(
    campaign_id: UUID, access: Editor, idempotency_key: IdempotencyKey = None
) -> Any:
    """Ask to launch on every network in the campaign. All are asked for, or none."""
    plan = _plan(access, campaign_id)
    targets = access.session.scalars(
        select(NetworkCampaign).where(NetworkCampaign.plan_id == plan.id)
    ).all()
    requested, alongside = [], 0
    for target in targets:
        requested.append(
            changes.propose(
                access.session,
                access.workspace_id,
                target.id,
                ChangeAction.LAUNCH,
                source=ChangeSource.USER,
                reason=f"Launch {plan.name}",
                requested_by=access.user.id,
                idempotency_key=f"{idempotency_key}:{target.id}" if idempotency_key else None,
                planned_alongside_micros=alongside,
            )
        )
        alongside += target.daily_budget_micros
    access.session.commit()
    return requested


class ChangeIn(BaseModel):
    action: ChangeAction
    reason: str = Field(min_length=1, max_length=500)
    daily_budget_micros: int | None = Field(default=None, gt=0, le=10**15)

    @model_validator(mode="after")
    def _budget_goes_with_set_budget(self) -> "ChangeIn":
        if (self.action == ChangeAction.SET_BUDGET) != (self.daily_budget_micros is not None):
            raise ValueError("daily_budget_micros goes with set_budget, and only with it")
        return self


@router.post(
    "/network-campaigns/{network_campaign_id}/changes", status_code=201, response_model=ChangeOut
)
def request_change(
    network_campaign_id: UUID,
    body: ChangeIn,
    access: Editor,
    idempotency_key: IdempotencyKey = None,
) -> Change:
    """Ask to launch, pause, resume or change a budget. A pause starts at once."""
    change = changes.propose(
        access.session,
        access.workspace_id,
        network_campaign_id,
        body.action,
        source=ChangeSource.USER,
        reason=body.reason,
        daily_budget_micros=body.daily_budget_micros,
        requested_by=access.user.id,
        idempotency_key=idempotency_key,
    )
    access.session.commit()
    return change


@router.get("/changes", response_model=list[ChangeOut])
def list_changes(access: Viewer, status: ChangeStatus | None = None) -> Any:
    query = select(Change).order_by(Change.created_at.desc(), Change.id).limit(100)
    if status:
        query = query.where(Change.status == status)
    return access.session.scalars(query).all()


@router.post("/changes/{change_id}/approve", response_model=ChangeOut)
def approve_change(change_id: UUID, access: Admin) -> Change:
    change = changes.approve(access.session, access.workspace_id, change_id, access.user.id)
    access.session.commit()
    return change


@router.post("/changes/{change_id}/reject", response_model=ChangeOut)
def reject_change(change_id: UUID, access: Admin) -> Change:
    change = changes.reject(access.session, access.workspace_id, change_id, access.user.id)
    access.session.commit()
    return change


@router.post("/changes/{change_id}/undo", status_code=201, response_model=ChangeOut)
def undo_change(change_id: UUID, access: Editor) -> Change:
    change = changes.undo(access.session, access.workspace_id, change_id, access.user.id)
    access.session.commit()
    return change
