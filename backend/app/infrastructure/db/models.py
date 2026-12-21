"""SQLAlchemy ORM models for PandaProbe.

All table definitions live here so that Alembic can discover them via
``Base.metadata`` for auto-generated migrations.
"""

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKeyConstraint,
    SmallInteger,
    REAL,
    text,
    Date,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.registry.constants import (
    EvaluationStatus,
    InvitationStatus,
    MembershipRole,
    MonitorStatus,
    ScoreDataType,
    ScoreSource,
    ScoreStatus,
    SpanKind,
    SpanStatusCode,
    SubscriptionPlan,
    SubscriptionStatus,
    TraceStatus,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Shared declarative base for every ORM model."""

    pass


# ---------------------------------------------------------------------------
# Users & Identity
# ---------------------------------------------------------------------------


class UserModel(Base):
    """Registered user linked to an external identity provider."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    external_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    last_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    memberships: Mapped[list["MembershipModel"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    sent_invitations: Mapped[list["InvitationModel"]] = relationship(
        back_populates="inviter", cascade="all, delete-orphan"
    )


class OrganizationModel(Base):
    """Tenant account."""

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    memberships: Mapped[list["MembershipModel"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )
    projects: Mapped[list["ProjectModel"]] = relationship(back_populates="organization", cascade="all, delete-orphan")
    api_keys: Mapped[list["APIKeyModel"]] = relationship(back_populates="organization", cascade="all, delete-orphan")
    subscription: Mapped["SubscriptionModel | None"] = relationship(
        back_populates="organization", uselist=False, cascade="all, delete-orphan"
    )
    usage_records: Mapped[list["UsageRecordModel"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )
    invitations: Mapped[list["InvitationModel"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan"
    )


class MembershipModel(Base):
    """Join table linking users to organizations with a role."""

    __tablename__ = "memberships"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    role: Mapped[str] = mapped_column(
        SAEnum(MembershipRole, name="membership_role", create_constraint=False, native_enum=False, length=20),
        default=MembershipRole.MEMBER,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    user: Mapped["UserModel"] = relationship(back_populates="memberships")
    organization: Mapped["OrganizationModel"] = relationship(back_populates="memberships")

    __table_args__ = (UniqueConstraint("user_id", "org_id", name="uq_membership_user_org"),)


class InvitationModel(Base):
    """Email-based invitation to join an organization."""

    __tablename__ = "invitations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(
        SAEnum(MembershipRole, name="membership_role", create_constraint=False, native_enum=False, length=20),
        default=MembershipRole.MEMBER,
        nullable=False,
    )
    invited_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    status: Mapped[str] = mapped_column(
        SAEnum(InvitationStatus, name="invitation_status", create_constraint=False, native_enum=False, length=20),
        default=InvitationStatus.PENDING,
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    organization: Mapped["OrganizationModel"] = relationship(back_populates="invitations")
    inviter: Mapped["UserModel"] = relationship(back_populates="sent_invitations")

    __table_args__ = (Index("ix_invitation_org_email", "org_id", "email"),)


class ProjectModel(Base):
    """Project within an organization that groups traces."""

    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    organization: Mapped["OrganizationModel"] = relationship(back_populates="projects")
    traces: Mapped[list["TraceModel"]] = relationship(back_populates="project", passive_deletes=True)
    eval_runs: Mapped[list["EvalRunModel"]] = relationship(back_populates="project", passive_deletes=True)

    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_project_org_name"),
        Index("ix_projects_org_id", "org_id"),
    )


class APIKeyModel(Base):
    """Hashed API key scoped to an organization."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    key_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)

    organization: Mapped["OrganizationModel"] = relationship(back_populates="api_keys")


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------


class TraceModel(Base):
    """Top-level trace representing an agentic workflow execution."""

    __tablename__ = "traces"

    trace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(
        SAEnum(TraceStatus, name="trace_status", create_constraint=False, native_enum=False, length=20),
        default=TraceStatus.PENDING,
        nullable=False,
    )
    input: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String), default=list, nullable=False)
    environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    release: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    project: Mapped["ProjectModel"] = relationship(back_populates="traces")
    spans: Mapped[list["SpanModel"]] = relationship(
        back_populates="trace",
        cascade="all, delete-orphan",
        order_by="SpanModel.started_at.asc(), SpanModel.span_id.asc()",
    )
    trace_scores: Mapped[list["TraceScoreModel"]] = relationship(back_populates="trace", passive_deletes=True)

    __table_args__ = (
        Index("ix_traces_project_id_created", "project_id", "created_at"),
        Index("ix_traces_session_id", "project_id", "session_id"),
        Index("ix_traces_tags", "tags", postgresql_using="gin"),
        Index("ix_traces_project_status", "project_id", "status"),
        Index("ix_traces_project_user_id", "project_id", "user_id"),
        Index("ix_traces_project_started", "project_id", "started_at"),
    )


class SpanModel(Base):
    """A single unit of work within a trace."""

    __tablename__ = "spans"

    span_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("traces.trace_id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_span_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    kind: Mapped[str] = mapped_column(
        SAEnum(SpanKind, name="span_kind", create_constraint=False, native_enum=False, length=20),
        default=SpanKind.OTHER,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        SAEnum(SpanStatusCode, name="span_status_code", create_constraint=False, native_enum=False, length=20),
        default=SpanStatusCode.UNSET,
        nullable=False,
    )
    input: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    output: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    token_usage: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    completion_start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model_parameters: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    cost: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    trace: Mapped["TraceModel"] = relationship(back_populates="spans")

    __table_args__ = (Index("ix_spans_trace_id", "trace_id"),)


# ---------------------------------------------------------------------------
# Eval Monitors, Eval Runs & Trace Scores
# ---------------------------------------------------------------------------


class EvalMonitorModel(Base):
    """A persistent evaluation schedule that spawns eval runs on a cadence."""

    __tablename__ = "eval_monitors"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    target_type: Mapped[str] = mapped_column(String(20), nullable=False)
    metric_names: Mapped[list[str]] = mapped_column(ARRAY(String(255)), nullable=False)
    filters: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    sampling_rate: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cadence: Mapped[str] = mapped_column(String(50), nullable=False)
    only_if_changed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(
        SAEnum(MonitorStatus, name="monitor_status", create_constraint=False, native_enum=False, length=20),
        default=MonitorStatus.ACTIVE,
        nullable=False,
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("eval_runs.id", ondelete="SET NULL", use_alter=True, name="fk_eval_monitors_last_run_id"),
        nullable=True,
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    project: Mapped["ProjectModel"] = relationship()
    eval_runs: Mapped[list["EvalRunModel"]] = relationship(
        back_populates="monitor",
        foreign_keys="EvalRunModel.monitor_id",
        passive_deletes=True,
    )

    __table_args__ = (
        Index("ix_eval_monitors_project", "project_id", "status"),
        Index("ix_eval_monitors_next_run", "status", "next_run_at"),
    )


class EvalRunModel(Base):
    """A batch evaluation job that applies metrics to a filtered set of traces."""

    __tablename__ = "eval_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_type: Mapped[str] = mapped_column(String(20), default="TRACE", nullable=False)
    metric_names: Mapped[list[str]] = mapped_column(ARRAY(String(255)), nullable=False)
    filters: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    sampling_rate: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        SAEnum(EvaluationStatus, name="evaluation_status", create_constraint=False, native_enum=False, length=20),
        default=EvaluationStatus.PENDING,
        nullable=False,
    )
    total_targets: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    evaluated_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    monitor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("eval_monitors.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    project: Mapped["ProjectModel"] = relationship(back_populates="eval_runs")
    trace_scores: Mapped[list["TraceScoreModel"]] = relationship(back_populates="eval_run", passive_deletes=True)
    monitor: Mapped["EvalMonitorModel | None"] = relationship(back_populates="eval_runs", foreign_keys=[monitor_id])

    __table_args__ = (Index("ix_eval_runs_project", "project_id", "created_at"),)


class TraceScoreModel(Base):
    """A single score for a single trace, from any source."""

    __tablename__ = "trace_scores"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("traces.trace_id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    data_type: Mapped[str] = mapped_column(
        SAEnum(ScoreDataType, name="score_data_type", create_constraint=False, native_enum=False, length=20),
        default=ScoreDataType.NUMERIC,
        nullable=False,
    )
    value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(
        SAEnum(ScoreSource, name="score_source", create_constraint=False, native_enum=False, length=20),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        SAEnum(ScoreStatus, name="score_status", create_constraint=False, native_enum=False, length=20),
        default=ScoreStatus.SUCCESS,
        nullable=False,
    )
    eval_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("eval_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    author_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    config_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    trace: Mapped["TraceModel"] = relationship(back_populates="trace_scores")
    project: Mapped["ProjectModel"] = relationship()
    eval_run: Mapped["EvalRunModel | None"] = relationship(back_populates="trace_scores")

    __table_args__ = (
        Index("ix_trace_scores_trace_id", "trace_id"),
        Index("ix_trace_scores_project_name", "project_id", "name"),
        Index("ix_trace_scores_eval_run", "eval_run_id"),
        Index("ix_trace_scores_project_created", "project_id", "created_at"),
    )


class SessionScoreModel(Base):
    """A single score for a session (agent-level), from any source."""

    __tablename__ = "session_scores"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    data_type: Mapped[str] = mapped_column(
        SAEnum(ScoreDataType, name="score_data_type", create_constraint=False, native_enum=False, length=20),
        default=ScoreDataType.NUMERIC,
        nullable=False,
    )
    value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(
        SAEnum(ScoreSource, name="score_source", create_constraint=False, native_enum=False, length=20),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        SAEnum(ScoreStatus, name="score_status", create_constraint=False, native_enum=False, length=20),
        default=ScoreStatus.SUCCESS,
        nullable=False,
    )
    eval_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("eval_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    author_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    environment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    config_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    project: Mapped["ProjectModel"] = relationship()
    eval_run: Mapped["EvalRunModel | None"] = relationship()

    __table_args__ = (
        Index("ix_session_scores_project_session", "project_id", "session_id"),
        Index("ix_session_scores_project_name", "project_id", "name", "created_at"),
        Index("ix_session_scores_eval_run", "eval_run_id"),
    )


# ---------------------------------------------------------------------------
# Subscriptions & Usage
# ---------------------------------------------------------------------------


class SubscriptionModel(Base):
    """An organization's subscription to a PandaProbe plan."""

    __tablename__ = "subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    plan: Mapped[str] = mapped_column(
        SAEnum(SubscriptionPlan, name="subscription_plan", create_constraint=False, native_enum=False, length=20),
        default=SubscriptionPlan.HOBBY,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        SAEnum(SubscriptionStatus, name="subscription_status", create_constraint=False, native_enum=False, length=20),
        default=SubscriptionStatus.ACTIVE,
        nullable=False,
    )
    stripe_customer_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    current_period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    current_period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    organization: Mapped["OrganizationModel"] = relationship(back_populates="subscription")

    __table_args__ = (Index("ix_subscriptions_org_id", "org_id"),)


class BillingReportModel(Base):
    """Durable overage intent, independent of whether its usage period is closed."""

    __tablename__ = "billing_reports"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usage_record_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("usage_records.id", ondelete="CASCADE"), nullable=False
    )
    stripe_customer_id: Mapped[str] = mapped_column(String(255), nullable=False)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    closing_invoice_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    snapshot_trace_count: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_trace_eval_count: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_session_eval_count: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_decision_trace_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    snapshot_decision_session_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pricing: Mapped[dict] = mapped_column(JSONB, nullable=False)
    requests: Mapped[dict] = mapped_column(JSONB, nullable=False)
    attempted_at: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    stripe_item_ids: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    __table_args__ = (
        Index("ix_billing_reports_status_created", "status", "created_at"),
        Index("ix_billing_reports_usage_record", "usage_record_id"),
        UniqueConstraint("usage_record_id", "closing_invoice_id", name="uq_billing_report_closure"),
    )


class UsageRecordModel(Base):
    """Aggregated usage counters for a single billing period."""

    __tablename__ = "usage_records"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    trace_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    trace_eval_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    session_eval_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reported_trace_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reported_trace_eval_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reported_session_eval_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    decision_trace_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    decision_session_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reported_decision_trace_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reported_decision_session_eval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    billed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stripe_invoice_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    organization: Mapped["OrganizationModel"] = relationship(back_populates="usage_records")

    __table_args__ = (
        UniqueConstraint("org_id", "period_start", name="uq_usage_record_org_period"),
        Index("ix_usage_records_org_period", "org_id", "period_start"),
    )


class UsageProjectModel(Base):
    """Original Redis-metered categories by project, checkpointed with the organization totals.

    A deleted project retains only the accounting identifier and counts. Decision
    events are settled in their own ledger and are never written to this table.
    """

    __tablename__ = "usage_projects"

    org_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    project_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    trace_count: Mapped[int] = mapped_column(BigInteger, default=0)
    trace_eval_count: Mapped[int] = mapped_column(BigInteger, default=0)
    session_eval_count: Mapped[int] = mapped_column(BigInteger, default=0)
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "period_start"],
            ["usage_records.org_id", "usage_records.period_start"],
            ondelete="CASCADE",
            name="fk_usage_projects_period",
        ),
    )


# Project-scoped Miner data. Source erasure cascades through assessment references.
# Accounting intentionally survives project/trace deletion and contains no source text.


class MinerDispatchModel(Base):
    """Fleet-wide suspension history. No project data or customer-controlled writes."""

    __tablename__ = "miner_dispatch_changes"

    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    suspended: Mapped[bool] = mapped_column(Boolean)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))


class MinerPolicyModel(Base):
    """One admission fence per project, independent of the number of workers."""

    __tablename__ = "miner_policy"

    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="DISABLED")
    drain_to: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(80))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=0)
    policy_version: Mapped[int] = mapped_column(Integer, default=0)
    policy: Mapped[dict] = mapped_column(JSONB, default=dict)
    consent: Mapped[dict] = mapped_column(JSONB, default=dict)
    actor_id: Mapped[uuid.UUID | None]
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    gap_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)
    # Null when all retained assessments have the current threshold policy.
    projection_after: Mapped[int | None] = mapped_column(BigInteger)
    # Virtual finish times for cost-weighted scheduling across replicas.
    scheduled_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    # Number of granted slots modulo ten. Separate from the decaying token
    # balance so a slow project still receives its reserved history turn.
    history_turn: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "state IN ('DISABLED','RUNNING','DRAINING','PAUSED','LIMITED','ERROR')", name="ck_miner_state"
        ),
    )


class MinerOperationModel(Base):
    """Immutable lifecycle, consent and review receipts, scoped idempotency keys."""

    __tablename__ = "miner_operations"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    actor_id: Mapped[uuid.UUID]
    action: Mapped[str] = mapped_column(String(32))
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int]
    attributes: Mapped[dict] = mapped_column(JSONB)
    response: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (Index("ix_miner_operations_revision", "project_id", "revision"),)


class MinerSpecModel(Base):
    """Versioned dictionary for interpreting packed probabilities after template changes."""

    __tablename__ = "miner_specs"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    spec: Mapped[dict] = mapped_column(JSONB)


class MinerBackfillModel(Base):
    """Bounded, cancellable history or catch-up authorization with a stable high water mark."""

    __tablename__ = "miner_backfills"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cursor_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_id: Mapped[uuid.UUID | None]
    kind: Mapped[str] = mapped_column(String(12))
    origin: Mapped[str] = mapped_column(String(12))
    fresh: Mapped[bool] = mapped_column(default=False)
    event_limit: Mapped[int]
    enqueued: Mapped[int] = mapped_column(default=0)
    completed: Mapped[int] = mapped_column(default=0)
    policy_version: Mapped[int]
    status: Mapped[str] = mapped_column(String(16), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (
        CheckConstraint(
            "event_limit>0 AND enqueued<=event_limit AND completed<=enqueued", name="ck_miner_backfill_limit"
        ),
    )


class MinerTargetModel(Base):
    """The current node, source generation, and a coalescing one-slot work queue."""

    __tablename__ = "miner_targets"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("miner_policy.project_id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(8))
    trace_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("traces.trace_id", ondelete="CASCADE"))
    session_id: Mapped[str | None] = mapped_column(String(255))
    # Only session targets populate conversation_id. Trace membership uses session_id.
    conversation_id: Mapped[str | None] = mapped_column(String(255))
    source_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    generation: Mapped[int] = mapped_column(BigInteger, default=1)
    environment: Mapped[str | None] = mapped_column(String(255))
    release: Mapped[str | None] = mapped_column(String(255))
    workflow: Mapped[str] = mapped_column(String(512))
    policy_version: Mapped[int]
    quality: Mapped[str] = mapped_column(String(16), default="waiting")
    reason: Mapped[str | None] = mapped_column(String(120))
    current_id: Mapped[int | None] = mapped_column(BigInteger)
    last_scan: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Stable, append-only decision metric bits are shared between both scopes.
    eligible_mask: Mapped[int] = mapped_column(Integer, default=0)
    failed_mask: Mapped[int] = mapped_column(Integer, default=0)
    primary_issue: Mapped[uuid.UUID | None]
    x: Mapped[int] = mapped_column(Integer, default=0)
    y: Mapped[int] = mapped_column(Integer, default=0)
    # A null due_at removes a finished job from the ready index.
    first_dirty: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[uuid.UUID | None]
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    corrections: Mapped[int] = mapped_column(SmallInteger, default=0)
    reopens: Mapped[int] = mapped_column(SmallInteger, default=0)
    turn_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(UUID(as_uuid=True)))
    # Sparse local diagnostics for terminal errors without a decision assessment.
    local_evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    scan_id: Mapped[str | None] = mapped_column(String(64))
    backfill_id: Mapped[uuid.UUID | None]
    origin: Mapped[str] = mapped_column(String(12), default="live")
    intent: Mapped[str] = mapped_column(String(40), default="initial")
    __table_args__ = (
        CheckConstraint(
            "(kind='trace' AND trace_id IS NOT NULL AND conversation_id IS NULL) OR (kind='session' AND trace_id IS NULL AND conversation_id IS NOT NULL AND session_id IS NOT NULL AND session_id=conversation_id)",
            name="ck_miner_target_kind",
        ),
        CheckConstraint("(lease IS NULL) = (expires_at IS NULL)", name="ck_miner_lease_expiry"),
        UniqueConstraint("project_id", "id", name="uq_miner_target_owner"),
        UniqueConstraint("project_id", "trace_id", name="uq_miner_trace"),
        UniqueConstraint("project_id", "conversation_id", name="uq_miner_conversation"),
        ForeignKeyConstraint(
            ["project_id", "backfill_id"],
            ["miner_backfills.project_id", "miner_backfills.id"],
            name="fk_miner_target_backfill",
        ),
        Index(
            "ix_miner_ready",
            "project_id",
            "origin",
            "due_at",
            "id",
            postgresql_where=text("due_at IS NOT NULL AND lease IS NULL"),
        ),
        Index(
            "ix_miner_outstanding",
            "project_id",
            "changed_at",
            postgresql_where=text("due_at IS NOT NULL OR quality IN ('unavailable','stale')"),
        ),
        Index("ix_miner_turns", "turn_ids", postgresql_using="gin", postgresql_where=text("turn_ids IS NOT NULL")),
        Index("ix_miner_expiry", "expires_at", postgresql_where=text("lease IS NOT NULL")),
        Index("ix_miner_nodes", "project_id", "kind", "source_at", "id"),
        Index("ix_miner_viewport", "project_id", "kind", "x", "y", "source_at"),
        Index(
            "ix_miner_adjacency",
            "project_id",
            "session_id",
            "source_at",
            "trace_id",
            postgresql_where=text("session_id IS NOT NULL"),
        ),
        Index("ix_miner_history_work", "project_id", "backfill_id", postgresql_where=text("backfill_id IS NOT NULL")),
    )


class MinerErasureModel(Base):
    """Short-lived deletion fence for deliveries that outlive a source."""

    __tablename__ = "miner_erasures"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    source_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_miner_erasure_expiry", "expires_at"),)


class MinerAssessmentModel(Base):
    """Immutable distributions for a single target and inference specification."""

    __tablename__ = "miner_assessments"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    project_id: Mapped[uuid.UUID]
    target_id: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    spec: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    intent: Mapped[str] = mapped_column(String(40))
    scan_id: Mapped[str] = mapped_column(String(64))
    slots: Mapped[list[float]] = mapped_column(ARRAY(REAL))
    tool_match: Mapped[float | None] = mapped_column(REAL)
    provider_revision: Mapped[str | None] = mapped_column(String(128))
    adapter: Mapped[str] = mapped_column(String(96))
    input_tokens: Mapped[int]
    policy_version: Mapped[int]
    assessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "target_id"],
            ["miner_targets.project_id", "miner_targets.id"],
            ondelete="CASCADE",
            name="fk_miner_result_target",
        ),
        ForeignKeyConstraint(
            ["project_id", "spec"],
            ["miner_specs.project_id", "miner_specs.revision"],
            ondelete="CASCADE",
            name="fk_miner_result_spec",
        ),
        UniqueConstraint("project_id", "target_id", "spec", "digest", "intent", name="uq_miner_inference"),
        UniqueConstraint("project_id", "target_id", "id", name="uq_miner_assessment_owner"),
    )


class MinerEvidenceModel(Base):
    """Current source binding, refreshed when identical inference is reused."""

    __tablename__ = "miner_evidence"
    project_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    target_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    assessment_id: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    manifest: Mapped[list] = mapped_column(JSONB)
    skipped: Mapped[dict] = mapped_column(JSONB)
    diagnostics: Mapped[list] = mapped_column(JSONB)
    path: Mapped[list] = mapped_column(JSONB)
    thresholds: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "target_id", "assessment_id"],
            ["miner_assessments.project_id", "miner_assessments.target_id", "miner_assessments.id"],
            ondelete="CASCADE",
            name="fk_miner_evidence_source",
        ),
    )


class MinerIssueModel(Base):
    """A stable structural issue with a bounded, sanitized representative."""

    __tablename__ = "miner_issues"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    signature: Mapped[str] = mapped_column(String(64))
    partition: Mapped[str] = mapped_column(String(64))
    family: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(256))
    features: Mapped[dict] = mapped_column(JSONB)
    anchor_x: Mapped[int]
    anchor_y: Mapped[int]
    group_version: Mapped[int] = mapped_column(default=1)
    revision: Mapped[int] = mapped_column(default=1)
    status: Mapped[str] = mapped_column(String(32), default="new")
    merged_into: Mapped[uuid.UUID | None]
    # An assignment is scoped to a membership, never a reusable email or user name.
    assignee_membership_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("memberships.id", ondelete="SET NULL", name="fk_miner_assignee")
    )
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("project_id", "signature", name="uq_miner_issue_signature"),
        Index("ix_miner_candidates", "project_id", "partition", "last_seen"),
        Index(
            "ix_miner_assignee",
            "assignee_membership_id",
            postgresql_where=text("assignee_membership_id IS NOT NULL"),
        ),
    )


class MinerMatchModel(Base):
    """Route a confidently matched structural signature to its original issue.

    One sparse row per noncanonical signature. Reviewer overrides apply
    after lookup. There is no trace, session or customer payload here.
    """

    __tablename__ = "miner_matches"
    project_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    signature: Mapped[str] = mapped_column(String(64), primary_key=True)
    issue_id: Mapped[uuid.UUID]
    distance: Mapped[float] = mapped_column(REAL)
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "issue_id"],
            ["miner_issues.project_id", "miner_issues.id"],
            ondelete="CASCADE",
            name="fk_miner_match_issue",
        ),
        CheckConstraint("distance BETWEEN 0 AND 1", name="ck_miner_match_distance"),
        Index("ix_miner_match_issue", "project_id", "issue_id"),
    )


class MinerFindingModel(Base):
    """Sparse symptom and current or historical issue membership."""

    __tablename__ = "miner_findings"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    project_id: Mapped[uuid.UUID]
    target_id: Mapped[int] = mapped_column(BigInteger)
    assessment_id: Mapped[int] = mapped_column(BigInteger)
    issue_id: Mapped[uuid.UUID]
    metric: Mapped[str] = mapped_column(String(64))
    severity: Mapped[int] = mapped_column(SmallInteger)
    handles: Mapped[list] = mapped_column(JSONB)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(default=True)
    distance: Mapped[float | None] = mapped_column(REAL)
    # Compact normalized features allow replacing a deleted representative without source re-reads.
    features: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "target_id", "assessment_id"],
            ["miner_assessments.project_id", "miner_assessments.target_id", "miner_assessments.id"],
            ondelete="CASCADE",
            name="fk_miner_finding_result",
        ),
        ForeignKeyConstraint(
            ["project_id", "issue_id"],
            ["miner_issues.project_id", "miner_issues.id"],
            ondelete="CASCADE",
            name="fk_miner_finding_issue",
        ),
        Index(
            "ix_miner_members", "project_id", "issue_id", "observed_at", "target_id", postgresql_where=text("active")
        ),
        Index("ix_miner_reverse", "project_id", "target_id", "assessment_id"),
        Index(
            "uq_current_symptom",
            "project_id",
            "target_id",
            "issue_id",
            "metric",
            unique=True,
            postgresql_where=text("active"),
        ),
    )


class MinerReviewModel(Base):
    """Append-only reviewer decisions including explicit reassignment and exclusion."""

    __tablename__ = "miner_reviews"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID]
    issue_id: Mapped[uuid.UUID]
    actor_id: Mapped[uuid.UUID]
    action: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(String(500))
    destination: Mapped[uuid.UUID | None]
    # Preserve only the opaque historical identifier, as with actor_id.
    assignee_membership_id: Mapped[uuid.UUID | None]
    targets: Mapped[list] = mapped_column(ARRAY(BigInteger), default=list)
    revision: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "issue_id"],
            ["miner_issues.project_id", "miner_issues.id"],
            ondelete="CASCADE",
            name="fk_miner_review_issue",
        ),
        Index("ix_miner_issue_history", "project_id", "issue_id", "revision"),
    )


class MinerChangeModel(Base):
    """Sharded change clocks for expiring stale tiles and cursors without a hot project row."""

    __tablename__ = "miner_changes"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    shard: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, default=1)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class MinerRollupModel(Base):
    """Rebuildable hourly counts for unfiltered project overview and trends."""

    __tablename__ = "miner_rollups"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    counts: Mapped[dict] = mapped_column(JSONB, default=dict)
    dirty: Mapped[bool] = mapped_column(default=True)
    # Fixed-width maintenance state avoids detoasting every clean bucket on each worker poll.
    format_version: Mapped[int] = mapped_column(SmallInteger, server_default="0", default=0)
    repair_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_miner_rollup_dirty", "bucket", postgresql_where=text("dirty")),
        Index("ix_miner_rollup_format", "format_version", "bucket"),
    )


class DecisionUsageModel(Base):
    """One logical decision entitlement, with no trace, session, user or evidence data."""

    __tablename__ = "decision_eval_usage"
    scan_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    project_id: Mapped[uuid.UUID]
    kind: Mapped[str] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(String(16), default="miner")
    origin: Mapped[str] = mapped_column(String(12))
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12))
    reservation: Mapped[uuid.UUID | None]
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint(
            "kind IN ('trace','session') AND status IN ('reserved','settled','released')",
            name="ck_decision_usage_kind_state",
        ),
        CheckConstraint(
            "(status='settled')=(settled_at IS NOT NULL) AND (status='reserved')=(reservation IS NOT NULL AND expires_at IS NOT NULL)",
            name="ck_decision_reservation",
        ),
        UniqueConstraint("project_id", "scan_id", name="uq_decision_owner"),
        Index("ix_decision_usage_period", "org_id", "period_start", "status", "kind"),
        Index("ix_decision_usage_project", "project_id", "period_start", "source", "status", "kind", "settled_at"),
        Index("ix_decision_reservations", "expires_at", postgresql_where=text("status='reserved'")),
    )


# Customer-facing exception counts do not need to scan every successful physical request.
DECISION_ACTIVITY = "(retry OR outcome NOT IN ('published','received','dispatched','superseded'))"


class DecisionAttemptModel(Base):
    """Cost of one physical call. Never used as a customer usage counter."""

    __tablename__ = "decision_eval_attempts"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    project_id: Mapped[uuid.UUID]
    scan_id: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(96))
    bundle: Mapped[str] = mapped_column(String(64))
    price_revision: Mapped[str] = mapped_column(String(64))
    # An unbilled correction may belong to a later period than the original settlement.
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry: Mapped[bool] = mapped_column(server_default=text("false"))
    estimated_tokens: Mapped[int]
    input_tokens: Mapped[int | None]
    latency_ms: Mapped[int | None]
    cost_nano_usd: Mapped[int | None] = mapped_column(BigInteger)
    outcome: Mapped[str] = mapped_column(String(40), default="dispatched")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "scan_id"],
            ["decision_eval_usage.project_id", "decision_eval_usage.scan_id"],
            ondelete="CASCADE",
            name="fk_decision_attempt_usage",
        ),
        Index("ix_decision_attempt_scan", "project_id", "scan_id"),
        Index("ix_decision_attempt_time", "created_at"),
        Index("ix_decision_attempt_activity", "project_id", "period_start", postgresql_where=text(DECISION_ACTIVITY)),
    )


class MinerMeterModel(Base):
    """Constant-time cap check projected from reservations under a single project lock."""

    __tablename__ = "miner_meters"
    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("miner_policy.project_id", ondelete="CASCADE"), primary_key=True
    )
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reserved: Mapped[int] = mapped_column(default=0)
    traces: Mapped[int] = mapped_column(default=0)
    sessions: Mapped[int] = mapped_column(default=0)
    __table_args__ = (CheckConstraint("reserved>=0 AND traces>=0 AND sessions>=0", name="ck_miner_meter_nonnegative"),)


class DecisionUsageDayModel(Base):
    """Rebuildable project analytics, incremented only by a successful first settlement."""

    __tablename__ = "decision_usage_days"
    project_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    origin: Mapped[str] = mapped_column(String(12), primary_key=True)
    traces: Mapped[int]
    sessions: Mapped[int]
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "period_start"],
            ["miner_meters.project_id", "miner_meters.period_start"],
            ondelete="CASCADE",
            name="fk_decision_day_meter",
        ),
        CheckConstraint("traces>=0 AND sessions>=0", name="ck_decision_day_nonnegative"),
    )


class DecisionAttemptDayModel(Base):
    """Aggregate cost after individual attempt receipts expire. No source or logical scan IDs."""

    __tablename__ = "decision_attempt_days"
    project_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    model: Mapped[str] = mapped_column(String(96), primary_key=True)
    bundle: Mapped[str] = mapped_column(String(64), primary_key=True)
    price_revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(40), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    attempts: Mapped[int]
    retries: Mapped[int]
    unknown_usage: Mapped[int]
    estimated_tokens: Mapped[int] = mapped_column(BigInteger)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cost_nano_usd: Mapped[int] = mapped_column(BigInteger)
    __table_args__ = (Index("ix_decision_attempt_day", "day"),)
