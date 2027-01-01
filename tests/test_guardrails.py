from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from adbandit import changes, guardrails
from adbandit.db import session_scope
from adbandit.errors import LimitExceeded
from adbandit.models import ChangeAction, ChangeSource, now
from adbandit.networks.base import TemporaryNetworkError
from adbandit.networks.simulated import SimulatedNetwork
from tests.conftest import UNIT, Person, Shop, read_results, sql, work


@pytest.fixture(autouse=True)
def _mid_april(monkeypatch: pytest.MonkeyPatch) -> None:
    # 30-day month, 21 days left counting today.
    monkeypatch.setattr(
        guardrails, "now", lambda: datetime.fromisoformat("2027-04-10T12:00:00+00:00")
    )


def test_daily_limit_per_campaign(ann: Person) -> None:
    shop = Shop(ann, daily=100)
    error = shop.request_launch(shop.draft(101), expect=422)
    assert "over the campaign limit" in error["problems"][0]


def test_monthly_limit_counts_margin_and_days_left(ann: Person) -> None:
    shop = Shop(ann, monthly=2310)  # 100 a day x 1.10 margin x 21 days
    shop.request_launch(shop.draft(100))
    error = shop.request_launch(shop.draft(101), expect=422)
    assert "over the monthly limit" in error["problems"][0]


def test_monthly_limit_counts_money_already_spent(ann: Person) -> None:
    shop = Shop(ann, monthly=2310)
    nc = shop.live(50)
    shop.approve(shop.change(nc, "set_budget", daily_budget_micros=90 * UNIT))
    work()
    sql(
        """INSERT INTO daily_metrics (id, workspace_id, network_object_id, day, impressions, clicks,
             spend_micros, conversions, conversion_value_micros, created_at, updated_at)
           SELECT gen_random_uuid(), workspace_id, id, '2027-04-02', 0, 0, :m, 0, 0, now(), now()
           FROM network_objects WHERE kind = 'ad' LIMIT 1""",
        m=300 * UNIT,
    )
    shop.change(nc, "set_budget", 422, daily_budget_micros=91 * UNIT)
    shop.change(nc, "set_budget", daily_budget_micros=80 * UNIT)  # lowering is always fine


def test_two_approvals_cannot_share_the_same_money(ann: Person) -> None:
    shop = Shop(ann, monthly=2310)
    requests = [shop.request_launch(shop.draft(60))[0] for _ in range(2)]

    def approve(change: Any) -> int:
        url = f"/v1{shop.path}/changes/{change['id']}/approve"
        return ann.client.post(url, headers=ann.headers).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, requests)) == [200, 422]


def test_one_launch_request_is_checked_as_a_whole(ann: Person) -> None:
    shop = Shop(ann, monthly=2310)
    from tests.conftest import BRIEF

    accounts = [shop.account, shop.connect()]
    targets = [{"ad_account_id": a, "daily_budget_micros": 60 * UNIT} for a in accounts]
    campaign = ann.post(
        f"{shop.path}/campaigns", {"name": "Both", "brief": BRIEF, "targets": targets}
    )
    shop.request_launch(campaign, expect=422)
    assert shop.changes() == []


def test_limit_lowered_after_approval_stops_the_launch(shop: Shop) -> None:
    campaign = shop.draft(50)
    shop.approve(shop.request_launch(campaign)[0])
    limits = {"monthly_cap_micros": 10 * UNIT, "campaign_daily_cap_micros": 10 * UNIT}
    shop.owner.put(f"{shop.path}/limits", limits)
    work()
    assert ("active",) not in sql("SELECT status FROM simulated_objects")
    assert shop.state(campaign)["status"] in ("paused", "failed")
    assert "limit" in shop.state(campaign)["error"]


def test_pause_everything_and_keep_it_paused(shop: Shop) -> None:
    nc, waiting = shop.live(), shop.draft()
    change = shop.request_launch(waiting)[0]
    shop.owner.post(f"{shop.path}/pause", {}, 200)
    work()
    assert shop.status(nc) == "paused"
    shop.approve(change, expect=422)
    shop.change(nc, "resume", 422)
    shop.owner.post(f"{shop.path}/unpause", expect=200)
    assert shop.status(nc) == "paused", "lifting the pause starts nothing by itself"
    shop.approve(shop.change(nc, "resume"))


def test_pause_beats_a_launch_waiting_to_retry(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:

        def fail(*_: Any) -> None:
            raise TemporaryNetworkError("down")

        m.setattr(SimulatedNetwork, "set_active", fail)
        campaign = shop.draft()
        shop.approve(shop.request_launch(campaign)[0])
        work()
    nc = shop.state(campaign)["id"]
    shop.change(nc, "pause")
    for _ in range(3):
        work(minutes=10)
    assert shop.status(nc) == "paused"
    assert sql("SELECT status FROM simulated_objects WHERE kind = 'campaign'") == [("paused",)]


def test_pause_during_activation_still_wins(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    real, sent = SimulatedNetwork.set_active, []
    campaign = shop.draft()
    nc = campaign["networks"][0]["id"]

    def set_active(self: Any, account: Any, external_id: str, active: bool) -> None:
        if active and not sent:
            sent.append(1)
            shop.change(nc, "pause")
        real(self, account, external_id, active)

    monkeypatch.setattr(SimulatedNetwork, "set_active", set_active)
    shop.approve(shop.request_launch(campaign)[0])
    work()
    assert sent
    assert shop.status(nc) == "paused"
    assert sql("SELECT status FROM simulated_objects WHERE kind = 'campaign'") == [("paused",)]


def test_everything_pauses_when_the_month_is_nearly_spent(
    ann: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = Shop(ann, monthly=2310)
    nc = shop.live(50)
    monkeypatch.setattr(guardrails, "spent", lambda *_: 2306 * UNIT)
    read_results()
    assert shop.status(nc) == "paused"
    assert ann.get(shop.path)["paused"] is True
    assert shop.changes()[0]["source"] == "system"


def test_automation_cannot_creep_past_its_daily_move(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guardrails, "now", now)  # changes are stamped with the real time
    nc, workspace = UUID(shop.live(100)), UUID(shop.id)

    def move(units: int) -> dict[str, str]:
        with session_scope(workspace) as s:
            change = changes.propose(
                s,
                workspace,
                nc,
                ChangeAction.SET_BUDGET,
                source=ChangeSource.OPTIMIZER,
                reason="better return",
                daily_budget_micros=units * UNIT,
            )
            return {"id": str(change.id)}

    shop.approve(move(115))
    work()
    with pytest.raises(LimitExceeded):
        move(130)  # only 13% more than now, but 30% more than this time yesterday
    with pytest.raises(LimitExceeded):
        move(75)
    move(120)


def test_changes_made_on_the_network_are_noticed(shop: Shop) -> None:
    nc = shop.live(50)
    sql(
        "UPDATE simulated_objects SET settings = settings || '{\"daily_budget_micros\": 70000000}'"
        " WHERE kind = 'campaign'"
    )
    read_results()
    with session_scope(UUID(shop.id)) as s:
        assert guardrails.committed_daily(s, UUID(shop.id)) == 70 * UNIT
    sql("UPDATE simulated_objects SET status = 'paused' WHERE kind = 'campaign'")
    read_results()
    assert shop.status(nc) == "paused"
