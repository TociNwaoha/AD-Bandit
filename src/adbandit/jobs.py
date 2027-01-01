"""A job queue inside PostgreSQL.

A job is saved in the same transaction as the change it carries out, so there is never a change
without its job or a job without its change. Jobs run at least once: handlers must be repeatable.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit.db import get_engine
from adbandit.models import Job, JobStatus, now
from adbandit.networks.base import NetworkError, TemporaryNetworkError

log = logging.getLogger(__name__)

LEASE = timedelta(minutes=5)
LONGEST_WAIT = timedelta(minutes=5)


class Busy(Exception):
    """Something else is working on the same item. Try again soon; not a failed attempt."""


@dataclass(frozen=True)
class Claimed:
    id: int
    workspace_id: UUID
    kind: str
    payload: dict[str, Any]
    attempt: int
    max_attempts: int


@dataclass(frozen=True)
class Handler:
    run: Callable[[Claimed], None]
    give_up: Callable[[Claimed, str], None]


def enqueue(
    session: Session,
    workspace_id: UUID,
    kind: str,
    payload: dict[str, Any],
    *,
    dedupe_key: str,
    run_at: datetime | None = None,
    max_attempts: int = 5,
) -> None:
    """Add a job unless an unfinished one has the same key."""
    session.execute(
        insert(Job)
        .values(
            workspace_id=workspace_id,
            kind=kind,
            payload=payload,
            dedupe_key=dedupe_key,
            run_at=run_at or now(),
            max_attempts=max_attempts,
        )
        .on_conflict_do_nothing()
    )


def _claim(at: datetime) -> Claimed | None:
    due = (
        select(Job.id)
        .where(
            or_(
                and_(Job.status == JobStatus.QUEUED, Job.run_at <= at),
                # The worker that had this job died before finishing it.
                and_(Job.status == JobStatus.RUNNING, Job.lease_until < at),
            )
        )
        .order_by(Job.run_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    with Session(get_engine()) as s:
        row = s.execute(
            update(Job)
            .where(Job.id == due)
            .values(status=JobStatus.RUNNING, attempts=Job.attempts + 1, lease_until=at + LEASE)
            .returning(
                Job.id, Job.workspace_id, Job.kind, Job.payload, Job.attempts, Job.max_attempts
            )
        ).one_or_none()
        s.commit()
    return Claimed(*row) if row else None


def _finish(job: Claimed, **values: Any) -> None:
    with Session(get_engine()) as s:
        # If the lease ran out and another worker took the job, the attempt number has moved on
        # and this worker no longer has a say in it.
        s.execute(
            update(Job)
            .where(Job.id == job.id, Job.attempts == job.attempt, Job.status == JobStatus.RUNNING)
            .values(lease_until=None, **values)
        )
        s.commit()


def run_next(handlers: dict[str, Handler], at: datetime | None = None) -> bool:
    """Run one due job. Returns False when nothing is due."""
    at = at or now()
    job = _claim(at)
    if job is None:
        return False
    handler = handlers[job.kind]
    try:
        if job.attempt > job.max_attempts:
            raise NetworkError("the worker stopped repeatedly while running this job")
        handler.run(job)
    except Busy:
        _finish(
            job,
            status=JobStatus.QUEUED,
            attempts=job.attempt - 1,
            run_at=at + timedelta(seconds=5),
        )
    except Exception as e:
        message = f"{type(e).__name__}: {e}"
        # A refusal is final. Timeouts and bugs are worth another try.
        final = isinstance(e, NetworkError) and not isinstance(e, TemporaryNetworkError)
        log.warning("job %s (%s) attempt %s failed: %s", job.id, job.kind, job.attempt, message)
        if final or job.attempt >= job.max_attempts:
            handler.give_up(job, str(e) or message)
            _finish(job, status=JobStatus.FAILED, last_error=message)
        else:
            delay = min(timedelta(seconds=10 * 2 ** min(job.attempt - 1, 10)), LONGEST_WAIT)
            _finish(job, status=JobStatus.QUEUED, run_at=at + delay, last_error=message)
    else:
        _finish(job, status=JobStatus.DONE)
    return True
