"""Connecting ad networks. Customers sign in at the network, never here."""

import hashlib
import json
import logging
import secrets
from datetime import datetime
from html import escape
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from adbandit.api.deps import RANK, Admin, Db, Viewer
from adbandit.api.workspaces import Out
from adbandit.audit import record
from adbandit.config import get_settings
from adbandit.crypto import decrypt, encrypt
from adbandit.data_deletion import forget_connection
from adbandit.db import set_context
from adbandit.guardrails import SPENDING, lock_workspace
from adbandit.importer import schedule_import
from adbandit.models import (
    AdAccount,
    Connection,
    Membership,
    NetworkCampaign,
    Role,
    Workspace,
)
from adbandit.networks import get_network, get_source
from adbandit.networks.base import AccountInfo, NetworkError, SignIn
from adbandit.worker import schedule_sync

log = logging.getLogger(__name__)
router = APIRouter(tags=["connections"])

STATE_SECONDS = 600
COOKIE = "adbandit_connect"
# With more accounts than this, people choose which ones to read.
READ_ALL_UP_TO = 5


class ConnectionOut(Out):
    id: UUID
    network: str
    label: str
    status: str
    expires_at: datetime | None


class AdAccountOut(Out):
    id: UUID
    connection_id: UUID
    network: str
    external_id: str
    name: str
    currency: str
    timezone: str
    syncing: bool
    last_synced_at: datetime | None


class SignInOut(BaseModel):
    url: str


class SimulatedIn(BaseModel):
    label: str = Field(min_length=1, max_length=100)


class SyncingIn(BaseModel):
    syncing: bool


@router.get("/workspaces/{workspace_id}/connections", response_model=list[ConnectionOut])
def list_connections(access: Viewer) -> Any:
    return access.session.scalars(select(Connection).order_by(Connection.created_at)).all()


@router.get("/workspaces/{workspace_id}/ad-accounts", response_model=list[AdAccountOut])
def list_ad_accounts(access: Viewer) -> Any:
    return access.session.scalars(select(AdAccount).order_by(AdAccount.created_at)).all()


@router.post("/workspaces/{workspace_id}/connections/simulated", status_code=201)
def connect_simulated(body: SimulatedIn, access: Admin) -> list[AdAccountOut]:
    """Connect the pretend network, to try everything without spending money."""
    try:
        network = get_network("simulated")
    except KeyError:
        raise HTTPException(404, "the simulated network is turned off") from None
    token = f"simulated-{uuid4().hex}"
    accounts = _save(
        access.session,
        access.workspace_id,
        access.user.id,
        "simulated",
        body.label,
        SignIn(token),
        network.accounts(token),
    )
    for account in accounts:
        schedule_sync(access.session, access.workspace_id, account.id)
    access.session.commit()
    return [AdAccountOut.model_validate(a) for a in accounts]


def _redirect_uri(network: str) -> str:
    return f"{get_settings().public_url.rstrip('/')}/v1/oauth/{network}/callback"


@router.post("/workspaces/{workspace_id}/connections/{network}/start")
def start_sign_in(network: str, access: Admin, response: Response) -> SignInOut:
    """Get the address of the network's sign-in page. Open it in the same browser."""
    try:
        source = get_source(network)
    except KeyError:
        raise HTTPException(404, f"{network} cannot be connected yet") from None
    # The state comes back through the browser. The cookie ties it to the browser that started, so
    # nobody can send someone a link that connects their ad account to a stranger's workspace.
    browser = secrets.token_urlsafe(32)
    state = {
        "workspace": str(access.workspace_id),
        "user": str(access.user.id),
        "network": network,
        "browser": hashlib.sha256(browser.encode()).hexdigest(),
    }
    response.set_cookie(
        COOKIE,
        browser,
        max_age=STATE_SECONDS,
        path="/v1/oauth",
        secure=get_settings().public_url.startswith("https://"),
        httponly=True,
        samesite="lax",
    )
    return SignInOut(
        url=source.sign_in_url(_redirect_uri(network), encrypt(json.dumps(state)).decode())
    )


@router.get("/oauth/{network}/callback", include_in_schema=False)
def finish_sign_in(
    network: str,
    request: Request,
    session: Db,
    state: str = "",
    code: str = "",
    error: str = "",
) -> Response:
    try:
        claims = json.loads(decrypt(state.encode(), max_age=STATE_SECONDS))
    except InvalidToken:
        return _result("This sign-in took too long or is not valid. Please start again.", 400)
    browser = hashlib.sha256(request.cookies.get(COOKIE, "").encode()).hexdigest()
    if claims["network"] != network or not secrets.compare_digest(claims["browser"], browser):
        return _result("This sign-in was started in another browser. Please start again.", 400)
    if error or not code:
        return _result("Nothing was connected, because the sign-in was cancelled.", 400)

    workspace_id, user_id = UUID(claims["workspace"]), UUID(claims["user"])
    set_context(session, user_id=user_id)
    role = session.scalar(
        select(Membership.role).where(
            Membership.workspace_id == workspace_id, Membership.user_id == user_id
        )
    )
    if role is None or RANK.index(Role(role)) < RANK.index(Role.ADMIN):
        return _result("You can no longer connect accounts in this workspace.", 403)
    session.commit()  # do not hold a transaction open during network calls

    try:
        source = get_source(network)
        sign_in = source.finish_sign_in(code, _redirect_uri(network))
        found = source.accounts(sign_in.token)
    except KeyError:
        return _result(f"{network} cannot be connected yet.", 404)
    except NetworkError as e:
        log.warning("connecting %s failed: %s", network, e)
        return _result(f"Nothing was connected. {e}", 502)
    if not found:
        return _result("Nothing was connected, because this sign-in has no ad accounts.", 400)

    set_context(session, workspace_id=workspace_id)
    accounts = _save(session, workspace_id, user_id, network, network.title(), sign_in, found)
    for account in accounts:
        if account.syncing:
            schedule_import(session, workspace_id, account.id)
    session.commit()
    names = ", ".join(a.name for a in accounts[:READ_ALL_UP_TO])
    return _result(f"Connected {len(accounts)} ad account(s): {names}", 200)


def _result(message: str, status: int) -> Response:
    web_app = get_settings().web_app_url
    response: Response
    if web_app:
        query = urlencode({"ok": int(status == 200), "message": message})
        response = RedirectResponse(f"{web_app.rstrip('/')}/connected?{query}", 303)
    else:
        response = HTMLResponse(
            f"<!doctype html><title>Ad Bandit</title><p>{escape(message)}</p>", status
        )
    response.delete_cookie(COOKIE, path="/v1/oauth")
    response.headers["Referrer-Policy"] = "no-referrer"  # the address holds a sign-in code
    return response


def _save(
    session: Session,
    workspace_id: UUID,
    user_id: UUID,
    network: str,
    label: str,
    sign_in: SignIn,
    found: list[AccountInfo],
) -> list[AdAccount]:
    """Store a sign-in and its accounts. Accounts connected before move to the new sign-in."""
    workspace: Workspace = lock_workspace(session, workspace_id)
    connection = Connection(
        workspace_id=workspace_id,
        network=network,
        label=label,
        token_encrypted=encrypt(sign_in.token),
        expires_at=sign_in.expires_at,
        network_user_id=sign_in.user_id,
    )
    session.add(connection)
    session.flush()
    known = {
        a.external_id: a
        for a in session.scalars(select(AdAccount).where(AdAccount.network == network))
    }
    accounts = []
    for info in found:
        account = known.get(info.external_id)
        if account is None:
            account = AdAccount(
                workspace_id=workspace_id,
                network=network,
                external_id=info.external_id,
                currency=info.currency,
                syncing=len(found) <= READ_ALL_UP_TO and info.currency == workspace.currency,
            )
            session.add(account)
        account.connection_id = connection.id
        account.name, account.timezone = info.name, info.timezone
        account.manager_id = info.manager_id
        accounts.append(account)
    session.flush()
    in_use = select(AdAccount.connection_id)
    for old in session.scalars(
        select(Connection).where(
            Connection.network == network,
            Connection.status != "disconnected",
            Connection.id.not_in(in_use),
        )
    ):
        old.status, old.token_encrypted = "disconnected", None
    record(
        session,
        workspace_id,
        f"user:{user_id}",
        "network.connected",
        connection.id,
        # No account names or numbers: history is permanent, and customers can delete those.
        {"network": network, "accounts": len(found)},
    )
    return accounts


@router.put("/workspaces/{workspace_id}/ad-accounts/{account_id}", response_model=AdAccountOut)
def choose_account(account_id: UUID, body: SyncingIn, access: Admin) -> AdAccount:
    """Turn reading an account's results on or off."""
    session = access.session
    workspace = lock_workspace(session, access.workspace_id)
    account = session.get(AdAccount, account_id)
    if account is None or account.network == "simulated":
        raise HTTPException(404, "ad account not found")
    if body.syncing and account.currency != workspace.currency:
        raise HTTPException(
            409, f"this account uses {account.currency}, and the workspace {workspace.currency}"
        )
    account.syncing = body.syncing
    if body.syncing:
        schedule_import(session, access.workspace_id, account.id)
    record(
        session,
        access.workspace_id,
        access.actor,
        "ad_account.changed",
        account.id,
        body.model_dump(),
    )
    session.commit()
    return account


@router.delete("/workspaces/{workspace_id}/connections/{connection_id}", status_code=204)
def disconnect(connection_id: UUID, access: Admin, delete_data: bool = False) -> None:
    """Forget a sign-in at once. Results already read stay, unless delete_data is set."""
    session = access.session
    lock_workspace(session, access.workspace_id)
    connection = session.get(Connection, connection_id)
    if connection is None:
        raise HTTPException(404, "connection not found")
    if delete_data and connection.network == "simulated":
        raise HTTPException(409, "the simulated network holds no data of yours")
    running = session.scalars(
        select(NetworkCampaign.id)
        .join(AdAccount, AdAccount.id == NetworkCampaign.ad_account_id)
        .where(AdAccount.connection_id == connection.id, NetworkCampaign.status.in_(SPENDING))
    ).first()
    if running:
        raise HTTPException(409, "pause the running campaigns first; they could not be stopped")
    token = decrypt(connection.token_encrypted) if connection.token_encrypted else None
    network = connection.network
    if delete_data:
        forget_connection(session, connection)
    else:
        connection.status, connection.token_encrypted = "disconnected", None
    action = "network.data_deleted" if delete_data else "network.disconnected"
    record(session, access.workspace_id, access.actor, action, connection_id)
    session.commit()
    if token and network != "simulated":
        try:
            get_source(network).revoke(token)
        except (KeyError, NetworkError) as e:
            # Our copy is gone either way, which is what stops the access.
            log.warning("%s did not confirm forgetting a sign-in: %s", network, e)
