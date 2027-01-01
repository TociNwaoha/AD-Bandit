"""The phase 1 goal: a campaign goes from draft to live to reported, and repeats are harmless."""

from datetime import timedelta
from typing import Any

import pytest

from adbandit.models import now
from adbandit.networks.base import TemporaryNetworkError
from adbandit.networks.simulated import SimulatedNetwork
from tests.conftest import UNIT, Shop, read_results, sql, work


def remote() -> dict[str, int]:
    rows = sql("SELECT kind, count(*) FROM simulated_objects GROUP BY kind")
    return {kind: n for kind, n in rows}


def test_draft_to_live_to_reported(shop: Shop) -> None:
    campaign = shop.draft(50)
    assert [o["kind"] for o in campaign["networks"][0]["objects"]] == [
        "campaign",
        "ad_group",
        "ad",
        "ad",
    ]
    assert remote() == {}

    change = shop.request_launch(campaign)[0]
    work()
    assert remote() == {}, "nothing reaches the network before approval"

    shop.approve(change)
    work()
    assert shop.state(campaign)["status"] == "active"
    assert remote() == {"campaign": 1, "ad_group": 1, "ad": 2}
    assert sql("SELECT DISTINCT status FROM simulated_objects") == [("active",)]
    assert shop.changes()[0]["status"] == "applied"

    sql("UPDATE simulated_objects SET created_on = created_on - 3")
    read_results()
    today = now().date()
    since = today - timedelta(days=10)
    report = shop.owner.get(f"{shop.path}/report?since={since}&until={today}")
    assert len(report["days"]) == 4
    assert 0 < report["total"]["spend_micros"] <= 4 * 50 * UNIT
    assert report["networks"][0]["network"] == "simulated"
    assert report["networks"][0]["spend_micros"] == report["total"]["spend_micros"]

    read_results()
    again = shop.owner.get(f"{shop.path}/report?since={since}&until={today}")
    assert again == report, "reading the same days twice does not count them twice"

    actions = [e["action"] for e in shop.owner.get(f"{shop.path}/audit")]
    assert {"change.requested", "change.approved", "change.applied"} <= set(actions)


def test_repeated_requests_do_not_duplicate(shop: Shop) -> None:
    key = {"Idempotency-Key": "abc"}
    first, second = shop.draft(headers=key), shop.draft(headers=key)
    assert first["id"] == second["id"]
    a, b = shop.request_launch(first, headers=key), shop.request_launch(first, headers=key)
    assert a[0]["id"] == b[0]["id"]
    shop.request_launch(first, expect=409)
    shop.approve(a[0])
    shop.approve(a[0], expect=409)
    work()
    assert remote() == {"campaign": 1, "ad_group": 1, "ad": 2}


def test_key_reused_for_another_request_is_refused(shop: Shop) -> None:
    nc = shop.live()
    url = f"{shop.path}/network-campaigns/{nc}/changes"
    key = {"Idempotency-Key": "k"}
    body = {"action": "set_budget", "reason": "r", "daily_budget_micros": 60 * UNIT}
    shop.owner.post(url, body, headers=key)
    shop.owner.post(url, body | {"daily_budget_micros": 70 * UNIT}, 409, headers=key)


@pytest.mark.parametrize("lost", ["campaign", "ad_group", "ad"])
def test_lost_answer_after_create_does_not_duplicate(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    real, failed = SimulatedNetwork.create, []

    def create(self: Any, account: Any, kind: str, *rest: Any) -> str:
        made = real(self, account, kind, *rest)
        if kind == lost and not failed:
            failed.append(made)
            raise TemporaryNetworkError("timed out")
        return made

    monkeypatch.setattr(SimulatedNetwork, "create", create)
    campaign = shop.draft()
    shop.approve(shop.request_launch(campaign)[0])
    work()
    assert shop.state(campaign)["status"] == "launching"
    assert ("active",) not in sql("SELECT status FROM simulated_objects")
    work(minutes=5)
    assert failed
    assert shop.state(campaign)["status"] == "active"
    assert remote() == {"campaign": 1, "ad_group": 1, "ad": 2}


def test_mismatch_with_the_plan_is_never_switched_on(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = SimulatedNetwork.create

    def create(self: Any, a: Any, kind: str, key: str, parent: Any, settings: Any) -> str:
        if kind == "campaign":
            settings = settings | {"daily_budget_micros": 999 * UNIT}
        return real(self, a, kind, key, parent, settings)

    monkeypatch.setattr(SimulatedNetwork, "create", create)
    campaign = shop.draft()
    shop.approve(shop.request_launch(campaign)[0])
    work()
    state = shop.state(campaign)
    assert state["status"] == "failed"
    assert "daily_budget_micros" in state["error"]
    assert sql("SELECT DISTINCT status FROM simulated_objects") == [("paused",)]


def test_launch_that_half_activated_is_switched_off(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = SimulatedNetwork.set_active

    def set_active(self: Any, account: Any, external_id: str, active: bool) -> None:
        real(self, account, external_id, active)
        if active and external_id.startswith("campaign"):
            raise TemporaryNetworkError("timed out")

    monkeypatch.setattr(SimulatedNetwork, "set_active", set_active)
    campaign = shop.draft()
    shop.approve(shop.request_launch(campaign)[0])
    for minutes in range(0, 24, 3):
        work(minutes)
    assert sql("SELECT status FROM simulated_objects WHERE kind = 'campaign'") == [("paused",)]
    assert shop.state(campaign)["status"] == "paused"
    assert "timed out" in shop.state(campaign)["error"]


def test_budget_pause_resume_and_undo(shop: Shop) -> None:
    nc = shop.live(50)
    change = shop.change(nc, "set_budget", daily_budget_micros=80 * UNIT)
    shop.approve(change)
    work()

    def budget() -> Any:
        return sql("SELECT settings FROM simulated_objects WHERE kind = 'campaign'")[0][0][
            "daily_budget_micros"
        ]

    assert budget() == 80 * UNIT
    undo = shop.owner.post(f"{shop.path}/changes/{change['id']}/undo")
    shop.approve(undo)
    work()
    assert budget() == 50 * UNIT

    assert shop.change(nc, "pause")["status"] == "approved", "a pause needs no approval"
    work()
    assert shop.status(nc) == "paused"
    shop.approve(shop.change(nc, "resume"))
    work()
    assert shop.status(nc) == "active"


def test_brief_problems_are_explained(shop: Shop) -> None:
    from tests.conftest import BRIEF

    def body(brief: Any) -> Any:
        targets = [{"ad_account_id": shop.account, "daily_budget_micros": UNIT}]
        return {"name": "x", "brief": brief, "targets": targets}

    url = f"{shop.path}/campaigns"
    long = [BRIEF["creatives"][0] | {"headline": "x" * 61}]  # type: ignore[index]
    assert "over 60" in str(shop.owner.post(url, body(BRIEF | {"creatives": long}), 422))
    housing = shop.owner.post(url, body(BRIEF | {"special_category": "housing"}), 422)
    assert "age targeting" in str(housing)
    assert sql("SELECT count(*) FROM campaign_plans") == [(0,)]
