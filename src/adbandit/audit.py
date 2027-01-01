from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from adbandit.models import AuditEvent


def record(
    session: Session,
    workspace_id: UUID,
    actor: str,
    action: str,
    subject: UUID | str,
    data: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditEvent(
            workspace_id=workspace_id,
            actor=actor,
            action=action,
            subject=str(subject),
            data=data or {},
        )
    )
