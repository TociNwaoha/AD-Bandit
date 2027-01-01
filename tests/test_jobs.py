from datetime import timedelta
from uuid import UUID

from adbandit.db import session_scope
from adbandit.jobs import Claimed, Handler, _claim, _finish, enqueue, run_next
from adbandit.models import JobStatus, now
from tests.conftest import Shop, sql


def add(shop: Shop, key: str = "k", **kw: int) -> None:
    sql("DELETE FROM jobs")
    with session_scope(UUID(shop.id)) as s:
        enqueue(s, UUID(shop.id), "test", {}, dedupe_key=key, **kw)  # type: ignore[arg-type]


def test_same_key_is_queued_once(shop: Shop) -> None:
    add(shop)
    with session_scope(UUID(shop.id)) as s:
        enqueue(s, UUID(shop.id), "test", {}, dedupe_key="k")
    assert sql("SELECT count(*) FROM jobs") == [(1,)]


def test_bug_is_retried_then_given_up(shop: Shop) -> None:
    add(shop, max_attempts=3)
    gave_up: list[str] = []

    def broken(job: Claimed) -> None:
        raise ValueError("oops")

    handlers = {"test": Handler(broken, lambda job, error: gave_up.append(error))}
    for hour in range(1, 6):
        run_next(handlers, now() + timedelta(hours=hour))
    assert gave_up == ["oops"]
    assert sql("SELECT status, attempts FROM jobs") == [("failed", 3)]


def test_job_of_a_dead_worker_is_taken_over(shop: Shop) -> None:
    add(shop)
    dead = _claim(now())
    assert dead is not None
    assert _claim(now()) is None
    taken = _claim(now() + timedelta(minutes=6))
    assert taken is not None and taken.attempt == 2
    _finish(dead, status=JobStatus.DONE)  # the slow worker comes back too late to have a say
    assert sql("SELECT status FROM jobs") == [("running",)]
