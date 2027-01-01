"""What every ad network adapter must do.

Adapters keep network differences visible: settings that only one network has stay in that
network's objects instead of being forced into a shared shape.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from adbandit.brief import Brief


class NetworkError(Exception):
    """The network refused, and asking again will not help."""


class TemporaryNetworkError(NetworkError):
    """A timeout, rate limit or outage. The request may or may not have taken effect."""


class UnsupportedBrief(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Account:
    external_id: str
    currency: str
    token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AccountInfo:
    external_id: str
    name: str
    currency: str
    timezone: str


@dataclass(frozen=True)
class PlannedObject:
    """An item to create. Parents come before their children; the first is the campaign."""

    kind: str
    key: str
    parent_key: str | None
    settings: dict[str, Any]


@dataclass(frozen=True)
class PlannedCampaign:
    objects: list[PlannedObject]
    warnings: list[str]


@dataclass(frozen=True)
class RemoteObject:
    external_id: str
    active: bool
    settings: dict[str, Any]


@dataclass(frozen=True)
class MetricRow:
    external_id: str
    day: date
    impressions: int
    clicks: int
    spend_micros: int
    conversions: float
    conversion_value_micros: int


class Network(Protocol):
    name: str

    def accounts(self, token: str | None) -> list[AccountInfo]: ...

    def plan(self, brief: Brief, daily_budget_micros: int) -> PlannedCampaign:
        """Turn a brief into this network's settings, or raise UnsupportedBrief."""
        ...

    def find(self, account: Account, key: str) -> str | None:
        """Look up an item by the key it was created with. Makes retrying a create safe."""
        ...

    def create(
        self, account: Account, kind: str, key: str, parent_id: str | None, settings: dict[str, Any]
    ) -> str:
        """Create an item switched off, and return its id on the network."""
        ...

    def read(self, account: Account, external_id: str) -> RemoteObject: ...

    def set_active(self, account: Account, external_id: str, active: bool) -> None: ...

    def set_daily_budget(self, account: Account, campaign_id: str, micros: int) -> None: ...

    def metrics(
        self, account: Account, ad_ids: Sequence[str], since: date, until: date
    ) -> list[MetricRow]: ...
