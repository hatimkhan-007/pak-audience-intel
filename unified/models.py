"""Relational schema of the centralised PostgreSQL database.

Design rules
------------
* Every user-owned row carries ``owner_id``. Child rows reference their parent through a *composite* foreign
  key ``(owner_id, parent_id)`` so the database itself guarantees that a row can never point at another
  user's parent (defence in depth behind the application-level ownership checks).
* Primary keys are UUIDs so identifiers in URLs cannot be enumerated.
* Large raw datasets are never stored here: files live in the upload directory (or object storage) and only
  metadata, ownership, checksums and analytical summaries are stored in PostgreSQL.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey,
                        ForeignKeyConstraint, Index, Integer, MetaData, Numeric, String, Text, UniqueConstraint, Uuid,
                        func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
Json = JSON().with_variant(JSONB(), "postgresql")
SENTIMENTS = ("Positive", "Neutral", "Negative")
ROLES = ("user", "admin")
USER_STATUSES = ("active", "disabled")
CAMPAIGN_STATUSES = ("Draft", "Active", "Paused", "Completed")
IMPORT_STATUSES = ("running", "completed", "completed_with_errors", "failed")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _owner() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


# --------------------------------------------------------------------------------------------- users & security
class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint("position('@' in email) > 1", name="email_has_at"),
        CheckConstraint(_in_list("role", ROLES), name="role_valid"),
        CheckConstraint(_in_list("status", USER_STATUSES), name="status_valid"),
        CheckConstraint("length(full_name) >= 2", name="full_name_length"),
    )

    id: Mapped[uuid.UUID] = _pk()
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="user", server_default="user")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sessions: Mapped[list["AuthSession"]] = relationship(back_populates="user", cascade="all, delete-orphan",
                                                         passive_deletes=True)


class AuthSession(Base):
    """Server-side session. Only the SHA-256 of the random cookie token is stored."""

    __tablename__ = "auth_sessions"
    __table_args__ = (Index("ix_auth_sessions_user_active", "user_id", "revoked_at"),)

    id: Mapped[uuid.UUID] = _pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(200))

    user: Mapped[User] = relationship(back_populates="sessions")


class LoginAttempt(Base):
    __tablename__ = "login_attempts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str | None] = mapped_column(String(254), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), index=True)
    succeeded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False,
                                                 index=True)


class RateLimitHit(Base):
    __tablename__ = "rate_limit_hits"
    __table_args__ = (Index("ix_rate_limit_hits_bucket_created", "bucket", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    bucket: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UsedCaptchaToken(Base):
    """Local replay protection in addition to the provider's single-use enforcement."""

    __tablename__ = "used_captcha_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False,
                                              index=True)


# --------------------------------------------------------------------------------------------- import tracking
class ImportJob(Base):
    __tablename__ = "import_jobs"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="uq_import_jobs_owner_id_id"),
        CheckConstraint(_in_list("status", IMPORT_STATUSES), name="status_valid"),
        CheckConstraint("rows_total >= 0 AND rows_accepted >= 0 AND rows_rejected >= 0 AND rows_duplicate >= 0",
                        name="counts_nonnegative"),
        # The same file may not be imported twice by the same user for the same purpose.
        Index("uq_import_jobs_successful_file", "owner_id", "kind", "file_sha256", unique=True,
              postgresql_where=text("status IN ('completed', 'completed_with_errors')")),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_ref: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    rows_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_accepted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    summary: Mapped[dict | None] = mapped_column(Json)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    rejections: Mapped[list["ImportRejection"]] = relationship(cascade="all, delete-orphan", passive_deletes=True)


class ImportRejection(Base):
    __tablename__ = "import_rejections"
    __table_args__ = (ForeignKeyConstraint(["owner_id", "job_id"], ["import_jobs.owner_id", "import_jobs.id"],
                                           ondelete="CASCADE", name="fk_import_rejections_owner_job"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    owner_id: Mapped[uuid.UUID] = _owner()
    job_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    raw_excerpt: Mapped[str | None] = mapped_column(String(500))


# --------------------------------------------------------------------------------------------- Project 1
class YoutubeVideo(Base):
    __tablename__ = "youtube_videos"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="uq_youtube_videos_owner_id_id"),
        UniqueConstraint("owner_id", "video_id", name="uq_youtube_videos_owner_id_video_id"),
        CheckConstraint("length(video_id) BETWEEN 1 AND 32", name="video_id_length"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    video_id: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(String(300))
    channel_id: Mapped[str | None] = mapped_column(String(64))
    channel_name: Mapped[str | None] = mapped_column(String(200))
    url: Mapped[str | None] = mapped_column(String(500))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()


class YoutubeComment(Base):
    __tablename__ = "youtube_comments"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "video_pk"], ["youtube_videos.owner_id", "youtube_videos.id"],
                             ondelete="CASCADE", name="fk_youtube_comments_owner_video"),
        UniqueConstraint("video_pk", "source_comment_id", name="uq_youtube_comments_video_source"),
        CheckConstraint(_in_list("sentiment", SENTIMENTS), name="sentiment_valid"),
        CheckConstraint("like_count >= 0 AND reply_count >= 0", name="counts_nonnegative"),
        CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)", name="confidence_range"),
        CheckConstraint("sentiment_score IS NULL OR (sentiment_score >= -1 AND sentiment_score <= 1)",
                        name="score_range"),
        Index("ix_youtube_comments_video_published", "video_pk", "published_at"),
        Index("ix_youtube_comments_video_sentiment", "video_pk", "sentiment"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    video_pk: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_comment_id: Mapped[str] = mapped_column(String(80), nullable=False)
    comment_text: Mapped[str] = mapped_column(Text, nullable=False)
    clean_text: Mapped[str | None] = mapped_column(Text)
    author_hash: Mapped[str | None] = mapped_column(String(64))
    like_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reply_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sentiment: Mapped[str] = mapped_column(String(10), nullable=False)
    sentiment_score: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[float | None] = mapped_column(Float)
    import_job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("import_jobs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _created()


class SentimentAnalysis(Base):
    __tablename__ = "sentiment_analyses"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "video_pk"], ["youtube_videos.owner_id", "youtube_videos.id"],
                             ondelete="CASCADE", name="fk_sentiment_analyses_owner_video"),
        CheckConstraint("positive_count + negative_count + neutral_count = total_comments", name="counts_sum"),
        CheckConstraint("total_comments >= 0", name="total_nonnegative"),
        Index("ix_sentiment_analyses_video_analyzed", "video_pk", "analyzed_at"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    video_pk: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    import_job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("import_jobs.id", ondelete="SET NULL"))
    total_comments: Mapped[int] = mapped_column(Integer, nullable=False)
    positive_count: Mapped[int] = mapped_column(Integer, nullable=False)
    negative_count: Mapped[int] = mapped_column(Integer, nullable=False)
    neutral_count: Mapped[int] = mapped_column(Integer, nullable=False)
    positive_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    negative_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    neutral_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    avg_sentiment_score: Mapped[float | None] = mapped_column(Float)
    avg_confidence: Mapped[float | None] = mapped_column(Float)
    method: Mapped[str] = mapped_column(String(200), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="comments")
    analyzed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_at: Mapped[datetime] = _created()


# --------------------------------------------------------------------------------------------- Project 2
class Dataset(Base):
    __tablename__ = "datasets"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="uq_datasets_owner_id_id"),
        UniqueConstraint("owner_id", "sha256", name="uq_datasets_owner_id_sha256"),
        CheckConstraint("record_count >= 0", name="records_nonnegative"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    storage_ref: Mapped[str] = mapped_column(String(500), nullable=False)
    format: Mapped[str] = mapped_column(String(16), nullable=False, default="csv")
    record_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    seed: Mapped[int | None] = mapped_column(Integer)
    meta: Mapped[dict | None] = mapped_column(Json)
    created_at: Mapped[datetime] = _created()


class Campaign(Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="uq_campaigns_owner_id_id"),
        UniqueConstraint("owner_id", "external_key", name="uq_campaigns_owner_id_external_key"),
        CheckConstraint(_in_list("status", CAMPAIGN_STATUSES), name="status_valid"),
        CheckConstraint("budget >= 0", name="budget_nonnegative"),
        CheckConstraint("end_date IS NULL OR start_date IS NULL OR end_date >= start_date", name="dates_ordered"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("datasets.id", ondelete="SET NULL"))
    external_key: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    platform: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    objective: Mapped[str] = mapped_column(String(60), nullable=False)
    target_audience: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="Active")
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    budget: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    budget_is_simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)


class Creative(Base):
    __tablename__ = "creatives"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "campaign_id"], ["campaigns.owner_id", "campaigns.id"], ondelete="CASCADE",
                             name="fk_creatives_owner_campaign"),
        UniqueConstraint("campaign_id", "headline", name="uq_creatives_campaign_headline"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    headline: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    call_to_action: Mapped[str] = mapped_column(String(60), nullable=False)
    media_ref: Mapped[str | None] = mapped_column(String(500))
    target_audience: Mapped[str | None] = mapped_column(String(120))
    platform: Mapped[str] = mapped_column(String(40), nullable=False)
    is_simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = _created()


class CampaignPerformance(Base):
    __tablename__ = "campaign_performance"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "campaign_id"], ["campaigns.owner_id", "campaigns.id"], ondelete="CASCADE",
                             name="fk_campaign_performance_owner_campaign"),
        UniqueConstraint("campaign_id", "period_date", name="uq_campaign_performance_campaign_period"),
        CheckConstraint("impressions >= 0 AND clicks >= 0 AND conversions >= 0", name="counts_nonnegative"),
        CheckConstraint("spend >= 0 AND revenue >= 0", name="amounts_nonnegative"),
        CheckConstraint("clicks <= impressions AND conversions <= clicks", name="funnel_order"),
        Index("ix_campaign_performance_campaign_period", "campaign_id", "period_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    owner_id: Mapped[uuid.UUID] = _owner()
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    period_date: Mapped[date] = mapped_column(Date, nullable=False)
    impressions: Mapped[int] = mapped_column(BigInteger, nullable=False)
    clicks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    conversions: Mapped[int] = mapped_column(BigInteger, nullable=False)
    spend: Mapped[Decimal] = mapped_column(Numeric(16, 2), nullable=False)
    revenue: Mapped[Decimal] = mapped_column(Numeric(16, 2), nullable=False)
    ctr: Mapped[float | None] = mapped_column(Float)
    cpc: Mapped[float | None] = mapped_column(Float)
    cpa: Mapped[float | None] = mapped_column(Float)
    cvr: Mapped[float | None] = mapped_column(Float)
    roas: Mapped[float | None] = mapped_column(Float)
    cpm: Mapped[float | None] = mapped_column(Float)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class OptimizationRun(Base):
    __tablename__ = "optimization_runs"
    __table_args__ = (
        UniqueConstraint("owner_id", "id", name="uq_optimization_runs_owner_id_id"),
        CheckConstraint("level IN ('platform', 'campaign')", name="level_valid"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("datasets.id", ondelete="SET NULL"))
    level: Mapped[str] = mapped_column(String(10), nullable=False)
    total_budget: Mapped[Decimal] = mapped_column(Numeric(16, 2), nullable=False)
    parameters: Mapped[dict] = mapped_column(Json, nullable=False)
    expected_revenue_current: Mapped[float] = mapped_column(Float, nullable=False)
    expected_revenue_optimized: Mapped[float] = mapped_column(Float, nullable=False)
    expected_roas_current: Mapped[float] = mapped_column(Float, nullable=False)
    expected_roas_optimized: Mapped[float] = mapped_column(Float, nullable=False)
    notes: Mapped[list | None] = mapped_column(Json)
    created_at: Mapped[datetime] = _created()

    items: Mapped[list["OptimizationItem"]] = relationship(cascade="all, delete-orphan", passive_deletes=True,
                                                           order_by="OptimizationItem.optimized_budget.desc()")


class OptimizationItem(Base):
    __tablename__ = "optimization_items"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "run_id"], ["optimization_runs.owner_id", "optimization_runs.id"],
                             ondelete="CASCADE", name="fk_optimization_items_owner_run"),
        CheckConstraint("original_budget >= 0 AND optimized_budget >= 0", name="budgets_nonnegative"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    owner_id: Mapped[uuid.UUID] = _owner()
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("campaigns.id", ondelete="SET NULL"))
    entity_key: Mapped[str] = mapped_column(String(80), nullable=False)
    platform: Mapped[str | None] = mapped_column(String(40))
    original_budget: Mapped[Decimal] = mapped_column(Numeric(16, 2), nullable=False)
    optimized_budget: Mapped[Decimal] = mapped_column(Numeric(16, 2), nullable=False)
    expected_revenue: Mapped[float | None] = mapped_column(Float)
    expected_roas: Mapped[float | None] = mapped_column(Float)
    action: Mapped[str | None] = mapped_column(String(12))
    reason: Mapped[str | None] = mapped_column(Text)


class BenchmarkResult(Base):
    __tablename__ = "benchmark_results"
    __table_args__ = (CheckConstraint("dataset_size >= 0", name="size_nonnegative"),)

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("datasets.id", ondelete="SET NULL"))
    dataset_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    framework: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    duration_seconds: Mapped[float | None] = mapped_column(Float)
    startup_seconds: Mapped[float | None] = mapped_column(Float)
    memory_mb: Mapped[float | None] = mapped_column(Float)
    throughput_rps: Mapped[float | None] = mapped_column(Float)
    trials: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict | None] = mapped_column(Json)
    benchmarked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                     nullable=False)


# --------------------------------------------------------------------------------------------- Project 1 + 2
class CampaignVideoMapping(Base):
    """An explicit, user-asserted link between an advertising campaign and a YouTube video."""

    __tablename__ = "campaign_video_mappings"
    __table_args__ = (
        ForeignKeyConstraint(["owner_id", "campaign_id"], ["campaigns.owner_id", "campaigns.id"], ondelete="CASCADE",
                             name="fk_campaign_video_mappings_owner_campaign"),
        ForeignKeyConstraint(["owner_id", "video_pk"], ["youtube_videos.owner_id", "youtube_videos.id"],
                             ondelete="CASCADE", name="fk_campaign_video_mappings_owner_video"),
        UniqueConstraint("campaign_id", "video_pk", name="uq_campaign_video_mappings_pair"),
    )

    id: Mapped[uuid.UUID] = _pk()
    owner_id: Mapped[uuid.UUID] = _owner()
    campaign_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    video_pk: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)
