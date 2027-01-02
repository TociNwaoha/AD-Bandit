"""Commands for whoever runs Ad Bandit. Needs the database, so only works on the server.

adbandit-admin invite EMAIL         open an account, or reset its password
adbandit-admin claim-local EMAIL    give the private page's workspace to this person
adbandit-admin delete EMAIL         delete a person, and workspaces nobody else owns
"""

import argparse
import re
import sys

from sqlalchemy import create_engine, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit.config import get_settings
from adbandit.models import (
    BrowserSession,
    Membership,
    Password,
    PasswordLink,
    Role,
    SignInAttempt,
    User,
    Workspace,
)
from adbandit.passwords import LINK_HOURS, make_link

LOCAL_SUBJECT = "local-owner"


def invite(session: Session, email: str) -> str:
    session.execute(insert(User).values(email=email).on_conflict_do_nothing())
    user = session.scalars(select(User).where(User.email == email)).one()
    link = (
        f"{get_settings().public_url.rstrip('/')}/set-password?link={make_link(session, user.id)}"
    )
    return f"Send this link to {email}. It works once, for {LINK_HOURS} hours:\n{link}"


def claim_local(session: Session, email: str) -> str:
    local = session.scalars(select(User).where(User.subject == LOCAL_SUBJECT)).first()
    if local is None:
        sys.exit("The private page was never used here, so there is nothing to claim.")
    if session.scalars(select(User).where(User.email == email)).first():
        sys.exit(f"{email} already has an account.")
    local.email, local.subject = email, None
    session.flush()
    return invite(session, email)


def delete_person(session: Session, email: str) -> str:
    user = session.scalars(select(User).where(User.email == email)).first()
    if user is None:
        sys.exit(f"{email} has no account.")
    owners = select(Membership.workspace_id).where(Membership.role == Role.OWNER)
    alone = session.scalars(
        owners.where(
            Membership.user_id == user.id,
            Membership.workspace_id.not_in(owners.where(Membership.user_id != user.id)),
        )
    ).all()
    session.execute(delete(Workspace).where(Workspace.id.in_(alone)))
    for table in (Membership, Password, PasswordLink, BrowserSession):
        session.execute(delete(table).where(table.user_id == user.id))
    session.execute(delete(SignInAttempt).where(SignInAttempt.email == email))
    # Shared workspaces still point at who approved a change, so the row stays without a name.
    user.email, user.subject = f"deleted-{user.id}", None
    return f"Deleted {email} and {len(alone)} workspace(s)."


COMMANDS = {"invite": invite, "claim-local": claim_local, "delete": delete_person}


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("email")
    given = parser.parse_args(arguments)
    email = given.email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        sys.exit("That is not an email address.")
    # Connects as the database's owner, because this reaches across workspaces.
    with Session(create_engine(get_settings().database_url)) as session:
        message = COMMANDS[given.command](session, email)
        session.commit()
    print(message)
