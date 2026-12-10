from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from orders_sender.models import Base, now


class SearchRun(Base):
    __tablename__ = "lead_runs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    slot: Mapped[int] = mapped_column(Integer, unique=True)
    criteria: Mapped[str] = mapped_column(Text)
    config: Mapped[dict] = mapped_column(JSON)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    reported: Mapped[bool] = mapped_column(Boolean, default=False)


class Candidate(Base):
    __tablename__ = "lead_candidates"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("lead_runs.id"), index=True)
    source_id: Mapped[str] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    result: Mapped[dict | None] = mapped_column(JSON)
    model_id: Mapped[str | None] = mapped_column(String(64))
    record_id: Mapped[str | None] = mapped_column(String(64), index=True)
    reply_available: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Job(Base):
    __tablename__ = "lead_jobs"
    __table_args__ = (UniqueConstraint("run_id", "task_key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("lead_runs.id"), index=True)
    task_key: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(20))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease: Mapped[str | None] = mapped_column(String(32))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    error_code: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RuntimeLock(Base):
    __tablename__ = "lead_runtime"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)


class LeadRecord(Base):
    __tablename__ = "lead_records"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    original_url: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str] = mapped_column(Text)
    contacts: Mapped[list] = mapped_column(JSON)
    first_published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    publication_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), default="tracked")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class LeadAlias(Base):
    __tablename__ = "lead_aliases"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record_id: Mapped[str] = mapped_column(ForeignKey("lead_records.id"), index=True)


class SourceRecord(Base):
    __tablename__ = "lead_sources"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    domain: Mapped[str] = mapped_column(String(253), index=True)
    status: Mapped[str] = mapped_column(String(20), default="candidate")
    access_method: Mapped[str] = mapped_column(String(30), default="unverified")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    observations: Mapped[int] = mapped_column(Integer, default=1)
    error_code: Mapped[str | None] = mapped_column(String(50))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SchedulerState(Base):
    __tablename__ = "lead_scheduler"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    next_due: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    queued_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_tick: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_worker: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
