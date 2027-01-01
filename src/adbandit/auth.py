"""Who is calling. Passwords live with a hosted sign-in service; this only checks its tokens."""

from functools import lru_cache
from typing import Annotated, Any

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit.config import get_settings
from adbandit.models import User

_bearer = HTTPBearer(auto_error=False)


@lru_cache
def _published_keys(url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(url, cache_keys=True)


def read_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> dict[str, Any]:
    settings = get_settings()
    if credentials is None:
        raise HTTPException(401, "sign in first", headers={"WWW-Authenticate": "Bearer"})
    required = {"require": ["exp", "sub"]}
    try:
        if settings.auth_dev_secret:  # refused by Settings in production
            return jwt.decode(
                credentials.credentials,
                settings.auth_dev_secret,
                algorithms=["HS256"],
                audience=settings.auth_audience,
                options=required,  # type: ignore[arg-type]
            )
        if not settings.auth_jwks_url:
            raise HTTPException(503, "sign-in is not configured")
        keys = _published_keys(settings.auth_jwks_url)
        return jwt.decode(
            credentials.credentials,
            keys.get_signing_key_from_jwt(credentials.credentials).key,
            algorithms=["RS256", "ES256"],
            audience=settings.auth_audience,
            issuer=settings.auth_issuer,
            options=required,  # type: ignore[arg-type]
        )
    except jwt.PyJWKClientConnectionError as e:
        raise HTTPException(503, "the sign-in service cannot be reached") from e
    except jwt.PyJWTError as e:
        raise HTTPException(
            401, "this sign-in is not valid", headers={"WWW-Authenticate": "Bearer"}
        ) from e


def find_or_create_user(session: Session, claims: dict[str, Any]) -> User:
    subject = claims["sub"]
    user = session.scalars(select(User).where(User.subject == subject)).first()
    if user:
        return user
    email = str(claims.get("email") or "").strip().lower()
    # Invitations are matched by email, so an unverified one could claim someone else's invitation.
    if not email or claims.get("email_verified") is not True:
        raise HTTPException(403, "verify your email address first")
    session.execute(insert(User).values(subject=subject, email=email).on_conflict_do_nothing())
    session.execute(
        update(User).where(User.email == email, User.subject.is_(None)).values(subject=subject)
    )
    session.flush()
    user = session.scalars(select(User).where(User.subject == subject)).first()
    if user is None:
        raise HTTPException(409, "this email already belongs to a different sign-in")
    return user
