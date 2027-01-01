"""Google Ads, read only.

Access belongs to the Google Cloud project behind the client id. Google retired developer tokens in
September 2026, so none is sent.
"""

from collections.abc import Iterator
from datetime import date
from typing import Any
from urllib.parse import urlencode

from adbandit.config import get_settings
from adbandit.networks.base import (
    Account,
    AccountInfo,
    FoundCampaign,
    MetricRow,
    NeedsReconnect,
    NetworkError,
    SignIn,
    TemporaryNetworkError,
)
from adbandit.networks.http import call

SCOPE = "https://www.googleapis.com/auth/adwords"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleAds:
    name = "google"

    def configured(self) -> bool:
        settings = get_settings()
        return bool(settings.google_client_id and settings.google_client_secret)

    def sign_in_url(self, redirect_uri: str, state: str) -> str:
        query = {
            "client_id": get_settings().google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "access_type": "offline",
            # Without this, Google leaves out the refresh token when someone connects again.
            "prompt": "consent",
        }
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(query)

    def finish_sign_in(self, code: str, redirect_uri: str) -> SignIn:
        answer = self._token(grant_type="authorization_code", code=code, redirect_uri=redirect_uri)
        if SCOPE not in str(answer.get("scope", "")).split():
            raise NetworkError("Permission to read Google Ads was not given")
        if not answer.get("refresh_token"):
            raise NetworkError("Google did not allow lasting access")
        return SignIn(answer["refresh_token"])

    def revoke(self, token: str) -> None:
        call("Google", "POST", "https://oauth2.googleapis.com/revoke", data={"token": token})

    def accounts(self, token: str) -> list[AccountInfo]:
        access = self._access(token)
        listed = self._ads("GET", "customers:listAccessibleCustomers", access)
        found: dict[str, AccountInfo] = {}
        problems: list[NetworkError] = []
        for name in listed.get("resourceNames", []):
            top = name.removeprefix("customers/")
            try:
                infos = self._accounts_under(access, top)
            except (TemporaryNetworkError, NeedsReconnect):
                raise
            except NetworkError as e:
                problems.append(e)  # a closed account must not hide the working ones
                continue
            for info in infos:
                # Prefer direct access over going through a manager.
                if info.external_id not in found or info.manager_id is None:
                    found[info.external_id] = info
        if problems and not found:
            raise problems[0]
        return list(found.values())

    def _accounts_under(self, access: str, top: str) -> list[AccountInfo]:
        """The account itself, or every advertising account under it if it is a manager."""
        fields = ("id", "descriptive_name", "currency_code", "time_zone")

        def columns(resource: str) -> str:
            return ", ".join(f"{resource}.{f}" for f in fields)

        query = f"SELECT {columns('customer')}, customer.manager FROM customer"
        own = next(self._search(access, top, top, query))["customer"]
        if not own.get("manager"):
            return [_account(own, None)]
        query = (
            f"SELECT {columns('customer_client')} FROM customer_client "
            "WHERE customer_client.manager = FALSE AND customer_client.status = 'ENABLED'"
        )
        return [
            _account(row["customerClient"], top) for row in self._search(access, top, top, query)
        ]

    def read_campaigns(
        self, account: Account, since: date, until: date
    ) -> tuple[list[FoundCampaign], list[MetricRow]]:
        access = self._access(account.token or "")
        login = account.manager_id or account.external_id
        campaigns = {}
        for row in self._search(
            access,
            login,
            account.external_id,
            "SELECT campaign.id, campaign.name, campaign.status, campaign_budget.amount_micros, "
            "campaign_budget.period, campaign_budget.explicitly_shared "
            "FROM campaign WHERE campaign.status != 'REMOVED'",
        ):
            budget = row.get("campaignBudget", {})
            own_daily = budget.get("period") == "DAILY" and not budget.get("explicitlyShared")
            campaigns[row["campaign"]["id"]] = FoundCampaign(
                external_id=row["campaign"]["id"],
                name=row["campaign"]["name"],
                active=row["campaign"]["status"] == "ENABLED",
                daily_budget_micros=int(budget.get("amountMicros", 0)) or None
                if own_daily
                else None,
            )
        rows = []
        for row in self._search(
            access,
            login,
            account.external_id,
            "SELECT campaign.id, campaign.name, segments.date, metrics.impressions, "
            "metrics.clicks, metrics.cost_micros, metrics.conversions, metrics.conversions_value "
            f"FROM campaign WHERE segments.date BETWEEN '{since}' AND '{until}'",
        ):
            campaign, numbers = row["campaign"], row.get("metrics", {})
            # A removed campaign still has results to report.
            campaigns.setdefault(
                campaign["id"], FoundCampaign(campaign["id"], campaign["name"], False, None)
            )
            rows.append(
                MetricRow(
                    external_id=campaign["id"],
                    day=date.fromisoformat(row["segments"]["date"]),
                    impressions=int(numbers.get("impressions", 0)),
                    clicks=int(numbers.get("clicks", 0)),
                    spend_micros=int(numbers.get("costMicros", 0)),
                    conversions=float(numbers.get("conversions", 0)),
                    conversion_value_micros=round(numbers.get("conversionsValue", 0) * 1_000_000),
                )
            )
        return list(campaigns.values()), rows

    def _token(self, **data: str) -> dict[str, Any]:
        settings = get_settings()
        status, body = call(
            "Google",
            "POST",
            TOKEN_URL,
            data=data
            | {
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
            },
        )
        if status == 200:
            return body
        if body.get("error") == "invalid_grant":
            raise NeedsReconnect("The Google sign-in has ended. Connect Google Ads again")
        kind = TemporaryNetworkError if status >= 500 or status == 429 else NetworkError
        raise kind(f"Google refused the sign-in: {body.get('error')}")

    def _access(self, refresh_token: str) -> str:
        answer = self._token(grant_type="refresh_token", refresh_token=refresh_token)
        return str(answer["access_token"])

    def _ads(
        self,
        method: str,
        path: str,
        access: str,
        login: str | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {access}"}
        if login:
            headers["login-customer-id"] = login
        url = f"https://googleads.googleapis.com/{get_settings().google_ads_version}/{path}"
        status, answer = call("Google Ads", method, url, headers=headers, json=body)
        if status == 200:
            return answer
        error = answer.get("error", {})
        message = f"Google Ads: {error.get('message', f'HTTP {status}')}"
        # The useful explanation is one level down.
        for detail in error.get("details", []):
            for inner in detail.get("errors", []):
                code = next(iter(inner.get("errorCode", {}).values()), "")
                message = f"Google Ads: {inner.get('message')} ({code})"
                break
        if status == 401:
            raise NeedsReconnect(message)
        raise (TemporaryNetworkError if status == 429 or status >= 500 else NetworkError)(message)

    def _search(
        self, access: str, login: str, customer: str, query: str
    ) -> Iterator[dict[str, Any]]:
        page: str | None = None
        while True:
            body = {"query": query} | ({"pageToken": page} if page else {})
            answer = self._ads(
                "POST", f"customers/{customer}/googleAds:search", access, login, body
            )
            yield from answer.get("results", [])
            page = answer.get("nextPageToken")
            if not page:
                return


def _account(row: dict[str, Any], manager_id: str | None) -> AccountInfo:
    return AccountInfo(
        external_id=row["id"],
        name=row.get("descriptiveName") or f"Google Ads {row['id']}",
        currency=row["currencyCode"],
        timezone=row["timeZone"],
        manager_id=manager_id,
    )
