"""Meta (Facebook and Instagram), read only."""

import hashlib
import hmac
import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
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

# Budgets are in the smallest unit of the currency. For these, that is the whole unit.
# https://developers.facebook.com/documentation/ads-commerce/marketing-api/currencies
WHOLE_UNITS = {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}

SIGN_IN_ENDED = {102, 190}
# Unknown and service errors, then rate limits for the app, user, page and ad account.
TEMPORARY = {1, 2, 4, 17, 32, 341, 613} | set(range(80000, 80015))

# One sale appears under several overlapping names. Use the widest one present, never the sum.
PURCHASE = ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase")


class Meta:
    name = "meta"

    def configured(self) -> bool:
        settings = get_settings()
        return bool(settings.meta_app_id and settings.meta_app_secret)

    def sign_in_url(self, redirect_uri: str, state: str) -> str:
        query = {
            "client_id": get_settings().meta_app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "ads_read",
            "state": state,
        }
        version = get_settings().meta_graph_version
        return f"https://www.facebook.com/{version}/dialog/oauth?" + urlencode(query)

    def finish_sign_in(self, code: str, redirect_uri: str) -> SignIn:
        first = self._token(code=code, redirect_uri=redirect_uri)
        lasting = self._token(
            grant_type="fb_exchange_token", fb_exchange_token=first["access_token"]
        )
        token = str(lasting["access_token"])
        granted = self._graph(token, "me/permissions").get("data", [])
        if not any(p["permission"] == "ads_read" and p["status"] == "granted" for p in granted):
            raise NetworkError("Permission to read ads was not given")
        seconds = lasting.get("expires_in")
        return SignIn(
            token,
            datetime.now(UTC) + timedelta(seconds=int(seconds)) if seconds else None,
            user_id=str(self._graph(token, "me", fields="id")["id"]),
        )

    def revoke(self, token: str) -> None:
        self._graph(token, "me/permissions", method="DELETE")

    def accounts(self, token: str) -> list[AccountInfo]:
        fields = "account_id,name,currency,timezone_name"
        return [
            AccountInfo(
                external_id=row["account_id"],
                name=row.get("name") or f"Meta {row['account_id']}",
                currency=row["currency"],
                timezone=row["timezone_name"],
            )
            for row in self._pages(token, "me/adaccounts", fields=fields)
        ]

    def read_campaigns(
        self, account: Account, since: date, until: date
    ) -> tuple[list[FoundCampaign], list[MetricRow]]:
        token, path = account.token or "", f"act_{account.external_id}"
        unit = 1_000_000 if account.currency in WHOLE_UNITS else 10_000
        campaigns = {
            row["id"]: FoundCampaign(
                external_id=row["id"],
                name=row["name"],
                active=row["effective_status"] == "ACTIVE",
                daily_budget_micros=int(row.get("daily_budget") or 0) * unit or None,
            )
            for row in self._pages(
                token, f"{path}/campaigns", fields="id,name,effective_status,daily_budget"
            )
        }
        rows = []
        for row in self._pages(
            token,
            f"{path}/insights",
            level="campaign",
            time_increment="1",
            time_range=json.dumps({"since": str(since), "until": str(until)}),
            fields="campaign_id,campaign_name,impressions,clicks,spend,actions,action_values",
        ):
            # A deleted campaign still has results to report.
            campaigns.setdefault(
                row["campaign_id"],
                FoundCampaign(row["campaign_id"], row["campaign_name"], False, None),
            )
            rows.append(
                MetricRow(
                    external_id=row["campaign_id"],
                    day=date.fromisoformat(row["date_start"]),
                    impressions=int(row.get("impressions", 0)),
                    clicks=int(row.get("clicks", 0)),
                    spend_micros=_micros(row.get("spend", 0)),
                    conversions=float(_purchases(row.get("actions"))),
                    conversion_value_micros=_micros(_purchases(row.get("action_values"))),
                )
            )
        return list(campaigns.values()), rows

    def _token(self, **params: str) -> dict[str, Any]:
        settings = get_settings()
        params |= {"client_id": settings.meta_app_id, "client_secret": settings.meta_app_secret}
        return self._check(*call("Meta", "GET", self._url("oauth/access_token"), params=params))

    def _url(self, path: str) -> str:
        return f"https://graph.facebook.com/{get_settings().meta_graph_version}/{path}"

    def _graph(self, token: str, path: str, method: str = "GET", **params: str) -> dict[str, Any]:
        # Proves the call comes from this server, so a stolen token is useless on its own.
        params["appsecret_proof"] = hmac.new(
            get_settings().meta_app_secret.encode(), token.encode(), hashlib.sha256
        ).hexdigest()
        headers = {"Authorization": f"Bearer {token}"}
        return self._check(*call("Meta", method, self._url(path), params=params, headers=headers))

    def _check(self, status: int, body: dict[str, Any]) -> dict[str, Any]:
        error = body.get("error")
        if status == 200 and not error:
            return body
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        message = f"Meta: {error.get('message', f'HTTP {status}')} ({code})"
        if code in SIGN_IN_ENDED:
            raise NeedsReconnect("The Meta sign-in has ended. Connect Meta again")
        if code in TEMPORARY or error.get("is_transient") or status >= 500 or status == 429:
            raise TemporaryNetworkError(message)
        raise NetworkError(message)

    def _pages(self, token: str, path: str, **params: str) -> Iterator[dict[str, Any]]:
        after: str | None = None
        while True:
            page = self._graph(
                token, path, limit="200", **params, **({"after": after} if after else {})
            )
            yield from page.get("data", [])
            paging = page.get("paging", {})
            # "next" carries the token in its address, so use the cursor instead.
            after = paging.get("cursors", {}).get("after") if paging.get("next") else None
            if not after:
                return


def _micros(amount: Any) -> int:
    return round(Decimal(str(amount)) * 1_000_000)


def _purchases(entries: list[dict[str, Any]] | None) -> Decimal:
    values = {e["action_type"]: e["value"] for e in entries or []}
    return next((Decimal(str(values[n])) for n in PURCHASE if n in values), Decimal(0))
