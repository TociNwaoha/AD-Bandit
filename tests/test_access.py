import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError

from adbandit.config import Settings
from adbandit.crypto import decrypt
from adbandit.db import session_scope
from adbandit.models import AuditEvent, Base, NetworkCampaign
from tests.conftest import Person, Shop, sql, token


@pytest.mark.parametrize(
    "bad", [{"exp": 1}, {"aud": "other"}, {"sub": None}], ids=["expired", "audience", "subject"]
)
def test_bad_tokens_are_refused(client: TestClient, bad: dict[str, object]) -> None:
    headers = {"Authorization": f"Bearer {token('ann', **bad)}"}
    assert client.get("/v1/workspaces", headers=headers).status_code == 401
    assert client.get("/v1/workspaces").status_code == 401


def test_unverified_email_cannot_claim_an_invitation(client: TestClient, shop: Shop) -> None:
    shop.owner.put(f"{shop.path}/members", {"email": "bob@example.com", "role": "admin"})
    headers = {"Authorization": f"Bearer {token('bob', email_verified=False)}"}
    assert client.get("/v1/workspaces", headers=headers).status_code == 403


def test_invited_person_gets_their_role(shop: Shop, bob: Person) -> None:
    bob.get(shop.path, 404)
    shop.owner.put(f"{shop.path}/members", {"email": "Bob@example.com", "role": "editor"})
    assert [w["id"] for w in bob.get("/workspaces")] == [shop.id]
    change = shop.request_launch(shop.draft())[0]
    bob.post(f"{shop.path}/changes/{change['id']}/approve", expect=403)
    bob.put(f"{shop.path}/limits", {}, 403)
    shop.owner.put(f"{shop.path}/members", {"email": "bob@example.com", "role": "viewer"})
    bob.post(f"{shop.path}/pause", {}, 403)
    member = next(m for m in bob.get(f"{shop.path}/members") if m["role"] == "viewer")
    shop.owner.call("DELETE", f"{shop.path}/members/{member['user_id']}", 204)
    bob.get(shop.path, 404)


def test_last_owner_stays(shop: Shop) -> None:
    me = shop.owner.get(f"{shop.path}/members")[0]
    shop.owner.call("DELETE", f"{shop.path}/members/{me['user_id']}", 409)
    shop.owner.put(f"{shop.path}/members", {"email": me["email"], "role": "viewer"}, 409)


def test_customers_cannot_reach_each_other(shop: Shop, bob: Person) -> None:
    campaign = shop.draft()
    change = shop.request_launch(campaign)[0]
    other = Shop(bob)
    for path in ("", "/campaigns", "/audit", "/ad-accounts", "/changes", "/brands"):
        bob.get(f"{shop.path}{path}", 404)
    # Someone else's ids inside your own workspace.
    bob.get(f"{other.path}/campaigns/{campaign['id']}", 404)
    bob.post(f"{other.path}/changes/{change['id']}/approve", expect=404)
    other.account = shop.account
    other.draft(expect=404)
    assert [w["id"] for w in bob.get("/workspaces")] == [other.id]


def test_database_hides_other_workspaces_without_a_filter(shop: Shop, bob: Person) -> None:
    shop.draft()
    other = Shop(bob)
    with session_scope() as s:
        assert s.scalars(select(NetworkCampaign)).all() == []
    from uuid import UUID

    with session_scope(UUID(other.id)) as s:
        assert s.scalars(select(NetworkCampaign)).all() == []
    with session_scope(UUID(shop.id)) as s:
        assert len(s.scalars(select(NetworkCampaign)).all()) == 1
        s.commit()
        assert len(s.scalars(select(NetworkCampaign)).all()) == 1


def test_every_workspace_table_is_protected() -> None:
    protected = {
        name for (name,) in sql("SELECT relname FROM pg_class WHERE relrowsecurity AND relkind='r'")
    }
    tables = {n for n, t in Base.metadata.tables.items() if "workspace_id" in t.c}
    assert tables - {"jobs"} <= protected


def test_history_cannot_be_rewritten(shop: Shop) -> None:
    from uuid import UUID

    with pytest.raises(ProgrammingError, match="permission denied"):
        with session_scope(UUID(shop.id)) as s:
            s.query(AuditEvent).delete()


def test_network_tokens_are_encrypted(shop: Shop) -> None:
    stored = bytes(sql("SELECT token_encrypted FROM connections")[0][0])
    assert b"simulated-" not in stored
    assert decrypt(stored).startswith("simulated-")
    assert "token" not in str(shop.owner.get(f"{shop.path}/ad-accounts"))


def test_production_refuses_development_settings() -> None:
    with pytest.raises(ValidationError, match="AUTH_DEV_SECRET"):
        Settings(environment="production")
    with pytest.raises(ValidationError, match="PUBLIC_URL"):
        Settings(environment="production")
