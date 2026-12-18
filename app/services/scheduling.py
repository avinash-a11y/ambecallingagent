"""Recruiter scheduling (F9): free/busy -> two offered slots -> hold -> atomic booking.

Double-booking protection (layered):
  1. recruiter row lock (SELECT ... FOR UPDATE on PostgreSQL) around every booking,
  2. overlap check (with buffer) against confirmed meetings + live holds in our DB,
  3. real Google Calendar free/busy re-checked immediately before the event is created,
  4. partial UNIQUE index on (recruiter_id, start_utc) for active rows (DB-level backstop).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import utcnow
from ..integrations.base import IntegrationError
from ..integrations.registry import get_registry
from ..models import Call, Candidate, Meeting, Recruiter
from . import tz as tzs
from .settings import get_setting

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT_HOURS = {d: ["09:00", "17:00"] for d in DAYS[:5]}
GRID_MINUTES = 30
CANDIDATE_EARLIEST, CANDIDATE_LATEST = time(8, 0), time(20, 0)  # never offer slots outside this (candidate local)
PART_OF_DAY = {"morning": (time(8, 0), time(12, 0)), "afternoon": (time(12, 0), time(17, 0)), "evening": (time(17, 0), time(20, 0))}
ACTIVE = ("held", "confirmed")


class SchedulingError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Slot:
    start: datetime
    end: datetime


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def recruiter_hours(r: Recruiter) -> dict:
    return r.working_hours or DEFAULT_HOURS


def expire_holds(db: Session, now: Optional[datetime] = None) -> int:
    now = now or utcnow()
    rows = db.scalars(select(Meeting).where(Meeting.status == "held", Meeting.hold_expires_at < now)).all()
    for m in rows:
        m.status = "expired"
    db.flush()
    return len(rows)


def _overlapping(db: Session, r: Recruiter, start: datetime, end: datetime, exclude_call_id: Optional[str] = None) -> list[Meeting]:
    buf = timedelta(minutes=r.buffer_minutes)
    q = select(Meeting).where(
        Meeting.recruiter_id == r.id, Meeting.status.in_(ACTIVE),
        Meeting.start_utc < end + buf, Meeting.end_utc > start - buf,
    )
    now = utcnow()
    rows = db.scalars(q).all()
    out = []
    for m in rows:
        if m.status == "held" and m.hold_expires_at and m.hold_expires_at < now:
            continue
        if exclude_call_id and m.status == "held" and m.call_id == exclude_call_id:
            continue
        out.append(m)
    return out


def _external_busy(r: Recruiter, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    try:
        return get_registry().calendar.free_busy(r.calendar_email or r.email, start, end)
    except IntegrationError as e:
        raise SchedulingError("calendar_unavailable", f"Cannot read {r.name}'s calendar: {e}") from e


def _within_hours(r: Recruiter, start_utc: datetime, end_utc: datetime) -> bool:
    rz = ZoneInfo(r.timezone)
    s, e = start_utc.astimezone(rz), end_utc.astimezone(rz)
    h = recruiter_hours(r).get(DAYS[s.weekday()])
    if not h or s.date() != e.date():
        return False
    return _hm(h[0]) <= s.time() and e.time() <= _hm(h[1])


def _day_count(db: Session, r: Recruiter, day: date) -> int:
    rz = ZoneInfo(r.timezone)
    lo = datetime.combine(day, time(0, 0), rz).astimezone(timezone.utc)
    hi = lo + timedelta(days=1)
    return db.scalar(select(func.count()).select_from(Meeting).where(
        Meeting.recruiter_id == r.id, Meeting.status == "confirmed", Meeting.start_utc >= lo, Meeting.start_utc < hi)) or 0


def find_slots(
    db: Session, r: Recruiter, *, candidate_tz: str, now: Optional[datetime] = None, after: Optional[datetime] = None,
    day: Optional[date] = None, part_of_day: Optional[str] = None, count: int = 2, exclude_call_id: Optional[str] = None,
    lookahead_days: Optional[int] = None,
) -> list[Slot]:
    now = now or utcnow()
    earliest = max(now + timedelta(minutes=r.min_notice_minutes), after or now)
    horizon = now + timedelta(days=lookahead_days or r.max_days_ahead)
    busy = [(s, e) for s, e in _external_busy(r, earliest - timedelta(hours=1), horizon + timedelta(days=1))]
    buf = timedelta(minutes=r.buffer_minutes)
    dur = timedelta(minutes=r.meeting_minutes)
    rz, cz = ZoneInfo(r.timezone), ZoneInfo(candidate_tz)
    pod = PART_OF_DAY.get(part_of_day or "")
    found: list[Slot] = []
    d = earliest.astimezone(rz).date()
    last_day = horizon.astimezone(rz).date()
    while d <= last_day and len(found) < 60:
        hours = recruiter_hours(r).get(DAYS[d.weekday()])
        if hours and _day_count(db, r, d) < r.max_meetings_per_day:
            cur = datetime.combine(d, _hm(hours[0]), rz)
            day_end = datetime.combine(d, _hm(hours[1]), rz)
            while cur + dur <= day_end:
                s = cur.astimezone(timezone.utc)
                e = s + dur
                cur += timedelta(minutes=GRID_MINUTES)
                if s < earliest or s > horizon:
                    continue
                cl = s.astimezone(cz)
                if not (CANDIDATE_EARLIEST <= cl.time() and (cl + dur).time() <= CANDIDATE_LATEST and cl.date() == (cl + dur).date()):
                    continue
                if day and cl.date() != day:
                    continue
                if pod and not (pod[0] <= cl.time() < pod[1]):
                    continue
                if any(bs < e + buf and be > s - buf for bs, be in busy):
                    continue
                if _overlapping(db, r, s, e, exclude_call_id):
                    continue
                found.append(Slot(s, e))
        d += timedelta(days=1)
    return _pick_diverse(found, count)


def _pick_diverse(slots: list[Slot], count: int) -> list[Slot]:
    """First slot + next one that is on another day or >= 2h later (better than back-to-back)."""
    if len(slots) <= count:
        return slots
    chosen = [slots[0]]
    for s in slots[1:]:
        if len(chosen) >= count:
            break
        if s.start - chosen[-1].start >= timedelta(hours=2) or s.start.date() != chosen[-1].start.date():
            chosen.append(s)
    for s in slots:  # fallback if diversity rule was too strict
        if len(chosen) >= count:
            break
        if s not in chosen:
            chosen.append(s)
    return sorted(chosen, key=lambda x: x.start)


def release_call_holds(db: Session, call_id: str, keep_start: Optional[datetime] = None) -> None:
    for m in db.scalars(select(Meeting).where(Meeting.call_id == call_id, Meeting.status == "held")).all():
        if keep_start and m.start_utc == keep_start:
            continue
        m.status = "expired"
    db.flush()


def offer_slots(db: Session, call: Call, r: Recruiter, candidate_tz: str, **kw) -> list[Meeting]:
    """Find slots and hold them for a few minutes so concurrent calls cannot offer the same time."""
    expire_holds(db)
    release_call_holds(db, call.id)
    hold_min = int(get_setting(db, "slot_hold_minutes"))
    slots = find_slots(db, r, candidate_tz=candidate_tz, exclude_call_id=call.id, **kw)
    holds: list[Meeting] = []
    for s in slots:
        m = Meeting(call_id=call.id, candidate_id=call.candidate_id, recruiter_id=r.id, start_utc=s.start, end_utc=s.end,
                    status="held", hold_expires_at=utcnow() + timedelta(minutes=hold_min))
        try:
            with db.begin_nested():
                db.add(m)
                db.flush()
            holds.append(m)
        except IntegrityError:
            continue  # someone grabbed it a millisecond ago
    return holds


def _meeting_text(c: Candidate, kind: str) -> tuple[str, str]:
    title = f"Ambe Healthcare Staffing — {'Contract Planning' if kind == 'planning' else 'Discovery'} Call with {c.full_name or c.first_name}"
    p = c.profile or {}
    lines = [
        "Booked by ARIA (Ambe AI recruiter assistant).",
        f"Candidate: {c.full_name} | {c.phone} | {c.email or 'no email'}",
        f"Specialty: {c.specialty or p.get('specialty') or 'n/a'}",
        f"Preferred states: {', '.join(p.get('top_states') or []) or 'n/a'}",
        f"Target start: {p.get('start_date') or 'n/a'}",
        f"Weekly rate range (candidate stated): {p.get('rate_ballpark') or 'not discussed'}",
        f"Assignment status: {p.get('assignment_status') or 'n/a'}"
        + (f" (ends {p['contract_end_date']})" if p.get("contract_end_date") else ""),
    ]
    return title, "\n".join(lines)


def book_meeting(
    db: Session, call: Call, r: Recruiter, start_utc: datetime, *, email: Optional[str] = None,
    kind: str = "discovery", notes: Optional[dict] = None, now: Optional[datetime] = None,
) -> Meeting:
    now = now or utcnow()
    c = db.get(Candidate, call.candidate_id)

    # idempotent: a retried tool call returns the meeting already booked on this call
    existing = db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "confirmed", Meeting.kind == kind))
    if existing:
        return existing

    if start_utc < now + timedelta(minutes=5):
        raise SchedulingError("slot_in_past", "That time is no longer available.")
    end_utc = start_utc + timedelta(minutes=r.meeting_minutes)
    if not _within_hours(r, start_utc, end_utc):
        raise SchedulingError("outside_hours", f"{r.name} is not available at that time.")

    # --- critical section -------------------------------------------------
    db.execute(select(Recruiter.id).where(Recruiter.id == r.id).with_for_update())
    if _overlapping(db, r, start_utc, end_utc, exclude_call_id=call.id):
        raise SchedulingError("slot_taken", "That slot was just taken.")
    if any(bs < end_utc and be > start_utc for bs, be in _external_busy(r, start_utc - timedelta(hours=1), end_utc + timedelta(hours=1))):
        raise SchedulingError("slot_taken", "That slot is no longer free on the recruiter's calendar.")
    if _day_count(db, r, start_utc.astimezone(ZoneInfo(r.timezone)).date()) >= r.max_meetings_per_day:
        raise SchedulingError("day_full", "That day is fully booked.")

    meeting = db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "held", Meeting.start_utc == start_utc))
    if meeting is None:
        meeting = Meeting(call_id=call.id, candidate_id=c.id, recruiter_id=r.id, start_utc=start_utc, end_utc=end_utc)
        db.add(meeting)
    meeting.status, meeting.hold_expires_at, meeting.kind = "confirmed", None, kind
    try:
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise SchedulingError("slot_taken", "That slot was just taken.") from e
    release_call_holds(db, call.id, keep_start=start_utc)

    if email and email != c.email:
        c.email = email
    title, desc = _meeting_text(c, kind)
    if notes:
        desc += "\n" + "\n".join(f"{k}: {v}" for k, v in notes.items())
    meeting.title, meeting.notes = title, notes or {}
    try:
        ev = get_registry().calendar.create_event(
            r.calendar_email or r.email, summary=title, description=desc, start=start_utc, end=end_utc,
            attendees=[x for x in (c.email, r.calendar_email or r.email) if x], request_id=meeting.id,
        )
    except IntegrationError as e:
        meeting.status = "failed"
        db.flush()
        raise SchedulingError("calendar_unavailable", f"Could not create the calendar event: {e}") from e
    meeting.calendar_event_id, meeting.meet_link, meeting.ical_uid = ev.event_id, ev.meet_link, ev.ical_uid
    db.flush()
    return meeting


def cancel_meeting(db: Session, meeting: Meeting) -> None:
    if meeting.calendar_event_id and meeting.status == "confirmed":
        r = db.get(Recruiter, meeting.recruiter_id)
        try:
            get_registry().calendar.cancel_event(r.calendar_email or r.email, meeting.calendar_event_id)
        except IntegrationError:
            pass  # still cancel locally; recruiter can delete the stale event manually
    meeting.status = "cancelled"
    db.flush()


def pick_recruiter(db: Session, candidate: Candidate, campaign_recruiter_id: Optional[str] = None) -> Optional[Recruiter]:
    """Candidate's own recruiter -> campaign recruiter -> least-loaded active recruiter."""
    for rid in (candidate.recruiter_id, campaign_recruiter_id):
        if rid:
            r = db.get(Recruiter, rid)
            if r and r.active and r.accepts_bookings:
                return r
    recs = [r for r in db.scalars(select(Recruiter).where(Recruiter.active.is_(True), Recruiter.accepts_bookings.is_(True))).all()
            if not (r.email or "").lower().endswith("@ambe.test")]  # the dashboard-test sandbox recruiter never gets real candidates
    if not recs:
        return None
    now = utcnow()
    load = dict(db.execute(
        select(Meeting.recruiter_id, func.count()).where(
            Meeting.status == "confirmed", Meeting.start_utc >= now, Meeting.start_utc < now + timedelta(days=7)
        ).group_by(Meeting.recruiter_id)).all())
    return min(recs, key=lambda x: (load.get(x.id, 0), x.name))
