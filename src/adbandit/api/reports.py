from datetime import date

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from adbandit.api.deps import Viewer
from adbandit.models import AdAccount, DailyMetric, NetworkCampaign, NetworkObject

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


class Report(BaseModel):
    since: date
    until: date
    total: Numbers
    # Google requires its results to be shown separately, even beside a combined total.
    networks: list[NetworkNumbers]
    days: list[DayNumbers]


@router.get("/report")
def report(since: date, until: date, access: Viewer) -> Report:
    """Results as the networks report them. Two networks can both claim the same sale."""
    if until < since or (until - since).days > 366:
        raise HTTPException(422, "choose a period of up to a year")
    names = list(Numbers.model_fields)
    rows = access.session.execute(
        select(
            AdAccount.network,
            DailyMetric.day,
            *(func.sum(getattr(DailyMetric, n)).label(n) for n in names),
        )
        .join(NetworkObject, NetworkObject.id == DailyMetric.network_object_id)
        .join(NetworkCampaign, NetworkCampaign.id == NetworkObject.network_campaign_id)
        .join(AdAccount, AdAccount.id == NetworkCampaign.ad_account_id)
        .where(DailyMetric.day.between(since, until))
        .group_by(AdAccount.network, DailyMetric.day)
        .order_by(DailyMetric.day, AdAccount.network)
    ).mappings()
    days = [DayNumbers.model_validate(dict(r)) for r in rows]

    def add_up(some: list[DayNumbers]) -> dict[str, float]:
        return {n: sum(getattr(d, n) for d in some) for n in names}

    return Report(
        since=since,
        until=until,
        total=Numbers.model_validate(add_up(days)),
        networks=[
            NetworkNumbers.model_validate(
                {"network": name, **add_up([d for d in days if d.network == name])}
            )
            for name in sorted({d.network for d in days})
        ],
        days=days,
    )
