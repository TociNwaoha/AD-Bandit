from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import Select, func, literal, select, union_all

from adbandit.api.deps import Viewer
from adbandit.models import (
    AdAccount,
    CampaignPlan,
    DailyMetric,
    ImportedCampaign,
    ImportedResult,
    NetworkCampaign,
    NetworkObject,
)

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["reports"])


class Numbers(BaseModel):
    impressions: int = 0
    clicks: int = 0
    spend_micros: int = 0
    conversions: float = 0
    conversion_value_micros: int = 0


class NetworkNumbers(Numbers):
    network: str


class DayNumbers(NetworkNumbers):
    day: date


class CampaignNumbers(NetworkNumbers):
    campaign_id: UUID
    name: str
    account: str
    imported: bool


class Report(BaseModel):
    since: date
    until: date
    total: Numbers
    # Google requires its results to be shown separately, even beside a combined total.
    networks: list[NetworkNumbers]
    days: list[DayNumbers]
    campaigns: list[CampaignNumbers]


NAMES = list(Numbers.model_fields)


def _results(since: date, until: date) -> Any:
    """Results of campaigns made here and of imported ones, in one shape."""
    made: Select[Any] = (
        select(
            AdAccount.network,
            AdAccount.name.label("account"),
            NetworkCampaign.id.label("campaign_id"),
            CampaignPlan.name.label("name"),
            literal(False).label("imported"),
            DailyMetric.day,
            *(getattr(DailyMetric, n) for n in NAMES),
        )
        .join(NetworkObject, NetworkObject.id == DailyMetric.network_object_id)
        .join(NetworkCampaign, NetworkCampaign.id == NetworkObject.network_campaign_id)
        .join(CampaignPlan, CampaignPlan.id == NetworkCampaign.plan_id)
        .join(AdAccount, AdAccount.id == NetworkCampaign.ad_account_id)
        .where(DailyMetric.day.between(since, until))
    )
    imported: Select[Any] = (
        select(
            AdAccount.network,
            AdAccount.name.label("account"),
            ImportedCampaign.id.label("campaign_id"),
            ImportedCampaign.name.label("name"),
            literal(True).label("imported"),
            ImportedResult.day,
            *(getattr(ImportedResult, n) for n in NAMES),
        )
        .join(ImportedCampaign, ImportedCampaign.id == ImportedResult.imported_campaign_id)
        .join(AdAccount, AdAccount.id == ImportedCampaign.ad_account_id)
        .where(ImportedResult.day.between(since, until))
    )
    return union_all(made, imported).subquery()


@router.get("/report")
def report(since: date, until: date, access: Viewer) -> Report:
    """Results as the networks report them. Two networks can both claim the same sale."""
    if until < since or (until - since).days > 366:
        raise HTTPException(422, "choose a period of up to a year")
    results = _results(since, until).c

    def add_up(*by: str) -> list[dict[str, Any]]:
        keys = [results[k] for k in by]
        sums = [func.coalesce(func.sum(results[n]), 0).label(n) for n in NAMES]
        query = select(*keys, *sums).group_by(*keys).order_by(*keys)
        return [dict(r) for r in access.session.execute(query).mappings()]

    campaigns = add_up("network", "account", "name", "campaign_id", "imported")
    return Report(
        since=since,
        until=until,
        total=Numbers.model_validate(add_up()[0]),
        networks=[NetworkNumbers.model_validate(r) for r in add_up("network")],
        days=[DayNumbers.model_validate(r) for r in add_up("day", "network")],
        campaigns=[CampaignNumbers.model_validate(r) for r in campaigns],
    )
