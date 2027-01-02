"""The hosted page, run with the settings a public server uses."""

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from adbandit import admin
from adbandit.config import get_settings
from adbandit.local import make_app as make_local_app
from adbandit.web import make_app
from tests.conftest import Person, Shop, sql, work
from tests.test_connections import FakeWeb, connect, meta, web  # noqa: F401

SITE = "https://ads.example"
PASSWORD = "correct horse battery"
ORIGIN = {"Origin": SITE}


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    for name, value in {
        "ENVIRONMENT": "production",
        "AUTH_DEV_SECRET": "",
        "ENABLE_SIMULATED_NETWORK": "false",
        "PUBLIC_URL": SITE,
        "WEB_APP_URL": SITE,
        "OPERATOR_NAME": "Bean & Co",
        "CONTACT_EMAIL": "hello@bean.example",
    }.items():
        monkeypatch.setenv(f"ADBANDIT_{name}", value)
    get_settings.cache_clear()
    yield TestClient(make_app(), base_url=SITE, follow_redirects=False)
    monkeypatch.undo()
    get_settings.cache_clear()


def invite(capsys: pytest.CaptureFixture[str], email: str, command: str = "invite") -> str:
    admin.main([command, email])
    link = re.search(r"link=(\S+)", capsys.readouterr().out)
    assert link
    return link[1]


def choose(site: TestClient, link: str, password: str = PASSWORD) -> httpx.Response:
    return site.post("/set-password", data={"link": link, "password": password}, headers=ORIGIN)


def sign_in(site: TestClient, email: str, password: str = PASSWORD) -> httpx.Response:
    return site.post("/sign-in", data={"email": email, "password": password}, headers=ORIGIN)


def test_from_invitation_to_signed_out(
    site: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "Sign in" in site.get("/").text
    assert site.get("/v1/workspaces").status_code == 401
    link = invite(capsys, "ann@example.com")
    assert "ann@example.com" in site.get("/set-password", params={"link": link}).text
    assert choose(site, link, "short").status_code == 400
    done = choose(site, link)
    assert done.status_code == 303
    cookie = done.headers["set-cookie"]
    for part in ("__Host-adbandit=", "HttpOnly", "Secure", "SameSite=lax", "Path=/"):
        assert part in cookie
    assert choose(site, link).status_code == 400, "a link works once"

    page = site.get("/")
    assert 'data-sign-in="password"' in page.text
    nonce = re.search(r'<script nonce="([^"]+)">', page.text)
    assert nonce and f"'nonce-{nonce[1]}'" in page.headers["content-security-policy"]
    assert site.get("/v1/workspaces").json() == []

    old = dict(site.cookies)
    assert site.post("/sign-out", headers=ORIGIN).status_code == 303
    site.cookies.update(old)
    assert site.get("/v1/workspaces").status_code == 401, "the server forgot the session too"
    site.cookies.clear()
    assert sign_in(site, "ANN@example.com ").status_code == 303
    assert site.get("/v1/workspaces").status_code == 200
    stored = str(sql("SELECT * FROM passwords, browser_sessions"))
    assert PASSWORD not in stored and site.cookies["__Host-adbandit"] not in stored


def test_other_websites_cannot_act_for_someone(
    site: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    choose(site, invite(capsys, "ann@example.com"))
    body = {
        "name": "Shop",
        "currency": "USD",
        "monthly_cap_micros": 1,
        "campaign_daily_cap_micros": 1,
    }
    for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"}):
        assert site.post("/v1/workspaces", json=body, headers=headers).status_code == 403
        assert site.post("/sign-out", headers=headers).status_code == 403
    assert site.post("/v1/workspaces", json=body, headers=ORIGIN).status_code == 201


def test_guessing_is_stopped_and_a_new_link_signs_everyone_out(
    site: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    choose(site, invite(capsys, "ann@example.com"))
    other = TestClient(site.app, base_url=SITE, follow_redirects=False)
    wrong = [sign_in(other, "ann@example.com", "wrong") for _ in range(11)]
    assert [r.status_code for r in wrong] == [400] * 10 + [429]
    assert sign_in(other, "ann@example.com").status_code == 429
    unknown = sign_in(other, "nobody@example.com", "wrong")
    same = [r.text.split("<form")[0] for r in (wrong[0], unknown)]
    assert same[0] == same[1], "does not reveal who has an account"
    sql("UPDATE sign_in_attempts SET created_at = now() - interval '16 minutes'")
    assert sign_in(other, "ann@example.com").status_code == 303

    choose(other, invite(capsys, "ann@example.com"), "another long password")
    assert site.get("/v1/workspaces").status_code == 401


def test_expired_links_and_sessions_end(
    site: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    link = invite(capsys, "ann@example.com")
    sql("UPDATE password_links SET expires_at = now()")
    assert choose(site, link).status_code == 400
    choose(site, invite(capsys, "ann@example.com"))
    sql("UPDATE browser_sessions SET expires_at = now()")
    assert site.get("/v1/workspaces").status_code == 401


def test_owner_keeps_what_the_private_page_connected(
    request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]
) -> None:
    local = TestClient(make_local_app(), base_url="http://localhost")
    owner = Person(local, "unused")
    owner.headers = {"Authorization": f"Bearer {local.get('/local/token').json()['token']}"}
    shop = Shop(owner)
    site = request.getfixturevalue("site")
    choose(site, invite(capsys, "toci@example.com", "claim-local"))
    assert [w["id"] for w in site.get("/v1/workspaces").json()] == [shop.id]


def signed(user_id: str, secret: str = "meta-secret") -> dict[str, str]:
    def encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    payload = encode(json.dumps({"algorithm": "HMAC-SHA256", "user_id": user_id}).encode())
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
    return {"signed_request": f"{encode(signature)}.{payload}"}


def count(table: str) -> int:
    return int(sql(f"SELECT count(*) FROM {table}")[0][0])


def test_meta_deletes_one_person_everywhere(
    shop: Shop,
    bob: Person,
    meta: FakeWeb,  # noqa: F811
    request: pytest.FixtureRequest,
) -> None:
    other, third = Shop(bob), Shop(bob)
    connect(shop, "meta")
    connect(other, "meta")
    meta.on("/me", {"id": "someone-else"})
    connect(third, "meta")
    work()
    assert count("imported_campaigns") == 6
    site = request.getfixturevalue("site")
    for bad in ({}, {"signed_request": "junk"}, signed("meta-user-7", "wrong")):
        assert site.post("/meta/data-deletion", data=bad).status_code == 400
    answer = site.post("/meta/data-deletion", data=signed("meta-user-7")).json()
    left = sql("SELECT workspace_id::text FROM connections WHERE network = 'meta'")
    assert left == [(third.id,)]
    assert count("imported_campaigns") == 2 and count("imported_results") == 2
    page = site.get(answer["url"])
    assert page.status_code == 200 and answer["confirmation_code"] in page.text
    assert site.get("/data-deletion/other").status_code == 404
    unknown = site.post("/meta/data-deletion", data=signed("never-seen"))
    assert unknown.status_code == 200
    assert "55" not in str(sql("SELECT data FROM audit_events WHERE action LIKE 'network.%'"))


def test_customer_deletes_a_connection_and_its_data(shop: Shop, meta: FakeWeb) -> None:  # noqa: F811
    connect(shop, "meta")
    work()
    connection = sql("SELECT id FROM connections WHERE network = 'meta'")[0][0]
    path = f"{shop.path}/connections/{connection}?delete_data=true"
    shop.owner.call("DELETE", path, 204)
    assert meta.requests[-1].method == "DELETE", "Meta is asked to forget the sign-in"
    assert count("imported_campaigns") == count("imported_results") == 0
    assert sql("SELECT network FROM connections") == [("simulated",)]


def test_deleting_a_person(shop: Shop, bob: Person, capsys: pytest.CaptureFixture[str]) -> None:
    shared = Shop(bob)
    bob.put(f"{shared.path}/members", {"email": "ann@example.com", "role": "admin"})
    shop.draft()
    shared.approve(shared.request_launch(shared.draft())[0])
    admin.main(["delete", "ann@example.com"])
    assert [str(i) for (i,) in sql("SELECT id FROM workspaces")] == [shared.id]
    assert sql("SELECT email FROM users WHERE email LIKE 'ann%'") == []


def test_public_pages(site: TestClient) -> None:
    for path in ("/privacy", "/data-deletion"):
        page = site.get(path)
        assert page.status_code == 200
        assert "hello@bean.example" in page.text and "$" not in page.text
    assert "Bean &amp; Co" in site.get("/privacy").text
    assert site.get("/local/token").status_code == 404
    evil = TestClient(site.app, base_url="https://evil.example")
    assert evil.get("/").status_code == 400


def test_hosted_page_needs_production_settings() -> None:
    with pytest.raises(RuntimeError, match="production"):
        make_app()
