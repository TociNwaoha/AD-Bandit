"""Deleting what was read from an ad network, for the customer or at Meta's request."""

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from uuid import UUID

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from adbandit.audit import record
from adbandit.db import set_context
from adbandit.guardrails import lock_workspace
from adbandit.models import AdAccount, Connection, DeletionRequest


def read_signed_request(signed: str, secret: str) -> str | None:
    """The Meta user id in a signed request, or None unless Meta signed it.

    https://developers.facebook.com/documentation/development/create-an-app/app-dashboard/data-deletion-callback
    """
    signature, _, payload = signed.partition(".")
    try:
        given = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()
        if not secret or not hmac.compare_digest(given, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (binascii.Error, ValueError):
        return None
    if not isinstance(data, dict) or str(data.get("algorithm", "")).upper() != "HMAC-SHA256":
        return None
    return str(data.get("user_id") or "") or None


def forget_connection(session: Session, connection: Connection) -> None:
    """Delete a sign-in with its ad accounts, and the campaigns and results read from them."""
    session.execute(delete(AdAccount).where(AdAccount.connection_id == connection.id))
    session.delete(connection)
    session.flush()


def delete_meta_user(session: Session, meta_user_id: str) -> str:
    """Delete everything read through one person's Meta sign-in, in every workspace."""
    # Lets this transaction find, but not change, this person's sign-ins outside one workspace.
    session.execute(text("SELECT set_config('app.meta_user_id', :id, true)"), {"id": meta_user_id})
    workspaces: list[UUID] = sorted(
        session.scalars(
            select(Connection.workspace_id)
            .where(Connection.network == "meta", Connection.network_user_id == meta_user_id)
            .distinct()
        )
    )
    for workspace_id in workspaces:
        set_context(session, workspace_id=workspace_id)
        lock_workspace(session, workspace_id)
        mine = select(Connection).where(
            Connection.workspace_id == workspace_id,
            Connection.network == "meta",
            Connection.network_user_id == meta_user_id,
        )
        for connection in session.scalars(mine).all():
            forget_connection(session, connection)
            record(session, workspace_id, "meta", "network.data_deleted", connection.id)
        session.flush()  # while this workspace is still the chosen one
    request = DeletionRequest(code=secrets.token_hex(12))
    session.add(request)
    return request.code
