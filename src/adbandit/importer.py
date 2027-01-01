"""Reads campaigns and results from connected Google and Meta accounts."""

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit.audit import record
from adbandit.config import get_settings
from adbandit.crypto import decrypt
from adbandit.db import session_scope
from adbandit.jobs import Claimed, enqueue
from adbandit.models import (
    AdAccount,
    Connection,
    ImportedCampaign,
    ImportedResult,
    Job,
    JobStatus,
    NetworkCampaign,
    NetworkObject,
    now,
)
from adbandit.networks import get_source
from adbandit.networks.base import Account, MetricRow, NeedsReconnect

BATCH = 1000


def schedule_import(
    s: Session, workspace_id: UUID, ad_account_id: UUID, *, after: Claimed | None = None
) -> None:
    """Import now, or an hour after an earlier import. An account has one import waiting at most."""
    waiting = (
        Job.kind == "import_results",
        Job.status == JobStatus.QUEUED,
        Job.payload["ad_account_id"].as_string() == str(ad_account_id),
    )
    if s.scalars(select(Job.id).where(*waiting)).first():
        if after is None:
            s.execute(update(Job).where(*waiting).values(run_at=now()))
        return
    enqueue(
        s,
        workspace_id,
        "import_results",
        {"ad_account_id": str(ad_account_id)},
        dedupe_key=f"import:{ad_account_id}:{after.id if after else 'first'}",
        run_at=now() + timedelta(hours=1) if after else None,
    )


def _wanted(s: Session, ad_account_id: UUID) -> tuple[AdAccount, Connection] | None:
    """The account and its sign-in, or None when reading it was turned off."""
    account = s.get(AdAccount, ad_account_id, populate_existing=True)
    if account is None or not account.syncing:
        return None
    connection = s.get_one(Connection, account.connection_id, populate_existing=True)
    return (account, connection) if connection.status == "connected" else None


def import_results(job: Claimed) -> None:
    settings = get_settings()
    with session_scope(job.workspace_id) as s:
        wanted = _wanted(s, UUID(job.payload["ad_account_id"]))
        if wanted is None:
            return  # nothing is scheduled after this, until the account is turned on again
        row, connection = wanted
        source = get_source(row.network)
        account = Account(
            row.external_id,
            row.currency,
            decrypt(connection.token_encrypted or b""),
            row.manager_id,
        )
        days = settings.metrics_lookback_days if row.last_synced_at else settings.first_import_days
        s.commit()  # do not hold a transaction open during network calls

        started = now()
        today = started.astimezone(ZoneInfo(row.timezone)).date()
        try:
            campaigns, results = source.read_campaigns(account, today - timedelta(days=days), today)
        except NeedsReconnect as e:
            connection.status = "needs_reconnect"
            record(
                s,
                row.workspace_id,
                "worker",
                "network.needs_reconnect",
                connection.id,
                {"error": str(e)},
            )
            return

        s.expire_all()
        if _wanted(s, row.id) is None:
            return  # disconnected while the network was answering: keep nothing
        # Campaigns made here are measured separately, so importing them would count them twice.
        ours = set(
            s.scalars(
                select(NetworkObject.external_id)
                .join(NetworkCampaign, NetworkCampaign.id == NetworkObject.network_campaign_id)
                .where(NetworkCampaign.ad_account_id == row.id, NetworkObject.kind == "campaign")
            )
        )
        found = [
            {
                "id": uuid4(),
                "workspace_id": row.workspace_id,
                "ad_account_id": row.id,
                "external_id": c.external_id,
                "name": c.name,
                "active": c.active,
                "daily_budget_micros": c.daily_budget_micros,
                "created_at": now(),
            }
            for c in campaigns
            if c.external_id not in ours
        ]
        for start in range(0, len(found), BATCH):
            statement = insert(ImportedCampaign).values(found[start : start + BATCH])
            s.execute(
                statement.on_conflict_do_update(
                    index_elements=["ad_account_id", "external_id"],
                    set_={
                        n: statement.excluded[n] for n in ("name", "active", "daily_budget_micros")
                    },
                )
            )
        ids = {
            external: internal
            for external, internal in s.execute(
                select(ImportedCampaign.external_id, ImportedCampaign.id).where(
                    ImportedCampaign.ad_account_id == row.id
                )
            )
        }
        save_results(
            s,
            ImportedResult,
            "imported_campaign_id",
            row.workspace_id,
            {k: v for k, v in ids.items() if k not in ours},
            results,
        )
        row.last_synced_at = started
        schedule_import(s, row.workspace_id, row.id, after=job)


def import_failed(job: Claimed, error: str) -> None:
    """Record the problem and try again in an hour."""
    account_id = UUID(job.payload["ad_account_id"])
    with session_scope(job.workspace_id) as s:
        record(s, job.workspace_id, "worker", "results.sync_failed", account_id, {"error": error})
        schedule_import(s, job.workspace_id, account_id, after=job)


def save_results(
    s: Session,
    table: type[Any],
    owner_column: str,
    workspace_id: UUID,
    owners: dict[str, UUID],
    rows: list[MetricRow],
) -> None:
    """Save results per day. Reading the same day again replaces it."""
    values = [
        {
            "id": uuid4(),
            "workspace_id": workspace_id,
            owner_column: owners[r.external_id],
            "day": r.day,
            "impressions": r.impressions,
            "clicks": r.clicks,
            "spend_micros": r.spend_micros,
            "conversions": r.conversions,
            "conversion_value_micros": r.conversion_value_micros,
        }
        for r in rows
        if r.external_id in owners
    ]
    numbers = ("impressions", "clicks", "spend_micros", "conversions", "conversion_value_micros")
    for start in range(0, len(values), BATCH):
        statement = insert(table).values(values[start : start + BATCH])
        s.execute(
            statement.on_conflict_do_update(
                index_elements=[owner_column, "day"],
                set_={n: statement.excluded[n] for n in numbers} | {"updated_at": func.now()},
            )
        )
