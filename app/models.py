"""Database schema (PostgreSQL in production, SQLite for local/tests)."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON, Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, UTCDateTime, utcnow


def _id() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------- constants
ROLES = ("admin", "manager", "recruiter")

CAMPAIGN_STATUSES = ("draft", "active", "paused", "completed")
LEAD_STATUSES = ("queued", "dialing", "done", "blocked", "cancelled")
LEAD_SOURCES = ("callback", "hot_lead", "new_applicant", "reengagement", "manual")
LEAD_PRIORITY = {"callback": 0, "hot_lead": 1, "new_applicant": 2, "reengagement": 3, "manual": 3}

CALL_STATUSES = ("blocked", "dialing", "in_progress", "completed", "failed")
OUTCOMES = (
    "booked", "callback", "voicemail", "declined", "dnc", "no_answer", "wrong_number",
    "escalated", "incomplete", "blocked", "failed",
)
QUAL_TAGS = ("Hot Lead", "Qualified", "Needs Review", "Disqualified")
TASK_TYPES = (
    "callback", "urgent_callback", "follow_up_60d", "contract_end", "new_order_alert",
    "booking_link_followup", "future_contact", "perm_local_pipeline", "recruiter_review",
)


# -------------------------------------------------------------------- users
class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    password_hash: Mapped[str] = mapped_column(String(300))
    role: Mapped[str] = mapped_column(String(20), default="recruiter")
    recruiter_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recruiters.id"), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


class Recruiter(Base):
    __tablename__ = "recruiters"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(255), unique=True)
    calendar_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)  # Workspace mailbox
    phone: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    transfer_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # RC extension / DID
    jobdiva_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), default="America/New_York")
    # {"mon": ["09:00","17:00"], ...}  missing day = off
    working_hours: Mapped[dict] = mapped_column(JSON, default=dict)
    meeting_minutes: Mapped[int] = mapped_column(Integer, default=20)
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=10)
    min_notice_minutes: Mapped[int] = mapped_column(Integer, default=45)
    max_days_ahead: Mapped[int] = mapped_column(Integer, default=10)
    max_meetings_per_day: Mapped[int] = mapped_column(Integer, default=12)
    calendly_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    accepts_bookings: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# --------------------------------------------------------------- candidates
class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    jobdiva_candidate_id: Mapped[Optional[int]] = mapped_column(Integer, unique=True, index=True, nullable=True)
    first_name: Mapped[str] = mapped_column(String(100), default="")
    last_name: Mapped[str] = mapped_column(String(100), default="")
    phone: Mapped[str] = mapped_column(String(32), index=True)  # E.164
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    specialty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    years_experience: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    state: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    city: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    timezone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # explicit override
    recruiter_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recruiters.id"), nullable=True)
    lead_source: Mapped[str] = mapped_column(String(40), default="reengagement")
    lead_source_note: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)  # Scenario 09 wording

    # consent (TCPA) -- evidence kept in consent_* ; revoked_at set on opt-out
    consent: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    consent_source: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    consent_evidence: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    consent_revoked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    # captured on calls
    profile: Mapped[dict] = mapped_column(JSON, default=dict)  # licensed, open_to_travel, top_states, ...
    qualification_tag: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    last_outcome: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    last_called_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | archived
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    recruiter: Mapped[Optional[Recruiter]] = relationship()

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def has_valid_consent(self) -> bool:
        return bool(self.consent and self.consent_at and not self.consent_revoked_at)


# ---------------------------------------------------------------- campaigns
class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="draft")
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # where leads come from: manual | jobdiva_hotlist | jobdiva_search | jobdiva_new_applicants
    source_type: Mapped[str] = mapped_column(String(40), default="manual")
    source_params: Mapped[dict] = mapped_column(JSON, default=dict)
    filters: Mapped[dict] = mapped_column(JSON, default=dict)  # specialty/state/recruiter filters
    recruiter_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recruiters.id"), nullable=True)
    concurrency_limit: Mapped[int] = mapped_column(Integer, default=2)
    auto_refresh: Mapped[bool] = mapped_column(Boolean, default=False)  # re-pull source periodically
    last_refreshed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    recruiter: Mapped[Optional[Recruiter]] = relationship()


class CampaignLead(Base):
    """A queue entry: one candidate in one campaign (also used for callbacks)."""

    __tablename__ = "campaign_leads"
    __table_args__ = (Index("ix_cl_due", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    source: Mapped[str] = mapped_column(String(20), default="reengagement")
    priority: Mapped[int] = mapped_column(Integer, default=3)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    technical_failures: Mapped[int] = mapped_column(Integer, default=0)
    is_callback: Mapped[bool] = mapped_column(Boolean, default=False)  # candidate asked for this call
    callback_note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    last_block_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    last_block_detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    candidate: Mapped[Candidate] = relationship()
    campaign: Mapped[Campaign] = relationship()


# -------------------------------------------------------------------- calls
class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (Index("ix_calls_started", "started_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    campaign_id: Mapped[Optional[str]] = mapped_column(ForeignKey("campaigns.id"), nullable=True, index=True)
    campaign_lead_id: Mapped[Optional[str]] = mapped_column(ForeignKey("campaign_leads.id"), nullable=True)
    recruiter_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recruiters.id"), nullable=True, index=True)
    jobdiva_candidate_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    conversation_id: Mapped[Optional[str]] = mapped_column(String(100), unique=True, index=True, nullable=True)
    sip_call_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    to_number: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(20), default="dialing")
    outcome: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    block_code: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    block_detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    counts_toward_limit: Mapped[bool] = mapped_column(Boolean, default=True)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # played by the call simulator, nothing dialled

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    duration_secs: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    connected: Mapped[bool] = mapped_column(Boolean, default=False)  # a human spoke
    voicemail: Mapped[bool] = mapped_column(Boolean, default=False)

    # live capture (tools write here during the call; post-call webhook completes it)
    scenario_flags: Mapped[list] = mapped_column(JSON, default=list)
    captured: Mapped[dict] = mapped_column(JSON, default=dict)
    qualification_tag: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    dnc_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    callback_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    # post-call
    transcript: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    analysis: Mapped[dict] = mapped_column(JSON, default=dict)
    termination_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    recording_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    recording_consent: Mapped[bool] = mapped_column(Boolean, default=False)
    post_call_processed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    # JobDiva handoff
    jobdiva_sync_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|synced|failed|skipped
    jobdiva_synced_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    jobdiva_note_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    jobdiva_attempts: Mapped[int] = mapped_column(Integer, default=0)
    jobdiva_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    handoff: Mapped[dict] = mapped_column(JSON, default=dict)  # SOW section 8 package

    candidate: Mapped[Candidate] = relationship()
    campaign: Mapped[Optional[Campaign]] = relationship()
    recruiter: Mapped[Optional[Recruiter]] = relationship()
    meetings: Mapped[list["Meeting"]] = relationship(back_populates="call")


# ---------------------------------------------------------------- meetings
class Meeting(Base):
    """Recruiter discovery calls. Also doubles as slot hold (status=held)."""

    __tablename__ = "meetings"
    __table_args__ = (
        # No two ACTIVE meetings/holds for one recruiter may start at the same instant.
        Index(
            "uq_meeting_active_slot", "recruiter_id", "start_utc", unique=True,
            sqlite_where=text("status IN ('held','confirmed')"),
            postgresql_where=text("status IN ('held','confirmed')"),
        ),
        Index("ix_meeting_range", "recruiter_id", "start_utc", "end_utc"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    call_id: Mapped[Optional[str]] = mapped_column(ForeignKey("calls.id"), nullable=True, index=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    recruiter_id: Mapped[str] = mapped_column(ForeignKey("recruiters.id"))
    start_utc: Mapped[datetime] = mapped_column(UTCDateTime)
    end_utc: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(20), default="held")  # held|confirmed|cancelled|expired|failed
    hold_expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    calendar_event_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    ical_uid: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    meet_link: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    title: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="discovery")  # discovery | planning (Scenario 02)
    notes: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    call: Mapped[Optional[Call]] = relationship(back_populates="meetings")
    candidate: Mapped[Candidate] = relationship()
    recruiter: Mapped[Recruiter] = relationship()


# --------------------------------------------------------------- compliance
class DNCEntry(Base):
    __tablename__ = "dnc_entries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    phone: Mapped[str] = mapped_column(String(32), index=True)  # E.164
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    reason: Mapped[str] = mapped_column(String(300), default="")
    source: Mapped[str] = mapped_column(String(30), default="manual")  # call|sms_stop|wrong_number|manual|import
    call_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    added_by: Mapped[str] = mapped_column(String(255), default="system")
    added_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    removed_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    removed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    removal_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)


class DNCAudit(Base):
    """Immutable trail: who changed the DNC list, when, why (F13)."""

    __tablename__ = "dnc_audit"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    action: Mapped[str] = mapped_column(String(20))  # add | remove
    actor: Mapped[str] = mapped_column(String(255))
    reason: Mapped[str] = mapped_column(String(300), default="")
    source: Mapped[str] = mapped_column(String(30), default="manual")
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ConsentRecord(Base):
    __tablename__ = "consent_records"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="granted")  # granted | revoked
    source: Mapped[str] = mapped_column(String(200), default="")
    evidence: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    obtained_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    recorded_by: Mapped[str] = mapped_column(String(255), default="system")


# -------------------------------------------------------------- open orders
class OpenOrder(Base):
    __tablename__ = "open_orders"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    title: Mapped[str] = mapped_column(String(200))  # e.g. "ICU RN"
    specialty: Mapped[str] = mapped_column(String(100), index=True)
    state: Mapped[str] = mapped_column(String(2), index=True)
    city: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    start_date: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)  # free text e.g. "ASAP"
    contract_weeks: Mapped[int] = mapped_column(Integer, default=13)
    shift: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    credentials: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    rate_display: Mapped[str] = mapped_column(String(100), default="Recruiter to advise")
    jobdiva_job_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    updated_by: Mapped[str] = mapped_column(String(255), default="system")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


# ------------------------------------------------------------ follow-up work
class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("call_id", "type", name="uq_task_call_type"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    type: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(300))
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    candidate_id: Mapped[str] = mapped_column(ForeignKey("candidates.id"), index=True)
    call_id: Mapped[Optional[str]] = mapped_column(ForeignKey("calls.id"), nullable=True, index=True)
    recruiter_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recruiters.id"), nullable=True, index=True)
    due_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    priority: Mapped[str] = mapped_column(String(10), default="normal")  # normal | urgent
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | done | cancelled
    jobdiva_synced_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    jobdiva_ref: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    completed_by: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    candidate: Mapped[Candidate] = relationship()
    recruiter: Mapped[Optional[Recruiter]] = relationship()


# ----------------------------------------------------------- notifications
class MessageTemplate(Base):
    __tablename__ = "message_templates"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    channel: Mapped[str] = mapped_column(String(10))  # sms | email
    name: Mapped[str] = mapped_column(String(200), default="")
    subject: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    body: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(255), default="system")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    call_id: Mapped[Optional[str]] = mapped_column(ForeignKey("calls.id"), nullable=True, index=True)
    candidate_id: Mapped[Optional[str]] = mapped_column(ForeignKey("candidates.id"), nullable=True, index=True)
    channel: Mapped[str] = mapped_column(String(10))
    template_key: Mapped[str] = mapped_column(String(60))
    to_address: Mapped[str] = mapped_column(String(255))
    from_address: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    subject: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    body: Mapped[str] = mapped_column(Text)
    attachments: Mapped[list] = mapped_column(JSON, default=list)  # [{filename, mime, content_b64}]
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|sent|failed|skipped
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    provider_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)


# ------------------------------------------------------------------- admin
class AppSetting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_by: Mapped[str] = mapped_column(String(255), default="system")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    actor: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(80), index=True)
    entity: Mapped[str] = mapped_column(String(40), default="")
    entity_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class WebhookEvent(Base):
    """Raw inbound webhook log -> idempotency + replay/debug."""

    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("source", "dedupe_key", name="uq_webhook_dedupe"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    source: Mapped[str] = mapped_column(String(30))
    event_type: Mapped[str] = mapped_column(String(60))
    dedupe_key: Mapped[str] = mapped_column(String(200))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="received")  # received|processed|failed
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    processed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
