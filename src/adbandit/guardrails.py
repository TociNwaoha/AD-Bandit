"""Spending limits. Checked when a change is asked for, when it is approved, and again just before
it reaches the network."""

from calendar import monthrange
from datetime import date, timedelta
from uuid import UUID

from sqlalchemy import BigInteger, func, select
from sqlalchemy.orm import Session

from adbandit.config import get_settings
from adbandit.models import (
    CampaignStatus,
    Change,
    ChangeAction,
    ChangeSource,
    ChangeStatus,
    DailyMetric,
    NetworkCampaign,
    Workspace,
    now,
)

SPENDING = (CampaignStatus.ACTIVE, CampaignStatus.LAUNCHING)


def lock_workspace(session: Session, workspace_id: UUID) -> Workspace:
    """Take turns on one workspace's limits, so two approvals cannot both use the last dollar."""
    return session.scalars(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def committed_daily(session: Session, workspace_id: UUID, exclude: UUID | None = None) -> int:
    """The most that running campaigns are allowed to spend per day, counting approved raises."""
    raised = (
        select(func.max(Change.after["daily_budget_micros"].as_string().cast(BigInteger)))
        .where(
            Change.network_campaign_id == NetworkCampaign.id,
            Change.action == ChangeAction.SET_BUDGET,
            Change.status == ChangeStatus.APPROVED,
        )
        .scalar_subquery()
    )
    query = select(
        func.coalesce(
            func.sum(func.greatest(NetworkCampaign.daily_budget_micros, func.coalesce(raised, 0))),
            0,
        )
    ).where(NetworkCampaign.workspace_id == workspace_id, NetworkCampaign.status.in_(SPENDING))
    if exclude:
        query = query.where(NetworkCampaign.id != exclude)
    return int(session.scalar(query) or 0)


def spent(session: Session, workspace_id: UUID, since: date, until: date) -> int:
    return int(
        session.scalar(
            select(func.coalesce(func.sum(DailyMetric.spend_micros), 0)).where(
                DailyMetric.workspace_id == workspace_id, DailyMetric.day.between(since, until)
            )
        )
        or 0
    )


def month_forecast(session: Session, workspace_id: UUID, daily_micros: int) -> int:
    """This month's spend so far, plus every remaining day at full budget and the margin."""
    today = now().date()
    per_day = int(daily_micros * (1 + get_settings().overspend_margin))
    before = spent(session, workspace_id, today.replace(day=1), today - timedelta(days=1))
    days_after_today = monthrange(today.year, today.month)[1] - today.day
    today_at_most = max(spent(session, workspace_id, today, today), per_day)
    return before + today_at_most + per_day * days_after_today


def check(
    session: Session,
    workspace: Workspace,
    campaign: NetworkCampaign,
    action: ChangeAction,
    source: ChangeSource,
    daily_budget_micros: int,
    *,
    planned_alongside_micros: int = 0,
) -> list[str]:
    """Reasons this change must not go ahead. Call with the workspace locked."""
    if action == ChangeAction.PAUSE:
        return []
    problems = []
    automated = source in (ChangeSource.OPTIMIZER, ChangeSource.AGENT)
    if action == ChangeAction.SET_BUDGET and automated:
        problems += _automation_move(session, campaign, daily_budget_micros)

    lowers = (
        action == ChangeAction.SET_BUDGET and daily_budget_micros <= campaign.daily_budget_micros
    )
    if lowers:
        return problems  # spending less is always allowed by the caps
    if workspace.paused:
        problems.append("All spending is paused for this workspace")
    if daily_budget_micros > workspace.campaign_daily_cap_micros:
        problems.append(
            f"Daily budget {_money(daily_budget_micros, workspace)} is over the campaign limit of "
            f"{_money(workspace.campaign_daily_cap_micros, workspace)}"
        )
    will_spend = action != ChangeAction.SET_BUDGET or campaign.status in SPENDING
    if will_spend:
        daily = (
            committed_daily(session, workspace.id, exclude=campaign.id)
            + planned_alongside_micros
            + daily_budget_micros
        )
        forecast = month_forecast(session, workspace.id, daily)
        if forecast > workspace.monthly_cap_micros:
            problems.append(
                f"This month could reach {_money(forecast, workspace)}, over the monthly limit of "
                f"{_money(workspace.monthly_cap_micros, workspace)}"
            )
    return problems


def _automation_move(session: Session, campaign: NetworkCampaign, new_micros: int) -> list[str]:
    """Automation is limited against the budget of 24 hours ago, so small steps cannot add up."""
    first = session.scalars(
        select(Change)
        .where(
            Change.network_campaign_id == campaign.id,
            Change.action == ChangeAction.SET_BUDGET,
            Change.status == ChangeStatus.APPLIED,
            Change.finished_at > now() - timedelta(days=1),
        )
        .order_by(Change.finished_at)
        .limit(1)
    ).first()
    start = first.before["daily_budget_micros"] if first else campaign.daily_budget_micros
    limit = get_settings().automation_max_daily_move
    if abs(new_micros - start) > start * limit:
        return [f"Automation may move a budget by at most {limit:.0%} in 24 hours"]
    return []


def close_to_cap(session: Session, workspace: Workspace) -> bool:
    """True when the next two hours could pass the monthly limit. Results arrive hourly."""
    today = now().date()
    so_far = spent(session, workspace.id, today.replace(day=1), today)
    two_hours = committed_daily(session, workspace.id) * (1 + get_settings().overspend_margin) / 12
    return so_far + two_hours >= workspace.monthly_cap_micros


def _money(micros: int, workspace: Workspace) -> str:
    return f"{micros / 1_000_000:,.2f} {workspace.currency}"
