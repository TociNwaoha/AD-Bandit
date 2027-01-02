"""Database tables. Money is stored in micros: 1,000,000 micros is one unit of the currency."""

import enum
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Json = dict[str, Any]


def now() -> datetime:
    return datetime.now(UTC)


class Role(enum.StrEnum):
    VIEWER = "viewer"
    EDITOR = "editor"
    ADMIN = "admin"
    OWNER = "owner"


class CampaignStatus(enum.StrEnum):
    DRAFT = "draft"
    LAUNCHING = "launching"  # approved to run, and counted as spending from that moment
    ACTIVE = "active"
    PAUSED = "paused"
    FAILED = "failed"


class ChangeAction(enum.StrEnum):
    LAUNCH = "launch"
    SET_BUDGET = "set_budget"
    PAUSE = "pause"
    RESUME = "resume"


class ChangeSource(enum.StrEnum):
    USER = "user"
    OPTIMIZER = "optimizer"
    AGENT = "agent"
    SYSTEM = "system"  # safety pauses made by Ad Bandit itself


class ChangeStatus(enum.StrEnum):
    PENDING = "pending_approval"
    APPROVED = "approved"
    APPLIED = "applied"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    FAILED = "failed"


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        Json: JSONB,
        str: Text,
        Role: String(20),
        CampaignStatus: String(20),
        ChangeAction: String(20),
        ChangeSource: String(20),
        ChangeStatus: String(20),
        JobStatus: String(20),
    }


class User(Base):
    __tablename__ = "users"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # Id from the sign-in service. Empty until an invited person signs in for the first time.
    subject: Mapped[str | None] = mapped_column(unique=True)
    email: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Password(Base):
    """Only for people who sign in on the hosted web page."""

    __tablename__ = "passwords"
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    hash: Mapped[str]


class BrowserSession(Base):
    """A browser that is signed in. Deleting the row signs it out."""

    __tablename__ = "browser_sessions"
    token_hash: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime]


class PasswordLink(Base):
    """A link to choose a password with. Works once."""

    __tablename__ = "password_links"
    token_hash: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime]


class SignInAttempt(Base):
    """Recent attempts per email, to stop password guessing."""

    __tablename__ = "sign_in_attempts"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(index=True)
    created_at: Mapped[datetime] = mapped_column(default=now)


class DeletionRequest(Base):
    """Proof for someone who asked Meta to have their data deleted. Says nothing about who."""

    __tablename__ = "deletion_requests"
    code: Mapped[str] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        CheckConstraint("monthly_cap_micros >= 0", name="monthly_cap"),
        CheckConstraint("campaign_daily_cap_micros >= 0", name="daily_cap"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str]
    currency: Mapped[str] = mapped_column(String(3))
    monthly_cap_micros: Mapped[int] = mapped_column(BigInteger)
    campaign_daily_cap_micros: Mapped[int] = mapped_column(BigInteger)
    paused: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=now)


class InWorkspace:
    """A row that belongs to one workspace. The database hides it from every other workspace."""

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(default=now)


def same_workspace(column: str, table: str, ondelete: str | None = None) -> ForeignKeyConstraint:
    """A link that the database only accepts between rows of the same workspace."""
    return ForeignKeyConstraint(
        ["workspace_id", column], [f"{table}.workspace_id", f"{table}.id"], ondelete=ondelete
    )


def linkable() -> UniqueConstraint:
    return UniqueConstraint("workspace_id", "id")


class Membership(InWorkspace, Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("workspace_id", "user_id"),)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[Role]


class Connection(InWorkspace, Base):
    """A sign-in to an ad network."""

    __tablename__ = "connections"
    __table_args__ = (linkable(),)
    network: Mapped[str]
    label: Mapped[str]
    token_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    # Meta sign-ins end after about 60 days. Empty when the sign-in has no known end.
    expires_at: Mapped[datetime | None]
    # connected, needs_reconnect or disconnected
    status: Mapped[str] = mapped_column(default="connected")
    # Who signed in, as Meta names them to this app. Meta uses it to ask for their data's deletion.
    network_user_id: Mapped[str | None] = mapped_column(index=True)


class AdAccount(InWorkspace, Base):
    __tablename__ = "ad_accounts"
    __table_args__ = (
        linkable(),
        UniqueConstraint("workspace_id", "network", "external_id"),
        same_workspace("connection_id", "connections"),
    )
    connection_id: Mapped[UUID]
    network: Mapped[str]
    external_id: Mapped[str]
    name: Mapped[str]
    currency: Mapped[str] = mapped_column(String(3))
    timezone: Mapped[str]
    # The Google manager account that gives access to this one, if any.
    manager_id: Mapped[str | None]
    # Whether results are read from this account.
    syncing: Mapped[bool] = mapped_column(default=True)
    last_synced_at: Mapped[datetime | None]


class CampaignPlan(InWorkspace, Base):
    """What the customer asked for, before it is turned into each network's own settings."""

    __tablename__ = "campaign_plans"
    __table_args__ = (linkable(), UniqueConstraint("workspace_id", "idempotency_key"))
    name: Mapped[str]
    brief: Mapped[Json]
    idempotency_key: Mapped[str | None]
    created_by: Mapped[UUID] = mapped_column(ForeignKey("users.id"))


class NetworkCampaign(InWorkspace, Base):
    """One campaign on one network."""

    __tablename__ = "network_campaigns"
    __table_args__ = (
        linkable(),
        UniqueConstraint("plan_id", "ad_account_id"),
        CheckConstraint("daily_budget_micros > 0", name="budget"),
        same_workspace("plan_id", "campaign_plans"),
        same_workspace("ad_account_id", "ad_accounts"),
    )
    plan_id: Mapped[UUID]
    ad_account_id: Mapped[UUID]
    status: Mapped[CampaignStatus] = mapped_column(default=CampaignStatus.DRAFT)
    daily_budget_micros: Mapped[int] = mapped_column(BigInteger)
    # The exact items to create, in order, as returned by the network's adapter.
    objects: Mapped[list[Json]] = mapped_column(JSONB)
    warnings: Mapped[list[str]] = mapped_column(JSONB, default=list)
    error: Mapped[str | None]


class NetworkObject(InWorkspace, Base):
    """A campaign, ad group or ad that exists on a network."""

    __tablename__ = "network_objects"
    __table_args__ = (
        linkable(),
        UniqueConstraint("network_campaign_id", "key"),
        same_workspace("network_campaign_id", "network_campaigns", "CASCADE"),
    )
    network_campaign_id: Mapped[UUID]
    kind: Mapped[str]
    key: Mapped[str]
    external_id: Mapped[str]


class Change(InWorkspace, Base):
    """One requested action on a campaign, whoever asked for it."""

    __tablename__ = "changes"
    __table_args__ = (
        linkable(),
        UniqueConstraint("workspace_id", "idempotency_key"),
        same_workspace("network_campaign_id", "network_campaigns", "CASCADE"),
        # Only one change that starts or reprices a campaign can be open at a time.
        Index(
            "uq_changes_one_open",
            "network_campaign_id",
            unique=True,
            postgresql_where=text(
                "status IN ('pending_approval', 'approved') AND action <> 'pause'"
            ),
        ),
    )
    network_campaign_id: Mapped[UUID]
    action: Mapped[ChangeAction]
    source: Mapped[ChangeSource]
    reason: Mapped[str]
    before: Mapped[Json]
    after: Mapped[Json]
    status: Mapped[ChangeStatus] = mapped_column(default=ChangeStatus.PENDING)
    requested_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error: Mapped[str | None]
    idempotency_key: Mapped[str | None]


class Numbers:
    """One day's results, as a network reports them."""

    day: Mapped[date] = mapped_column(Date)
    impressions: Mapped[int] = mapped_column(BigInteger)
    clicks: Mapped[int] = mapped_column(BigInteger)
    spend_micros: Mapped[int] = mapped_column(BigInteger)
    conversions: Mapped[float]
    conversion_value_micros: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class DailyMetric(InWorkspace, Numbers, Base):
    """One ad's results for one day, as the network reports them."""

    __tablename__ = "daily_metrics"
    __table_args__ = (
        UniqueConstraint("network_object_id", "day"),
        Index("ix_daily_metrics_workspace_day", "workspace_id", "day"),
        same_workspace("network_object_id", "network_objects", "CASCADE"),
    )
    network_object_id: Mapped[UUID]


class ImportedCampaign(InWorkspace, Base):
    """A campaign found in a connected account that Ad Bandit did not make.

    Kept apart from network_campaigns so it can never count toward limits or be changed: Ad Bandit
    only reports on it.
    """

    __tablename__ = "imported_campaigns"
    __table_args__ = (
        linkable(),
        UniqueConstraint("ad_account_id", "external_id"),
        same_workspace("ad_account_id", "ad_accounts", "CASCADE"),
    )
    ad_account_id: Mapped[UUID]
    external_id: Mapped[str]
    name: Mapped[str]
    active: Mapped[bool]
    # Empty when the budget is shared between campaigns or set on each ad set.
    daily_budget_micros: Mapped[int | None] = mapped_column(BigInteger)


class ImportedResult(InWorkspace, Numbers, Base):
    """One imported campaign's results for one day.

    Measured per campaign, because some Google campaign types have no results per ad.
    """

    __tablename__ = "imported_results"
    __table_args__ = (
        UniqueConstraint("imported_campaign_id", "day"),
        Index("ix_imported_results_workspace_day", "workspace_id", "day"),
        same_workspace("imported_campaign_id", "imported_campaigns", "CASCADE"),
    )
    imported_campaign_id: Mapped[UUID]


class Brand(InWorkspace, Base):
    """What the brand agent knows about a business: products, audience, tone, words to avoid."""

    __tablename__ = "brands"
    __table_args__ = (linkable(), UniqueConstraint("workspace_id", "name"))
    name: Mapped[str]
    profile: Mapped[Json]


class BrandMemory(InWorkspace, Base):
    """One fact, rule or lesson. Corrected by adding a new one that replaces it."""

    __tablename__ = "brand_memories"
    __table_args__ = (
        linkable(),
        same_workspace("brand_id", "brands", "CASCADE"),
        same_workspace("experiment_id", "experiments"),
        CheckConstraint("kind IN ('fact', 'rule', 'lesson')", name="kind"),
        CheckConstraint("source IN ('user', 'agent')", name="source"),
        # A lesson the agent draws must point at the experiment that supports it.
        CheckConstraint(
            "NOT (kind = 'lesson' AND source = 'agent' AND experiment_id IS NULL)", name="evidence"
        ),
    )
    brand_id: Mapped[UUID] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(String(20))
    content: Mapped[str]
    source: Mapped[str] = mapped_column(String(20))
    experiment_id: Mapped[UUID | None]
    replaced_at: Mapped[datetime | None]


class Experiment(InWorkspace, Base):
    """Something that was tried: why, what was expected, what happened and what went wrong."""

    __tablename__ = "experiments"
    __table_args__ = (
        linkable(),
        same_workspace("brand_id", "brands", "CASCADE"),
        same_workspace("change_id", "changes"),
        CheckConstraint("verdict IN ('open', 'worked', 'failed', 'unclear')", name="verdict"),
    )
    brand_id: Mapped[UUID] = mapped_column(index=True)
    change_id: Mapped[UUID | None]
    hypothesis: Mapped[str]
    expected: Mapped[str]
    outcome: Mapped[str | None]
    what_went_wrong: Mapped[str | None]
    verdict: Mapped[str] = mapped_column(String(20), default="open")
    evidence: Mapped[Json] = mapped_column(default=dict)
    closed_at: Mapped[datetime | None]


class AuditEvent(InWorkspace, Base):
    """Permanent history. The application role can add and read rows, not change or remove them."""

    __tablename__ = "audit_events"
    actor: Mapped[str]
    action: Mapped[str]
    subject: Mapped[str]
    data: Mapped[Json] = mapped_column(default=dict)


class Job(Base):
    """Background work. Saved in the same transaction as the change that needs it."""

    __tablename__ = "jobs"
    __table_args__ = (
        Index(
            "uq_jobs_open",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("ix_jobs_due", "run_at", postgresql_where=text("status IN ('queued', 'running')")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    kind: Mapped[str]
    payload: Mapped[Json]
    dedupe_key: Mapped[str]
    status: Mapped[JobStatus] = mapped_column(default=JobStatus.QUEUED)
    run_at: Mapped[datetime] = mapped_column(default=now)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    lease_until: Mapped[datetime | None]
    last_error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=now)


class SimulatedObject(Base):
    """State of the pretend ad network. Stands in for a company outside Ad Bandit."""

    __tablename__ = "simulated_objects"
    __table_args__ = (UniqueConstraint("account", "key"),)
    external_id: Mapped[str] = mapped_column(primary_key=True)
    account: Mapped[str]
    key: Mapped[str]
    kind: Mapped[str]
    parent_id: Mapped[str | None]
    status: Mapped[str]
    settings: Mapped[Json]
    created_on: Mapped[date] = mapped_column(Date)
