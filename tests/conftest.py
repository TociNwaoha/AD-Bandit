import os
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text

URL = os.environ.get(
    "ADBANDIT_TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/adbandit_test",
)
if not (URL.rsplit("/", 1)[-1].split("?")[0]).endswith("_test"):
    raise RuntimeError("the test database is emptied on every run, so its name must end in _test")
SECRET = "test-secret-that-is-at-least-32-characters"
os.environ |= {
    "ADBANDIT_ENVIRONMENT": "development",
    "ADBANDIT_DATABASE_URL": URL,
    "ADBANDIT_TOKEN_KEYS": Fernet.generate_key().decode(),
    "ADBANDIT_AUTH_DEV_SECRET": SECRET,
    "ADBANDIT_PUBLIC_URL": "http://testserver",
    "ADBANDIT_WEB_APP_URL": "",
    "ADBANDIT_GOOGLE_CLIENT_ID": "google-id",
    "ADBANDIT_GOOGLE_CLIENT_SECRET": "google-secret",
    "ADBANDIT_META_APP_ID": "meta-id",
    "ADBANDIT_META_APP_SECRET": "meta-secret",
}

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from adbandit.api.app import app  # noqa: E402
from adbandit.jobs import run_next  # noqa: E402
from adbandit.models import Base, now  # noqa: E402
from adbandit.worker import HANDLERS  # noqa: E402

owner_engine = create_engine(URL)


@pytest.fixture(scope="session", autouse=True)
def _schema() -> None:
    with owner_engine.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    command.upgrade(Config(Path(__file__).parent.parent / "alembic.ini"), "head")


@pytest.fixture(autouse=True)
def _empty_tables(_schema: None) -> None:
    with owner_engine.begin() as c:
        c.execute(text(f"TRUNCATE {', '.join(Base.metadata.tables)} CASCADE"))


def sql(statement: str, **values: Any) -> list[Any]:
    """Look at or set up rows as the database owner, past the workspace rules."""
    with owner_engine.begin() as c:
        result = c.execute(text(statement), values)
        return list(result) if result.returns_rows else []


def token(name: str, **changes: Any) -> str:
    claims = {
        "sub": f"idp|{name}",
        "email": f"{name}@example.com",
        "email_verified": True,
        "aud": "adbandit",
        "exp": int(time.time()) + 600,
    } | changes
    return jwt.encode(claims, SECRET, algorithm="HS256")


class Person:
    def __init__(self, client: TestClient, name: str) -> None:
        self.client, self.headers = client, {"Authorization": f"Bearer {token(name)}"}

    def call(self, method: str, path: str, expect: int = 200, **kwargs: Any) -> Any:
        headers = self.headers | kwargs.pop("headers", {})
        response = self.client.request(method, f"/v1{path}", headers=headers, **kwargs)
        assert response.status_code == expect, response.text
        return response.json() if response.content else None

    def get(self, path: str, expect: int = 200, **kw: Any) -> Any:
        return self.call("GET", path, expect, **kw)

    def post(self, path: str, body: Any = None, expect: int = 201, **kw: Any) -> Any:
        return self.call("POST", path, expect, json=body, **kw)

    def put(self, path: str, body: Any, expect: int = 200, **kw: Any) -> Any:
        return self.call("PUT", path, expect, json=body, **kw)


UNIT = 1_000_000

BRIEF = {
    "goal": "sales",
    "special_category": "none",
    "audience": {"countries": ["US"], "min_age": 21, "max_age": 55},
    "creatives": [
        {"headline": "Fresh coffee", "body": "Roasted today.", "landing_url": "https://a.example"},
        {"headline": "Slow mornings", "body": "Try a bag.", "landing_url": "https://a.example"},
    ],
}


class Shop:
    """A customer with one connected account, ready to advertise."""

    def __init__(self, owner: Person, monthly: int = 100_000, daily: int = 1_000) -> None:
        self.owner = owner
        self.id = owner.post(
            "/workspaces",
            {
                "name": "Shop",
                "currency": "USD",
                "monthly_cap_micros": monthly * UNIT,
                "campaign_daily_cap_micros": daily * UNIT,
            },
        )["id"]
        self.path = f"/workspaces/{self.id}"
        self.account = self.connect()

    def connect(self) -> str:
        body = {"label": "Test"}
        return str(self.owner.post(f"{self.path}/connections/simulated", body)[0]["id"])

    def draft(self, budget: int = 50, **kw: Any) -> Any:
        targets = [{"ad_account_id": self.account, "daily_budget_micros": budget * UNIT}]
        body = {"name": "Spring", "brief": BRIEF, "targets": targets}
        return self.owner.post(f"{self.path}/campaigns", body, **kw)

    def request_launch(self, campaign: Any, **kw: Any) -> Any:
        return self.owner.post(f"{self.path}/campaigns/{campaign['id']}/launch", **kw)

    def approve(self, change: Any, expect: int = 200) -> Any:
        return self.owner.post(f"{self.path}/changes/{change['id']}/approve", expect=expect)

    def change(self, network_campaign: str, action: str, expect: int = 201, **kw: Any) -> Any:
        body = {"action": action, "reason": "test", **kw}
        url = f"{self.path}/network-campaigns/{network_campaign}/changes"
        return self.owner.post(url, body, expect)

    def live(self, budget: int = 50) -> str:
        """Launch a campaign and return its id on the network side."""
        campaign = self.draft(budget)
        self.approve(self.request_launch(campaign)[0])
        work()
        found = self.state(campaign)
        assert found["status"] == "active", found
        return str(found["id"])

    def state(self, campaign: Any) -> Any:
        return self.owner.get(f"{self.path}/campaigns/{campaign['id']}")["networks"][0]

    def status(self, network_campaign: str) -> str:
        return str(
            sql("SELECT status FROM network_campaigns WHERE id = :i", i=network_campaign)[0][0]
        )

    def changes(self) -> Any:
        return self.owner.get(f"{self.path}/changes")


def work(minutes: int = 0) -> None:
    """Run every job that is due now, or will be within some minutes (under an hour)."""
    for _ in range(100):
        if not run_next(HANDLERS, now() + timedelta(minutes=minutes)):
            return
    raise AssertionError("jobs never settle")


def read_results() -> None:
    """Skip the hour until the next read of results."""
    sql("UPDATE jobs SET run_at = now() WHERE kind = 'sync_metrics' AND status = 'queued'")
    work()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture
def ann(client: TestClient) -> Person:
    return Person(client, "ann")


@pytest.fixture
def bob(client: TestClient) -> Person:
    return Person(client, "bob")


@pytest.fixture
def shop(ann: Person) -> Shop:
    return Shop(ann)
