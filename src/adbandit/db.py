"""Database access.

Every session runs as the restricted ``adbandit_app`` role. Row level security then limits it to
the workspace and user set by ``set_context``, so a query that forgets to filter returns nothing
instead of another customer's data.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.orm import Session, SessionTransaction

from adbandit.config import get_settings

APP_ROLE = "adbandit_app"


@lru_cache
def get_engine() -> Engine:
    return create_engine(
        get_settings().database_url,
        connect_args={"options": f"-c role={APP_ROLE} -c timezone=UTC"},
        pool_pre_ping=True,
    )


_SET_CONTEXT = text(
    "SELECT set_config('app.workspace_id', :workspace_id, true), "
    "set_config('app.user_id', :user_id, true)"
)


def _apply_context(connection: Connection, info: dict[Any, Any]) -> None:
    # The settings last one transaction, so they cannot leak to the next user of a connection.
    values = {k: str(info.get(k) or "") for k in ("workspace_id", "user_id")}
    connection.execute(_SET_CONTEXT, values)


@event.listens_for(Session, "after_begin")
def _restore_context(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    _apply_context(connection, session.info)


def set_context(
    session: Session, *, workspace_id: UUID | None = None, user_id: UUID | None = None
) -> None:
    """Choose whose rows this session can see. Survives commits; a None leaves a value as it was."""
    if workspace_id is not None:
        session.info["workspace_id"] = workspace_id
    if user_id is not None:
        session.info["user_id"] = user_id
    _apply_context(session.connection(), session.info)


@contextmanager
def session_scope(workspace_id: UUID | None = None) -> Iterator[Session]:
    with Session(get_engine(), expire_on_commit=False) as session:
        if workspace_id is not None:
            set_context(session, workspace_id=workspace_id)
        yield session
        session.commit()
