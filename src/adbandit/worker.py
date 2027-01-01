"""Carries out approved changes on the networks and brings results back."""

import logging
import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from adbandit import changes, guardrails
from adbandit.audit import record
from adbandit.config import get_settings
from adbandit.crypto import decrypt
from adbandit.db import get_engine, session_scope
from adbandit.jobs import Busy, Claimed, Handler, enqueue, run_next
from adbandit.models import (
    AdAccount,
    CampaignStatus,
    Change,
    ChangeAction,
    ChangeSource,
    ChangeStatus,
    Connection,
    DailyMetric,
    NetworkCampaign,
    NetworkObject,
    now,
)
from adbandit.networks import get_network
from adbandit.networks.base import Account, Network, NetworkError

log = logging.getLogger(__name__)


@contextmanager
def _only_one_at_a_time(campaign_id: UUID) -> Iterator[None]:
    """Changes to one campaign never overlap, even when a job outlives its lease."""
    with get_engine().connect() as connection:
        got_it = connection.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:id, 0))"),
            {"id": str(campaign_id)},
        )
        if not got_it:
            raise Busy
        yield


def _open_account(session: Session, ad_account_id: UUID) -> tuple[Network, Account]:
    row = session.get_one(AdAccount, ad_account_id)
    token = session.get_one(Connection, row.connection_id).token_encrypted
    return get_network(row.network), Account(
        row.external_id, row.currency, decrypt(token) if token else None
    )


# --- Changes ---------------------------------------------------------------------------------


def apply_change(job: Claimed) -> None:
    change_id = UUID(job.payload["change_id"])
    with session_scope(job.workspace_id) as s:
        campaign_id = s.get_one(Change, change_id).network_campaign_id
    with _only_one_at_a_time(campaign_id), session_scope(job.workspace_id) as s:
        change = s.get_one(Change, change_id)
        if change.status != ChangeStatus.APPROVED:
            return  # already carried out, or cancelled by a pause
        campaign = s.get_one(NetworkCampaign, campaign_id)
        network, account = _open_account(s, campaign.ad_account_id)
        s.commit()  # do not hold a transaction open during network calls
        if change.action in (ChangeAction.LAUNCH, ChangeAction.RESUME):
            _switch_on(s, change, campaign, network, account)
        elif change.action == ChangeAction.PAUSE:
            _switch_off(s, change, campaign, network, account)
        else:
            _set_budget(s, change, campaign, network, account)


def _still_allowed(s: Session, change: Change, campaign: NetworkCampaign, budget: int) -> bool:
    """The last check before money moves. False if the change was cancelled meanwhile."""
    workspace = guardrails.lock_workspace(s, change.workspace_id)
    s.refresh(change)
    s.refresh(campaign)
    allowed = change.status == ChangeStatus.APPROVED
    problems = guardrails.check(
        s, workspace, campaign, ChangeAction(change.action), ChangeSource(change.source), budget
    )
    s.commit()
    if allowed and problems:
        raise NetworkError("; ".join(problems))
    return allowed


def _switch_on(
    s: Session, change: Change, campaign: NetworkCampaign, network: Network, account: Account
) -> None:
    """Create whatever is missing, switched off; compare it with the plan; then switch it on."""
    ids = {o.key: o.external_id for o in _objects(s, campaign)}
    s.commit()
    for planned in campaign.objects:
        settings = dict(planned["settings"])
        if planned["kind"] == "campaign":
            settings["daily_budget_micros"] = campaign.daily_budget_micros
        key = planned["key"]
        if key not in ids:
            # An earlier try may have created it and lost the answer, so look before creating.
            network_key = f"{campaign.id}:{key}"
            parent = ids[planned["parent_key"]] if planned["parent_key"] else None
            ids[key] = network.find(account, network_key) or network.create(
                account, planned["kind"], network_key, parent, settings
            )
            s.add(
                NetworkObject(
                    workspace_id=campaign.workspace_id,
                    network_campaign_id=campaign.id,
                    kind=planned["kind"],
                    key=key,
                    external_id=ids[key],
                )
            )
            s.commit()
        remote = network.read(account, ids[key])
        wrong = sorted(k for k, v in settings.items() if remote.settings.get(k) != v)
        if wrong:
            raise NetworkError(f"{key} does not match the plan: {', '.join(wrong)}")

    if not _still_allowed(s, change, campaign, campaign.daily_budget_micros):
        return
    for planned in reversed(campaign.objects):  # the campaign goes last, so nothing runs early
        network.set_active(account, ids[planned["key"]], True)
    guardrails.lock_workspace(s, change.workspace_id)
    s.refresh(change)
    campaign.status = CampaignStatus.ACTIVE
    campaign.error = None
    _done(s, change)


def _switch_off(
    s: Session, change: Change, campaign: NetworkCampaign, network: Network, account: Account
) -> None:
    objects = _objects(s, campaign)
    s.commit()
    main = next((o for o in objects if o.kind == "campaign"), None)
    # A create that timed out may have left a campaign we have no record of.
    main_id = main.external_id if main else network.find(account, f"{campaign.id}:campaign")
    if main_id:
        network.set_active(account, main_id, False)
        if network.read(account, main_id).active:
            raise RuntimeError("the network still shows the campaign as running")
    guardrails.lock_workspace(s, change.workspace_id)
    s.refresh(change)
    s.refresh(campaign)
    if len(objects) == len(campaign.objects):
        campaign.status = CampaignStatus.PAUSED
    else:
        campaign.status = CampaignStatus.FAILED if campaign.error else CampaignStatus.DRAFT
    _done(s, change)


def _set_budget(
    s: Session, change: Change, campaign: NetworkCampaign, network: Network, account: Account
) -> None:
    budget = change.after["daily_budget_micros"]
    if not _still_allowed(s, change, campaign, budget):
        return
    main = next(o for o in _objects(s, campaign) if o.kind == "campaign")
    s.commit()
    network.set_daily_budget(account, main.external_id, budget)
    actual = network.read(account, main.external_id).settings["daily_budget_micros"]
    guardrails.lock_workspace(s, change.workspace_id)
    s.refresh(change)
    campaign.daily_budget_micros = actual
    if actual != budget:
        s.commit()
        raise NetworkError(f"the network kept a budget of {actual / 1_000_000:,.2f}")
    _done(s, change)


def _objects(s: Session, campaign: NetworkCampaign) -> list[NetworkObject]:
    return list(
        s.scalars(select(NetworkObject).where(NetworkObject.network_campaign_id == campaign.id))
    )


def _done(s: Session, change: Change) -> None:
    # A pause may have cancelled this change while the network was answering. The campaign's real
    # state is saved either way, and the pause runs next.
    if change.status == ChangeStatus.APPROVED:
        change.status = ChangeStatus.APPLIED
        change.finished_at = now()
        record(s, change.workspace_id, "worker", "change.applied", change.id)
    s.commit()


def change_failed(job: Claimed, error: str) -> None:
    with session_scope(job.workspace_id) as s:
        guardrails.lock_workspace(s, job.workspace_id)
        change = s.get_one(Change, UUID(job.payload["change_id"]))
        if change.status != ChangeStatus.APPROVED:
            return
        campaign = s.get_one(NetworkCampaign, change.network_campaign_id)
        change.status = ChangeStatus.FAILED
        change.finished_at = now()
        change.error = error
        campaign.error = f"Could not {change.action.replace('_', ' ')}: {error}"
        record(s, job.workspace_id, "worker", "change.failed", change.id, {"error": error})
        s.flush()
        if change.action in (ChangeAction.LAUNCH, ChangeAction.RESUME):
            # Something may be live already. The pause also sets the campaign's final status.
            changes.propose(
                s,
                job.workspace_id,
                campaign.id,
                ChangeAction.PAUSE,
                source=ChangeSource.SYSTEM,
                reason="The launch did not finish, so make sure nothing is running",
            )


# --- Results ---------------------------------------------------------------------------------


def schedule_sync(
    s: Session, workspace_id: UUID, ad_account_id: UUID, *, after: Claimed | None = None
) -> None:
    """Read results now, or an hour after an earlier read. Each read schedules the next once."""
    enqueue(
        s,
        workspace_id,
        "sync_metrics",
        {"ad_account_id": str(ad_account_id)},
        dedupe_key=f"sync:{ad_account_id}:{after.id if after else 'first'}",
        run_at=now() + timedelta(hours=1) if after else None,
    )


def sync_metrics(job: Claimed) -> None:
    account_id = UUID(job.payload["ad_account_id"])
    with session_scope(job.workspace_id) as s:
        network, account = _open_account(s, account_id)
        ads = {
            o.external_id: o.id
            for o in s.scalars(
                select(NetworkObject)
                .join(NetworkCampaign, NetworkCampaign.id == NetworkObject.network_campaign_id)
                .where(NetworkCampaign.ad_account_id == account_id, NetworkObject.kind == "ad")
            )
        }
        s.commit()
        today = now().date()
        since = today - timedelta(days=get_settings().metrics_lookback_days)
        rows = network.metrics(account, list(ads), since, today) if ads else []
        if rows:
            statement = insert(DailyMetric).values(
                [
                    {
                        "workspace_id": job.workspace_id,
                        "network_object_id": ads[r.external_id],
                        "day": r.day,
                        "impressions": r.impressions,
                        "clicks": r.clicks,
                        "spend_micros": r.spend_micros,
                        "conversions": r.conversions,
                        "conversion_value_micros": r.conversion_value_micros,
                    }
                    for r in rows
                ]
            )
            numbers = (
                "impressions",
                "clicks",
                "spend_micros",
                "conversions",
                "conversion_value_micros",
            )
            s.execute(
                statement.on_conflict_do_update(
                    index_elements=["network_object_id", "day"],
                    set_={n: statement.excluded[n] for n in numbers} | {"updated_at": func.now()},
                )
            )
        s.commit()
        _match_reality(s, account_id, network, account)
        workspace = guardrails.lock_workspace(s, job.workspace_id)
        if (
            not workspace.paused
            and guardrails.committed_daily(s, workspace.id)
            and guardrails.close_to_cap(s, workspace)
        ):
            changes.pause_everything(
                s, workspace.id, reason="This month's spend reached the monthly limit"
            )
        schedule_sync(s, job.workspace_id, account_id, after=job)


def _match_reality(s: Session, account_id: UUID, network: Network, account: Account) -> None:
    """Record budgets and pauses that changed on the network itself, or whose answer was lost.

    The limits are only as good as what they add up, so they must use what is really running.
    """
    campaigns = s.execute(
        select(NetworkCampaign, NetworkObject.external_id)
        .join(NetworkObject, NetworkObject.network_campaign_id == NetworkCampaign.id)
        .where(
            NetworkCampaign.ad_account_id == account_id,
            NetworkCampaign.status.in_([CampaignStatus.ACTIVE, CampaignStatus.PAUSED]),
            NetworkObject.kind == "campaign",
        )
    ).all()
    s.commit()
    for campaign, external_id in campaigns:
        try:
            with _only_one_at_a_time(campaign.id):
                remote = network.read(account, external_id)
                guardrails.lock_workspace(s, campaign.workspace_id)
                s.refresh(campaign)
                known = (campaign.status, campaign.daily_budget_micros)
                actual = (
                    CampaignStatus.ACTIVE if remote.active else CampaignStatus.PAUSED,
                    remote.settings["daily_budget_micros"],
                )
                # A launch approved a moment ago has its own job and is not a difference.
                if known != actual and campaign.status != CampaignStatus.LAUNCHING:
                    campaign.status, campaign.daily_budget_micros = actual
                    record(
                        s,
                        campaign.workspace_id,
                        "worker",
                        "campaign.changed_on_network",
                        campaign.id,
                        {"before": list(known), "after": list(actual)},
                    )
                s.commit()
        except Busy:
            continue  # a change is being carried out right now; the next hour will do


def sync_failed(job: Claimed, error: str) -> None:
    account_id = UUID(job.payload["ad_account_id"])
    with session_scope(job.workspace_id) as s:
        record(s, job.workspace_id, "worker", "results.sync_failed", account_id, {"error": error})
        schedule_sync(s, job.workspace_id, account_id, after=job)


HANDLERS = {
    "apply_change": Handler(apply_change, change_failed),
    "sync_metrics": Handler(sync_metrics, sync_failed),
}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("worker started")
    while not stop.is_set():
        try:
            idle = not run_next(HANDLERS)
        except Exception:
            log.exception("could not reach the job queue")
            idle = True
        if idle:
            stop.wait(1)
