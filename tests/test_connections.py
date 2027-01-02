"""Google and Meta, against stand-ins that answer the way their documentation describes.

Nothing here talks to the real networks, so this proves our side of the conversation, not theirs.
"""

import json
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from adbandit.networks import http
from adbandit.networks.base import NetworkError, TemporaryNetworkError
from adbandit.networks.google import GoogleAds
from adbandit.networks.meta import Meta
from tests.conftest import UNIT, Person, Shop, sql, work

TODAY = datetime.now(UTC).date()
SCOPE = "https://www.googleapis.com/auth/adwords"


class FakeWeb:
    """Answers our requests and keeps them for inspection."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, Callable[[httpx.Request], httpx.Response]] = {}

    def on(self, path: str, answer: Any, status: int = 200) -> None:
        if callable(answer):
            self.answers[path] = answer
        else:
            self.answers[path] = lambda _: httpx.Response(status, json=answer)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for path, answer in self.answers.items():
            if request.url.path.endswith(path):
                return answer(request)
        raise AssertionError(f"unexpected request to {request.url.path}")


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeWeb]:
    fake = FakeWeb()
    monkeypatch.setattr(http, "client", httpx.Client(transport=httpx.MockTransport(fake.handle)))
    yield fake


def google_row(campaign: str, name: str, cost: int, day: date = TODAY) -> dict[str, Any]:
    return {
        "campaign": {"id": campaign, "name": name},
        "segments": {"date": str(day)},
        "metrics": {
            "impressions": "1000",
            "clicks": "40",
            "costMicros": str(cost),
            "conversions": 2.5,
            "conversionsValue": 99.5,
        },
    }


@pytest.fixture
def google(web: FakeWeb) -> FakeWeb:
    web.on(
        "/token",
        {"access_token": "access", "refresh_token": "refresh-me", "scope": f"openid {SCOPE}"},
    )
    web.on("/revoke", {})
    web.on("customers:listAccessibleCustomers", {"resourceNames": ["customers/900"]})
    client = {
        "id": "111",
        "descriptiveName": "Bean Ads",
        "currencyCode": "USD",
        "timeZone": "America/New_York",
    }

    def manager(request: httpx.Request) -> httpx.Response:
        if "FROM customer_client" in json.loads(request.content)["query"]:
            return httpx.Response(200, json={"results": [{"customerClient": client}]})
        own = client | {"id": "900", "manager": True}
        return httpx.Response(200, json={"results": [{"customer": own}]})

    web.on("/customers/900/googleAds:search", manager)

    def search(request: httpx.Request) -> httpx.Response:
        assert request.headers["login-customer-id"] == "900"
        assert "developer-token" not in request.headers
        body = json.loads(request.content)
        if "segments.date" not in body["query"]:
            own = {"amountMicros": "20000000", "period": "DAILY", "explicitlyShared": False}
            shared = own | {"explicitlyShared": True}
            live = {"id": "1", "name": "Search", "status": "ENABLED"}
            other = {"id": "2", "name": "Shared", "status": "PAUSED"}
            rows = [
                {"campaign": live, "campaignBudget": own},
                {"campaign": other, "campaignBudget": shared},
            ]
            return httpx.Response(200, json={"results": rows})
        if "pageToken" not in body:
            first = {"results": [google_row("1", "Search", 12_340_000)], "nextPageToken": "p2"}
            return httpx.Response(200, json=first)
        return httpx.Response(200, json={"results": [google_row("3", "Removed", 5_000_000)]})

    web.on("/customers/111/googleAds:search", search)
    return web


@pytest.fixture
def meta(web: FakeWeb) -> FakeWeb:
    web.on("/oauth/access_token", {"access_token": "meta-token", "expires_in": 5_183_944})
    web.on("/me", {"id": "meta-user-7"})
    web.on(
        "/me/permissions",
        {"data": [{"permission": "ads_read", "status": "granted"}]},
    )
    account = {
        "account_id": "55",
        "name": "Bean Social",
        "currency": "USD",
        "timezone_name": "America/Chicago",
    }
    web.on("/me/adaccounts", {"data": [account]})
    web.on(
        "/act_55/campaigns",
        {
            "data": [
                {"id": "m1", "name": "Feed", "effective_status": "ACTIVE", "daily_budget": "2550"}
            ]
        },
    )

    def insights(request: httpx.Request) -> httpx.Response:
        rows = [
            {
                "campaign_id": "m1",
                "campaign_name": "Feed",
                "date_start": str(TODAY),
                "impressions": "500",
                "clicks": "20",
                "spend": "7.66",
                "actions": [
                    {"action_type": "link_click", "value": "18"},
                    {"action_type": "purchase", "value": "2"},
                    {"action_type": "omni_purchase", "value": "3"},
                ],
                "action_values": [{"action_type": "omni_purchase", "value": "60.10"}],
            },
            {
                "campaign_id": "m9",
                "campaign_name": "Deleted",
                "date_start": str(TODAY),
                "spend": "1.00",
            },
        ]
        if "after" not in request.url.params:
            paging = {"cursors": {"after": "c1"}, "next": "https://graph.facebook.com/x"}
            return httpx.Response(200, json={"data": rows[:1], "paging": paging})
        return httpx.Response(200, json={"data": rows[1:], "paging": {"cursors": {"after": "c2"}}})

    web.on("/act_55/insights", insights)
    return web


def start(shop: Shop, network: str) -> dict[str, list[str]]:
    url = shop.owner.post(f"{shop.path}/connections/{network}/start", expect=200)["url"]
    return parse_qs(urlparse(url).query)


def connect(shop: Shop, network: str, expect: int = 200, **extra: str) -> str:
    params = {"state": start(shop, network)["state"][0], "code": "one-time"} | extra
    response = shop.owner.client.get(f"/v1/oauth/{network}/callback", params=params)
    assert response.status_code == expect, response.text
    return response.text


def report(shop: Shop) -> Any:
    since = TODAY - timedelta(days=2)
    return shop.owner.get(f"{shop.path}/report?since={since}&until={TODAY + timedelta(days=1)}")


def test_google_from_sign_in_to_report(shop: Shop, google: FakeWeb) -> None:
    asked = start(shop, "google")
    assert asked["redirect_uri"] == ["http://testserver/v1/oauth/google/callback"]
    assert asked["access_type"] == ["offline"]
    assert "Bean Ads" in connect(shop, "google")
    work()
    result = report(shop)
    assert result["total"] == {
        "impressions": 2000,
        "clicks": 80,
        "spend_micros": 17_340_000,
        "conversions": 5.0,
        "conversion_value_micros": 199_000_000,
    }
    assert [(c["name"], c["imported"]) for c in result["campaigns"]] == [
        ("Removed", True),
        ("Search", True),
    ]
    budgets = sql("SELECT name, active, daily_budget_micros FROM imported_campaigns ORDER BY name")
    assert budgets == [
        ("Removed", False, None),
        ("Search", True, 20 * UNIT),
        ("Shared", False, None),
    ]


def test_meta_from_sign_in_to_report(shop: Shop, meta: FakeWeb) -> None:
    assert start(shop, "meta")["scope"] == ["ads_read"]
    connect(shop, "meta")
    work()
    result = report(shop)
    assert result["networks"][0] == {
        "network": "meta",
        "impressions": 500,
        "clicks": 20,
        "spend_micros": 8_660_000,
        "conversions": 3.0,
        "conversion_value_micros": 60_100_000,
    }
    assert sql("SELECT daily_budget_micros FROM imported_campaigns WHERE external_id = 'm1'") == [
        (25_500_000,)
    ]
    expires = shop.owner.get(f"{shop.path}/connections")
    assert [c["expires_at"] is not None for c in expires if c["network"] == "meta"] == [True]
    for request in meta.requests:
        assert "meta-token" not in str(request.url) or "fb_exchange_token" in str(request.url)


def test_networks_are_reported_side_by_side(shop: Shop, google: FakeWeb, meta: FakeWeb) -> None:
    connect(shop, "google")
    connect(shop, "meta")
    work()
    result = report(shop)
    spend = {n["network"]: n["spend_micros"] for n in result["networks"]}
    assert spend == {"google": 17_340_000, "meta": 8_660_000}
    assert result["total"]["spend_micros"] == 26_000_000


def test_importing_again_replaces_and_looks_back_less(shop: Shop, google: FakeWeb) -> None:
    connect(shop, "google")
    work()
    before = report(shop)
    sql("UPDATE jobs SET run_at = now() WHERE kind = 'import_results' AND status = 'queued'")
    work()
    assert report(shop) == before
    queries = [
        json.loads(r.content)["query"]
        for r in google.requests
        if b"segments.date BETWEEN" in r.content
    ]
    starts = [date.fromisoformat(q.split("BETWEEN '")[1][:10]) for q in queries]
    assert (starts[-1] - starts[0]).days in (60, 61)
    waiting = "SELECT count(*) FROM jobs WHERE kind = 'import_results' AND status = 'queued'"
    assert sql(waiting) == [(1,)]


def test_imported_campaigns_never_count_toward_limits(ann: Person, google: FakeWeb) -> None:
    shop = Shop(ann, monthly=1_200)
    connect(shop, "google")
    work()
    sql("UPDATE imported_results SET spend_micros = 5000000000")
    shop.request_launch(shop.draft(1))
    shop.owner.post(f"{shop.path}/pause", {}, 200)
    work()
    assert sql("SELECT active FROM imported_campaigns WHERE name = 'Search'") == [(True,)]


def test_stolen_or_changed_links_connect_nothing(shop: Shop, bob: Person, google: FakeWeb) -> None:
    client = shop.owner.client
    state = start(shop, "google")["state"][0]
    url = "/v1/oauth/google/callback"
    assert client.get(url, params={"state": "junk", "code": "c"}).status_code == 400
    meta_url = "/v1/oauth/meta/callback"
    assert client.get(meta_url, params={"state": state, "code": "c"}).status_code == 400
    client.cookies.clear()  # the victim opens the attacker's link in their own browser
    assert client.get(url, params={"state": state, "code": "c"}).status_code == 400
    assert google.requests == []
    assert sql("SELECT count(*) FROM connections WHERE network = 'google'") == [(0,)]


def test_only_admins_connect_and_lost_access_counts(
    shop: Shop, bob: Person, google: FakeWeb
) -> None:
    member = {"email": "bob@example.com", "role": "editor"}
    bob.get("/workspaces")
    shop.owner.put(f"{shop.path}/members", member)
    bob.post(f"{shop.path}/connections/google/start", expect=403)
    shop.owner.put(f"{shop.path}/members", member | {"role": "admin"})
    url = bob.post(f"{shop.path}/connections/google/start", expect=200)["url"]
    shop.owner.put(f"{shop.path}/members", member)
    params = {"state": parse_qs(urlparse(url).query)["state"][0], "code": "c"}
    assert bob.client.get("/v1/oauth/google/callback", params=params).status_code == 403


def test_cancelled_or_partial_permission(shop: Shop, google: FakeWeb) -> None:
    assert "cancelled" in connect(shop, "google", 400, code="", error="access_denied")
    google.on("/token", {"access_token": "a", "refresh_token": "r", "scope": "openid"})
    assert "was not given" in connect(shop, "google", 502)


def test_network_text_is_escaped(shop: Shop, google: FakeWeb) -> None:
    evil = {"error": {"message": "<script>alert(1)</script>"}}
    google.on("customers:listAccessibleCustomers", evil, 400)
    assert "<script>" not in connect(shop, "google", 502)


def test_ended_sign_in_waits_for_the_customer(shop: Shop, google: FakeWeb) -> None:
    connect(shop, "google")
    work()
    good = google.answers["/token"]
    google.on("/token", {"error": "invalid_grant"}, 400)
    sql("UPDATE jobs SET run_at = now() WHERE kind = 'import_results' AND status = 'queued'")
    work()

    def states() -> list[str]:
        found = shop.owner.get(f"{shop.path}/connections")
        return [c["status"] for c in found if c["network"] == "google"]

    assert states() == ["needs_reconnect"]
    waiting = "SELECT count(*) FROM jobs WHERE kind = 'import_results' AND status = 'queued'"
    assert sql(waiting) == [(0,)], "no more tries until the customer signs in again"
    google.answers["/token"] = good
    connect(shop, "google")
    work()
    assert states() == ["disconnected", "connected"]
    assert sql(waiting) == [(1,)]
    assert sql("SELECT count(*) FROM ad_accounts WHERE network = 'google'") == [(1,)]


def test_disconnect_forgets_the_sign_in(shop: Shop, google: FakeWeb) -> None:
    connect(shop, "google")
    work()
    connection = next(
        c for c in shop.owner.get(f"{shop.path}/connections") if c["network"] == "google"
    )
    shop.owner.call("DELETE", f"{shop.path}/connections/{connection['id']}", 204)
    assert google.requests[-1].url.path == "/revoke"
    stored = sql("SELECT token_encrypted FROM connections WHERE network = 'google'")
    assert stored == [(None,)]
    count = len(google.requests)
    sql("UPDATE jobs SET run_at = now() WHERE kind = 'import_results' AND status = 'queued'")
    work()
    assert len(google.requests) == count


def test_running_campaigns_keep_their_connection(shop: Shop) -> None:
    shop.live()
    connection = shop.owner.get(f"{shop.path}/connections")[0]["id"]
    shop.owner.call("DELETE", f"{shop.path}/connections/{connection}", 409)


def test_other_currency_is_listed_but_not_read(shop: Shop, meta: FakeWeb) -> None:
    euro = {"account_id": "77", "name": "EU", "currency": "EUR", "timezone_name": "Europe/Paris"}
    meta.on("/me/adaccounts", {"data": [euro]})
    connect(shop, "meta")
    work()
    account = next(a for a in shop.owner.get(f"{shop.path}/ad-accounts") if a["network"] == "meta")
    assert account["syncing"] is False
    shop.owner.put(f"{shop.path}/ad-accounts/{account['id']}", {"syncing": True}, 409)


def test_turning_an_account_off_and_on(shop: Shop, google: FakeWeb) -> None:
    connect(shop, "google")
    work()
    account = next(
        a for a in shop.owner.get(f"{shop.path}/ad-accounts") if a["network"] == "google"
    )
    url = f"{shop.path}/ad-accounts/{account['id']}"
    shop.owner.put(url, {"syncing": False})
    shop.owner.put(url, {"syncing": True})
    work()
    waiting = "SELECT count(*) FROM jobs WHERE kind = 'import_results' AND status = 'queued'"
    assert sql(waiting) == [(1,)]


def test_secrets_stay_out_of_errors(web: FakeWeb) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}")

    web.on("/oauth/access_token", unreachable)
    with pytest.raises(TemporaryNetworkError) as caught:
        Meta().finish_sign_in("code", "http://x")
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize(
    ("status", "error", "kind"),
    [
        (400, {"code": 17, "message": "User request limit reached"}, TemporaryNetworkError),
        (400, {"code": 80000, "message": "Too many calls"}, TemporaryNetworkError),
        (500, {"code": 999, "message": "?"}, TemporaryNetworkError),
        (400, {"code": 100, "message": "Invalid parameter"}, NetworkError),
    ],
)
def test_meta_errors_are_retried_only_when_useful(
    web: FakeWeb, status: int, error: Any, kind: type[Exception]
) -> None:
    web.on("/me/adaccounts", {"error": error}, status)
    with pytest.raises(NetworkError) as caught:
        Meta().accounts("t")
    assert type(caught.value) is kind


def test_google_explains_a_project_without_access(google: FakeWeb) -> None:
    inner = {
        "errorCode": {"authorizationError": "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION"},
        "message": "The project only has test access.",
    }
    body = {"error": {"code": 403, "message": "denied", "details": [{"errors": [inner]}]}}
    google.on("/customers/900/googleAds:search", body, 403)
    with pytest.raises(NetworkError, match="NOT_APPROVED_FOR_PRODUCTION"):
        GoogleAds().accounts("r")


def test_whole_unit_currencies(meta: FakeWeb) -> None:
    from adbandit.networks.base import Account

    campaigns, _ = Meta().read_campaigns(Account("55", "JPY", "t"), TODAY, TODAY)
    assert campaigns[0].daily_budget_micros == 2550 * UNIT


def test_google_account_without_a_manager(google: FakeWeb) -> None:
    own = {"id": "222", "currencyCode": "USD", "timeZone": "UTC", "manager": False}
    google.on("customers:listAccessibleCustomers", {"resourceNames": ["customers/222"]})
    google.on("/customers/222/googleAds:search", {"results": [{"customer": own}]})
    (account,) = GoogleAds().accounts("r")
    assert (account.external_id, account.manager_id) == ("222", None)


def test_closed_google_account_does_not_hide_the_others(google: FakeWeb) -> None:
    names = {"resourceNames": ["customers/404", "customers/900"]}
    google.on("customers:listAccessibleCustomers", names)
    google.on("/customers/404/googleAds:search", {"error": {"message": "not enabled"}}, 403)
    assert [a.external_id for a in GoogleAds().accounts("r")] == ["111"]
