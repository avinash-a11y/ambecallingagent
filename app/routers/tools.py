"""In-call tools API -- the endpoints ElevenLabs' ARIA agent calls DURING a call (SOW sec. 4.1).

Auth: ``Authorization: Bearer <TOOLS_SHARED_SECRET>``.  ``call_id`` is injected by ElevenLabs from the
``call_id`` dynamic variable we pass at dial time, so the model never has to guess identifiers.
Each endpoint always answers 200 with {"status": ..., "message": ...} so the LLM can recover
gracefully instead of getting an HTTP error mid-sentence.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..db import SessionLocal, get_db
from ..models import Call
from ..security import tool_auth
from ..services import call_tools, notifications

router = APIRouter(prefix="/api/v1/tools", tags=["ElevenLabs in-call tools"], dependencies=[Depends(tool_auth)])


class ToolBase(BaseModel):
    call_id: str = Field(description="Injected from the {{call_id}} dynamic variable.")
    conversation_id: Optional[str] = Field(default=None, description="Injected from system__conversation_id (fallback lookup).")


TEST_CALL_PLACEHOLDER = "test-call"  # default value of the {{call_id}} variable when testing in the ElevenLabs dashboard


def _sandbox_call(db: Session, conversation_id: str) -> Call:
    """Dashboard 'Test AI agent' sessions don't go through the dialer, so no Call row exists.  Create an isolated
    test candidate + call (is_test, never counted toward limits) keyed by the conversation id, so every tool works."""
    import random
    from sqlalchemy import select
    from ..db import utcnow
    from ..models import Candidate, Recruiter
    rec = db.scalar(select(Recruiter).where(Recruiter.active.is_(True), Recruiter.accepts_bookings.is_(True)).order_by(Recruiter.created_at))
    if rec is None:
        rec = Recruiter(name="Test Recruiter", email="test.recruiter@ambe.test", calendar_email="test.recruiter@ambe.test",
                        timezone="America/New_York", working_hours={d: ["09:00", "17:00"] for d in ("mon", "tue", "wed", "thu", "fri")})
        db.add(rec)
        db.flush()
    phone = f"+1201555{random.randint(100, 199):04d}"
    cand = Candidate(first_name="Jane", last_name="Doe", phone=phone, email="jane.test@example.com", specialty="ICU RN", state="NJ",
                     recruiter_id=rec.id, consent=True, consent_at=utcnow(), consent_source="dashboard test call")
    db.add(cand)
    db.flush()
    c = Call(candidate_id=cand.id, recruiter_id=rec.id, to_number=phone, status="in_progress", is_test=True,
             counts_toward_limit=False, conversation_id=conversation_id, started_at=utcnow(), connected=True)
    db.add(c)
    db.commit()
    return c


def _call(db: Session, body: ToolBase) -> Optional[Call]:
    from sqlalchemy import select
    c = db.get(Call, body.call_id) if body.call_id else None
    if c is None and body.conversation_id:
        c = db.scalar(select(Call).where(Call.conversation_id == body.conversation_id))
    if c is None and body.call_id == TEST_CALL_PLACEHOLDER and body.conversation_id:
        c = _sandbox_call(db, body.conversation_id)
    return c


_UNKNOWN = {"status": "unknown_call", "message": "Internal problem identifying this call. Continue politely; offer a recruiter callback within one business day."}


def _flush_notifications() -> None:
    """Send queued SMS/e-mail right after the response (<1 min SLA); the sweeper job is the safety net."""
    with SessionLocal() as db:
        notifications.process_queue(db)
        db.commit()


class OpenOrdersIn(ToolBase):
    specialty: str = Field(description="Candidate's specialty, e.g. 'ICU', 'ER', 'OR', 'Med-Surg'.")
    states: Optional[list[str]] = Field(default=None, description="Candidate's preferred states as 2-letter codes, if known.")


@router.post("/get_open_orders", summary="Look up current open orders for a specialty/state")
def get_open_orders(body: OpenOrdersIn, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.get_open_orders(db, call, body.specialty, body.states)
    db.commit()
    return out


class CheckSlotsIn(ToolBase):
    preferred_date: Optional[str] = Field(default=None, description="YYYY-MM-DD in the candidate's time zone, if they asked for a day.")
    part_of_day: Optional[Literal["morning", "afternoon", "evening"]] = None
    after_iso: Optional[str] = Field(default=None, description="Only offer times after this ISO-8601 time.")


@router.post("/check_slots", summary="Offer two real recruiter slots (held for a few minutes)")
def check_slots(body: CheckSlotsIn, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.check_slots(db, call, preferred_date=body.preferred_date, part_of_day=body.part_of_day, after_iso=body.after_iso)
    db.commit()
    return out


class BookIn(ToolBase):
    slot_id: Optional[str] = Field(default=None, description="slot_id returned by check_slots (preferred).")
    start_iso: Optional[str] = Field(default=None, description="Fallback: ISO-8601 start time of the chosen slot.")
    email: Optional[str] = Field(default=None, description="Candidate e-mail confirmed on the call.")
    kind: Literal["discovery", "planning"] = "discovery"
    notes: Optional[dict[str, Any]] = Field(default=None, description="Optional extra notes for the recruiter.")


@router.post("/book_meeting", summary="Book the 20-minute recruiter call (Google Calendar + Meet)")
def book_meeting(body: BookIn, bg: BackgroundTasks, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out, meeting = call_tools.book(db, call, slot_id=body.slot_id, start_iso=body.start_iso, email=body.email, kind=body.kind, notes=body.notes)
    db.commit()
    if meeting:
        bg.add_task(_flush_notifications)
    return out


class LinkIn(ToolBase):
    channel: Literal["sms", "email", "both"] = "both"
    email: Optional[str] = None


@router.post("/send_booking_link", summary="Text/e-mail the Calendly booking link (no slot fits)")
def send_booking_link(body: LinkIn, bg: BackgroundTasks, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.send_booking_link(db, call, channel=body.channel, email=body.email)
    db.commit()
    bg.add_task(_flush_notifications)
    return out


class DNCIn(ToolBase):
    reason: str = Field(default="opt-out on call", description="Short reason, e.g. 'asked not to be called again'.")
    wrong_number: bool = False


@router.post("/mark_dnc", summary="Add the number to Do-Not-Call immediately (opt-out / wrong number)")
def mark_dnc(body: DNCIn, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return {"status": "unknown_call", "message": "Apologise, say you will make sure no one calls again, and end the call."}
    out = call_tools.mark_dnc(db, call, reason=body.reason, wrong_number=body.wrong_number)
    db.commit()
    return out


class CallbackIn(ToolBase):
    reason: Literal["bad_time", "human_now", "follow_up"]
    callback_time_iso: Optional[str] = Field(default=None, description="ISO-8601 time in the candidate's zone (required for bad_time).")
    best_number: Optional[str] = Field(default=None, description="Best number to reach them, if different.")
    note: Optional[str] = Field(default="", description="Anything the recruiter should know.")


@router.post("/request_callback", summary="Schedule an auto-redial, or escalate to a human recruiter")
def request_callback(body: CallbackIn, bg: BackgroundTasks, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.request_callback(db, call, reason=body.reason, callback_time_iso=body.callback_time_iso,
                                      best_number=body.best_number, note=body.note or "")
    db.commit()
    if out.get("status") == "escalated":
        bg.add_task(_flush_notifications)
    return out


class FollowUpIn(ToolBase):
    follow_up_type: Literal["sixty_day", "future_contact_ok", "contract_end", "new_order_alert", "perm_local_pipeline"]
    note: Optional[str] = ""
    contract_end_date: Optional[str] = Field(default=None, description="YYYY-MM-DD, required for contract_end.")
    specialty: Optional[str] = None


@router.post("/schedule_follow_up", summary="Queue a recruiter follow-up task (60-day, contract-end, new-order alert, ...)")
def schedule_follow_up(body: FollowUpIn, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.schedule_follow_up(db, call, follow_up_type=body.follow_up_type, note=body.note or "",
                                        contract_end_date=body.contract_end_date, specialty=body.specialty)
    db.commit()
    return out


class RecordIn(ToolBase):
    looking_for_role: Optional[bool] = None
    licensed: Optional[bool] = None
    licensed_states: Optional[list[str]] = None
    availability: Optional[str] = None
    best_time_to_connect: Optional[str] = None
    open_to_travel: Optional[bool] = None
    assignment_status: Optional[Literal["available", "on_assignment", "unknown"]] = None
    contract_end_date: Optional[str] = None
    top_states: Optional[list[str]] = None
    start_date: Optional[str] = None
    rate_ballpark: Optional[str] = Field(default=None, description="Candidate's stated weekly take-home (their words). Never quote one yourself.")
    shift: Optional[str] = None
    certifications: Optional[str] = None
    years_experience: Optional[int] = None
    specialty: Optional[str] = None
    email: Optional[str] = None
    concerns: Optional[str] = None
    scenario_flags: Optional[list[Literal[call_tools.SCENARIO_FLAGS]]] = None  # type: ignore[valid-type]
    question_count: Optional[int] = Field(default=None, description="Qualifying questions asked so far (max 5).")
    recording_consent: Optional[bool] = None


@router.post("/record_call_data", summary="Save what the candidate told us + scenario flags (call as you learn things)")
def record_call_data(body: RecordIn, db: Session = Depends(get_db)) -> dict:
    call = _call(db, body)
    if not call:
        return _UNKNOWN
    out = call_tools.record_call_data(db, call, body.model_dump(exclude={"call_id", "conversation_id"}))
    db.commit()
    return out
