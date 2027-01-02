"""Password sign-in for the hosted web page.

Accounts are opened by invitation only (see admin.py). Only hashes of passwords, sessions and
invitation links are stored, so a copy of the database does not let anyone sign in.
"""

import hashlib
import secrets
import threading
from datetime import timedelta
from uuid import UUID

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit.models import BrowserSession, Password, PasswordLink, SignInAttempt, User, now

SESSION_DAYS = 30
LINK_HOURS = 48
MIN_LENGTH, MAX_LENGTH = 12, 200
MAX_ATTEMPTS = 10
ATTEMPT_WINDOW = timedelta(minutes=15)

_hasher = PasswordHasher(time_cost=2, memory_cost=19 * 1024, parallelism=1)
# Each hash uses 19 MB on purpose. A flood of sign-ins must not use up the server's memory.
_hashing = threading.BoundedSemaphore(4)
# Checked when the email is unknown, so that the time taken does not reveal who has an account.
_NOBODY = _hasher.hash(secrets.token_urlsafe(32))


class TooManyAttempts(Exception):
    pass


def _digest(token: str) -> str:
    # Tokens are long and random, so a fast hash is enough. Passwords use the slow one above.
    return hashlib.sha256(token.encode()).hexdigest()


def _matches(stored: str, password: str) -> bool:
    with _hashing:
        try:
            return _hasher.verify(stored, password)
        except VerificationError:
            return False


def check_password(session: Session, email: str, password: str) -> User | None:
    """The person this email and password belong to. Commits, to count the attempt either way."""
    email = email.strip().lower()[:320]
    session.execute(delete(SignInAttempt).where(SignInAttempt.created_at < now() - ATTEMPT_WINDOW))
    # Counted before checking, so that many guesses sent at once cannot slip under the limit.
    session.add(SignInAttempt(email=email))
    session.commit()
    attempts = session.scalar(
        select(func.count()).select_from(SignInAttempt).where(SignInAttempt.email == email)
    )
    if (attempts or 0) > MAX_ATTEMPTS:
        raise TooManyAttempts
    found = session.execute(
        select(User, Password.hash)
        .join(Password, Password.user_id == User.id)
        .where(User.email == email)
    ).first()
    session.commit()  # do not hold a transaction open while hashing
    correct = _matches(found[1] if found else _NOBODY, password[: MAX_LENGTH + 1])
    if not found or not correct:
        return None
    session.execute(delete(SignInAttempt).where(SignInAttempt.email == email))
    session.commit()
    user: User = found[0]
    return user


def start_session(session: Session, user_id: UUID) -> str:
    token = secrets.token_urlsafe(32)
    session.execute(delete(BrowserSession).where(BrowserSession.expires_at < now()))
    session.add(
        BrowserSession(
            token_hash=_digest(token),
            user_id=user_id,
            expires_at=now() + timedelta(days=SESSION_DAYS),
        )
    )
    return token


def session_user(session: Session, token: str) -> User | None:
    return session.scalars(
        select(User)
        .join(BrowserSession, BrowserSession.user_id == User.id)
        .where(BrowserSession.token_hash == _digest(token), BrowserSession.expires_at > now())
    ).first()


def end_session(session: Session, token: str) -> None:
    session.execute(delete(BrowserSession).where(BrowserSession.token_hash == _digest(token)))


def make_link(session: Session, user_id: UUID) -> str:
    """A code to choose a password with, once. Replaces any earlier one."""
    token = secrets.token_urlsafe(32)
    session.execute(delete(PasswordLink).where(PasswordLink.user_id == user_id))
    session.add(
        PasswordLink(
            token_hash=_digest(token),
            user_id=user_id,
            expires_at=now() + timedelta(hours=LINK_HOURS),
        )
    )
    return token


def link_user(session: Session, token: str) -> User | None:
    return session.scalars(
        select(User)
        .join(PasswordLink, PasswordLink.user_id == User.id)
        .where(PasswordLink.token_hash == _digest(token), PasswordLink.expires_at > now())
    ).first()


def use_link(session: Session, token: str, password: str) -> UUID | None:
    """Set a password, and sign the person out everywhere else. None if the link is not valid."""
    if not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        raise ValueError(f"Use between {MIN_LENGTH} and {MAX_LENGTH} characters.")
    if link_user(session, token) is None:
        return None
    with _hashing:
        hashed = _hasher.hash(password)
    # Deleting decides who wins if the same link is used twice at once.
    user_id: UUID | None = session.scalar(
        delete(PasswordLink)
        .where(PasswordLink.token_hash == _digest(token), PasswordLink.expires_at > now())
        .returning(PasswordLink.user_id)
    )
    if user_id is None:
        return None
    session.execute(
        insert(Password)
        .values(user_id=user_id, hash=hashed)
        .on_conflict_do_update(index_elements=["user_id"], set_={"hash": hashed})
    )
    session.execute(delete(BrowserSession).where(BrowserSession.user_id == user_id))
    return user_id
