from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from adbandit.auth import find_or_create_user, read_token
from adbandit.db import get_engine, set_context
from adbandit.models import Membership, Role, User

RANK = [Role.VIEWER, Role.EDITOR, Role.ADMIN, Role.OWNER]


def get_session() -> Iterator[Session]:
    # Endpoints commit explicitly. Anything else, including an error, is rolled back.
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session


Db = Annotated[Session, Depends(get_session)]


def get_user(session: Db, claims: Annotated[dict[str, Any], Depends(read_token)]) -> User:
    user = find_or_create_user(session, claims)
    session.commit()
    set_context(session, user_id=user.id)
    return user


CurrentUser = Annotated[User, Depends(get_user)]


@dataclass
class Access:
    """A signed-in member, with the session limited to their workspace."""

    session: Session
    workspace_id: UUID
    user: User
    role: Role

    @property
    def actor(self) -> str:
        return f"user:{self.user.id}"


def at_least(minimum: Role) -> Callable[..., Access]:
    def check(workspace_id: UUID, session: Db, user: CurrentUser) -> Access:
        role = session.scalar(
            select(Membership.role).where(
                Membership.workspace_id == workspace_id, Membership.user_id == user.id
            )
        )
        if role is None:  # do not reveal whether the workspace exists
            raise HTTPException(404, "workspace not found")
        if RANK.index(Role(role)) < RANK.index(minimum):
            raise HTTPException(403, f"this needs the {minimum.value} role")
        set_context(session, workspace_id=workspace_id)
        return Access(session, workspace_id, user, Role(role))

    return check


Viewer = Annotated[Access, Depends(at_least(Role.VIEWER))]
Editor = Annotated[Access, Depends(at_least(Role.EDITOR))]
Admin = Annotated[Access, Depends(at_least(Role.ADMIN))]
Owner = Annotated[Access, Depends(at_least(Role.OWNER))]
