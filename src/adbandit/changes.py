"""Every action on a campaign is a change: asked for, checked, approved, then carried out."""

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from adbandit import guardrails
from adbandit.audit import record
from adbandit.errors import Conflict, LimitExceeded, NotFound
from adbandit.jobs import enqueue
from adbandit.models import (
    CampaignStatus,
    Change,
    ChangeAction,
    ChangeSource,
    ChangeStatus,
    NetworkCampaign,
    now,
)

OPEN = (ChangeStatus.PENDING, ChangeStatus.APPROVED)
ALLOWED_FROM = {
    ChangeAction.LAUNCH: (CampaignStatus.DRAFT, CampaignStatus.FAILED),
    ChangeAction.SET_BUDGET: (CampaignStatus.ACTIVE, CampaignStatus.PAUSED),
    ChangeAction.RESUME: (CampaignStatus.PAUSED,),
    ChangeAction.PAUSE: (CampaignStatus.ACTIVE, CampaignStatus.LAUNCHING),
}


def get_campaign(session: Session, campaign_id: UUID) -> NetworkCampaign:
    """Read a campaign fresh. Call after locking the workspace."""
    campaign = session.get(NetworkCampaign, campaign_id, populate_existing=True)
    if campaign is None:
        raise NotFound("campaign not found")
    return campaign


def propose(
    session: Session,
    workspace_id: UUID,
    campaign_id: UUID,
    action: ChangeAction,
    *,
    source: ChangeSource,
    reason: str,
    daily_budget_micros: int | None = None,
    requested_by: UUID | None = None,
    idempotency_key: str | None = None,
    planned_alongside_micros: int = 0,
) -> Change:
    workspace = guardrails.lock_workspace(session, workspace_id)
    campaign = get_campaign(session, campaign_id)

    if idempotency_key:
        earlier = session.scalars(
            select(Change).where(Change.idempotency_key == idempotency_key)
        ).first()
        if earlier:
            same_budget = (
                daily_budget_micros is None
                or earlier.after.get("daily_budget_micros") == daily_budget_micros
            )
            if (earlier.network_campaign_id, earlier.action) != (campaign_id, action) or (
                not same_budget
            ):
                raise Conflict("this Idempotency-Key was used for a different request")
            return earlier

    if campaign.status not in ALLOWED_FROM[action]:
        raise Conflict(f"cannot {action.value} a campaign that is {campaign.status}")

    budget = daily_budget_micros or campaign.daily_budget_micros
    problems = guardrails.check(
        session,
        workspace,
        campaign,
        action,
        source,
        budget,
        planned_alongside_micros=planned_alongside_micros,
    )
    if problems:
        raise LimitExceeded(problems)

    open_changes = session.scalars(
        select(Change).where(
            Change.network_campaign_id == campaign.id,
            Change.status.in_(OPEN),
            Change.action != ChangeAction.PAUSE,
        )
    ).all()
    if action == ChangeAction.PAUSE:
        running = session.scalars(
            select(Change).where(
                Change.network_campaign_id == campaign.id,
                Change.status == ChangeStatus.APPROVED,
                Change.action == ChangeAction.PAUSE,
            )
        ).first()
        if running:
            return running
        # Otherwise a launch waiting for a retry would switch the campaign back on later.
        for change in open_changes:
            change.status = ChangeStatus.CANCELLED
            change.finished_at = now()
    elif open_changes:
        raise Conflict("this campaign already has a change waiting; decide on that one first")

    change = Change(
        workspace_id=workspace_id,
        network_campaign_id=campaign.id,
        action=action,
        source=source,
        reason=reason,
        before={"status": campaign.status, "daily_budget_micros": campaign.daily_budget_micros},
        after={"daily_budget_micros": budget} if action == ChangeAction.SET_BUDGET else {},
        status=ChangeStatus.PENDING,
        requested_by=requested_by,
        idempotency_key=idempotency_key,
    )
    session.add(change)
    session.flush()
    actor = f"user:{requested_by}" if requested_by else source.value
    record(session, workspace_id, actor, "change.requested", change.id, _summary(change))
    if action == ChangeAction.PAUSE:  # stopping spend never waits for approval
        _accept(session, change, campaign)
    return change


def approve(session: Session, workspace_id: UUID, change_id: UUID, user_id: UUID) -> Change:
    workspace = guardrails.lock_workspace(session, workspace_id)
    change = _pending(session, change_id)
    campaign = get_campaign(session, change.network_campaign_id)
    budget = change.after.get("daily_budget_micros", campaign.daily_budget_micros)
    action, source = ChangeAction(change.action), ChangeSource(change.source)
    problems = guardrails.check(session, workspace, campaign, action, source, budget)
    if problems:
        raise LimitExceeded(problems)
    change.decided_by = user_id
    record(session, workspace_id, f"user:{user_id}", "change.approved", change.id)
    _accept(session, change, campaign)
    return change


def reject(session: Session, workspace_id: UUID, change_id: UUID, user_id: UUID) -> Change:
    guardrails.lock_workspace(session, workspace_id)
    change = _pending(session, change_id)
    change.status = ChangeStatus.REJECTED
    change.decided_by = user_id
    change.decided_at = change.finished_at = now()
    record(session, workspace_id, f"user:{user_id}", "change.rejected", change.id)
    return change


def undo(session: Session, workspace_id: UUID, change_id: UUID, user_id: UUID) -> Change:
    """Ask for the opposite of a finished change. It goes through the same checks."""
    change = session.get(Change, change_id)
    if change is None:
        raise NotFound("change not found")
    if change.status != ChangeStatus.APPLIED:
        raise Conflict("only a change that was carried out can be undone")
    action = {
        ChangeAction.LAUNCH: ChangeAction.PAUSE,
        ChangeAction.RESUME: ChangeAction.PAUSE,
        ChangeAction.PAUSE: ChangeAction.RESUME,
        ChangeAction.SET_BUDGET: ChangeAction.SET_BUDGET,
    }[ChangeAction(change.action)]
    budget = change.before["daily_budget_micros"] if action == ChangeAction.SET_BUDGET else None
    return propose(
        session,
        workspace_id,
        change.network_campaign_id,
        action,
        source=ChangeSource.USER,
        reason=f"Undo {change.action}: {change.reason}",
        daily_budget_micros=budget,
        requested_by=user_id,
    )


def pause_everything(
    session: Session, workspace_id: UUID, *, reason: str, user_id: UUID | None = None
) -> list[Change]:
    """Stop all spending and keep it stopped until someone lifts the pause."""
    workspace = guardrails.lock_workspace(session, workspace_id)
    workspace.paused = True
    actor = f"user:{user_id}" if user_id else "system"
    record(session, workspace_id, actor, "workspace.paused", workspace_id, {"reason": reason})
    running = session.scalars(
        select(NetworkCampaign.id).where(NetworkCampaign.status.in_(guardrails.SPENDING))
    ).all()
    return [
        propose(
            session,
            workspace_id,
            campaign_id,
            ChangeAction.PAUSE,
            source=ChangeSource.USER if user_id else ChangeSource.SYSTEM,
            reason=reason,
            requested_by=user_id,
        )
        for campaign_id in running
    ]


def _pending(session: Session, change_id: UUID) -> Change:
    change = session.get(Change, change_id, populate_existing=True)
    if change is None:
        raise NotFound("change not found")
    if change.status != ChangeStatus.PENDING:
        raise Conflict(f"this change is already {change.status}")
    return change


def _accept(session: Session, change: Change, campaign: NetworkCampaign) -> None:
    change.status = ChangeStatus.APPROVED
    change.decided_at = now()
    if change.action in (ChangeAction.LAUNCH, ChangeAction.RESUME):
        campaign.status = CampaignStatus.LAUNCHING
        campaign.error = None
    enqueue(
        session,
        change.workspace_id,
        "apply_change",
        {"change_id": str(change.id)},
        dedupe_key=f"change:{change.id}",
        # Give up quickly on starting to spend, but try for a day to stop.
        max_attempts=300 if change.action == ChangeAction.PAUSE else 5,
    )


def _summary(change: Change) -> dict[str, Any]:
    return {
        "campaign": str(change.network_campaign_id),
        "action": change.action,
        "source": change.source,
        "reason": change.reason,
        "before": change.before,
        "after": change.after,
    }
