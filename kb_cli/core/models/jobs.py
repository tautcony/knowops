"""ORM models for the persistent jobs queue database (jobs.sqlite / MySQL)."""

from __future__ import annotations

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class JobsBase(DeclarativeBase):
    """Declarative base for jobs database models."""


class ExtractionJob(JobsBase):
    __tablename__ = "extraction_jobs"
    __table_args__ = (
        Index("idx_jobs_status_avail", "status", "available_at", "submitted_at"),
    )

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(191), nullable=False)
    # Cross-DB unique guard for active jobs: doc_id when status in ('queued', 'running', 'pending_merge'), else NULL.
    active_doc_id: Mapped[str | None] = mapped_column(String(191), unique=True, nullable=True)
    base_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    base_fingerprint: Mapped[str] = mapped_column(String(128), nullable=False)
    profile_id: Mapped[str] = mapped_column(String(128), nullable=False)
    profile_version: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    phase: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")
    available_at: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    heartbeat_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    submitted_at: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    snapshot_dir: Mapped[str] = mapped_column(String(512), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(191), nullable=True)
    parent_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ref_doc_ids_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="submit", server_default="submit")
    candidate_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    model: Mapped[str | None] = mapped_column(String(191), nullable=True)
    usage_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class JobEvent(JobsBase):
    __tablename__ = "job_events"
    __table_args__ = (Index("idx_job_events_job", "job_id", "event_id"),)

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}", server_default="{}")
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class WorkerHeartbeat(JobsBase):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_heartbeat: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    active_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}", server_default="{}")


class IdempotencyKey(JobsBase):
    __tablename__ = "idempotency_keys"

    idempotency_key: Mapped[str] = mapped_column(String(191), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)


class SyncChunkJob(JobsBase):
    __tablename__ = "sync_chunk_jobs"
    __table_args__ = (Index("idx_sync_chunk_status", "status", "created_at"),)

    chunk_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    sync_job_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_id: Mapped[str | None] = mapped_column(String(191), nullable=True)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    source_keys_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", server_default="queued")
    worker_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    result_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}", server_default="{}")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String(64), nullable=True)


class SyncJob(JobsBase):
    __tablename__ = "sync_jobs"
    __table_args__ = (
        Index("idx_sync_jobs_source", "source_id", "created_at"),
        Index("idx_sync_jobs_status", "status", "created_at"),
    )

    job_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(191), nullable=False)
    full: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    current_stage: Mapped[str] = mapped_column(String(64), nullable=False, default="queued", server_default="queued")
    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    finished_at: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    events_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
