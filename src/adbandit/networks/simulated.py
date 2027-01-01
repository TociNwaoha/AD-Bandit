"""A pretend ad network, used to run the whole product without spending money.

It commits its own state straight away, like a real outside company: if our transaction rolls back
after a create, the item still exists over there.
"""

import hashlib
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from adbandit.brief import Brief
from adbandit.db import get_engine
from adbandit.models import SimulatedObject
from adbandit.networks.base import (
    Account,
    AccountInfo,
    MetricRow,
    NetworkError,
    PlannedCampaign,
    PlannedObject,
    RemoteObject,
    UnsupportedBrief,
)

MAX_HEADLINE = 60


class SimulatedNetwork:
    name = "simulated"

    def accounts(self, token: str | None) -> list[AccountInfo]:
        suffix = hashlib.sha256((token or "").encode()).hexdigest()[:8]
        return [AccountInfo(f"sim-{suffix}", "Simulated account", "USD", "UTC")]

    def plan(self, brief: Brief, daily_budget_micros: int) -> PlannedCampaign:
        problems = [
            f"headline {i} is over {MAX_HEADLINE} characters"
            for i, c in enumerate(brief.creatives, 1)
            if len(c.headline) > MAX_HEADLINE
        ]
        if problems:
            raise UnsupportedBrief(problems)
        audience = brief.audience.model_dump(exclude={"keywords"})
        objects = [
            PlannedObject(
                "campaign",
                "campaign",
                None,
                {
                    "goal": brief.goal,
                    "special_category": brief.special_category,
                    "daily_budget_micros": daily_budget_micros,
                },
            ),
            PlannedObject("ad_group", "group-1", "campaign", {"audience": audience}),
        ]
        objects += [
            PlannedObject("ad", f"ad-{i}", "group-1", c.model_dump(mode="json"))
            for i, c in enumerate(brief.creatives, 1)
        ]
        warnings = ["Keywords are ignored on this network"] if brief.audience.keywords else []
        return PlannedCampaign(objects, warnings)

    def find(self, account: Account, key: str) -> str | None:
        with Session(get_engine()) as s:
            return s.scalar(
                select(SimulatedObject.external_id).where(
                    SimulatedObject.account == account.external_id, SimulatedObject.key == key
                )
            )

    def create(
        self, account: Account, kind: str, key: str, parent_id: str | None, settings: dict[str, Any]
    ) -> str:
        external_id = f"{kind}-{uuid4().hex[:12]}"
        with Session(get_engine()) as s:
            s.add(
                SimulatedObject(
                    external_id=external_id,
                    account=account.external_id,
                    key=key,
                    kind=kind,
                    parent_id=parent_id,
                    status="paused",
                    settings=settings,
                    created_on=datetime.now(UTC).date(),
                )
            )
            s.commit()
        return external_id

    def _get(self, s: Session, account: Account, external_id: str) -> SimulatedObject:
        found = s.get(SimulatedObject, external_id)
        if found is None or found.account != account.external_id:
            raise NetworkError(f"{external_id} does not exist")
        return found

    def read(self, account: Account, external_id: str) -> RemoteObject:
        with Session(get_engine()) as s:
            found = self._get(s, account, external_id)
            return RemoteObject(external_id, found.status == "active", dict(found.settings))

    def set_active(self, account: Account, external_id: str, active: bool) -> None:
        with Session(get_engine()) as s:
            self._get(s, account, external_id).status = "active" if active else "paused"
            s.commit()

    def set_daily_budget(self, account: Account, campaign_id: str, micros: int) -> None:
        with Session(get_engine()) as s:
            campaign = self._get(s, account, campaign_id)
            campaign.settings = {**campaign.settings, "daily_budget_micros": micros}
            s.commit()

    def metrics(
        self, account: Account, ad_ids: Sequence[str], since: date, until: date
    ) -> list[MetricRow]:
        rows = []
        with Session(get_engine()) as s:
            for ad_id in ad_ids:
                ad = self._get(s, account, ad_id)
                group = self._get(s, account, ad.parent_id or "")
                campaign = self._get(s, account, group.parent_id or "")
                if not all(o.status == "active" for o in (ad, group, campaign)):
                    continue
                siblings = len(
                    s.scalars(
                        select(SimulatedObject.external_id).where(
                            SimulatedObject.parent_id == group.external_id
                        )
                    ).all()
                )
                budget = campaign.settings["daily_budget_micros"] // siblings
                day = max(since, ad.created_on)
                while day <= until:
                    rows.append(_made_up_day(ad_id, day, budget))
                    day += timedelta(days=1)
        return rows


def _made_up_day(ad_id: str, day: date, budget_micros: int) -> MetricRow:
    """Plausible numbers that are always the same for one ad on one day."""
    a, b, c, d = hashlib.sha256(f"{ad_id}:{day}".encode()).digest()[:4]
    spend = int(budget_micros * (0.75 + 0.25 * a / 255))
    clicks = spend // (400_000 + 4_000 * b)
    conversions = round(clicks * (0.01 + 0.05 * c / 255))
    return MetricRow(
        external_id=ad_id,
        day=day,
        impressions=clicks * (40 + d % 60),
        clicks=clicks,
        spend_micros=spend,
        conversions=float(conversions),
        conversion_value_micros=conversions * 45_000_000,
    )
