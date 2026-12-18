"""Business logic behind the in-call tools ARIA invokes (SOW sec. 4.1 "In-call actions").

Every function returns a small JSON-able dict shaped for an LLM: ``status`` + a ``message`` telling
ARIA what to say/do next, plus data. ARIA is NEVER given a dollar rate (Manual sec. 9).
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..integrations.registry import get_registry
from ..models import Call, Candidate, Meeting, OpenOrder, Recruiter, Task
from . import dialer, notifications, scheduling
from . import tz as tzs
from .dnc import add_dnc
from .settings import get_setting

SCENARIO_FLAGS = (
    "hot_lead", "enthusiastic", "future_pipeline_hot", "on_assignment", "taking_a_break", "not_interested",
    "rate_concern", "bad_time", "human_now", "who_is_ambe", "comparison_shopper", "specialty_not_in_orders",
    "licensing_question", "benefits_question", "no_slot_fit", "past_bad_experience", "wrong_number", "future_contact_ok",
)

ALIASES = {  # spoken -> canonical order specialty keyword
    "er": "er", "ed": "er", "emergency": "er", "emergency room": "er", "emergency department": "er", "trauma": "er",
    "or": "or", "operating room": "or", "surgical": "or", "surgical tech": "or", "surg tech": "or", "scrub": "or", "periop": "or",
    "icu": "icu", "intensive care": "icu", "critical care": "icu", "ccu": "icu",
    "med surg": "med-surg", "medsurg": "med-surg", "med-surg": "med-surg", "medical surgical": "med-surg",
    "tele": "telemetry", "telemetry": "telemetry", "step down": "telemetry", "pcu": "telemetry",
    "peds": "pediatrics", "pediatric": "pediatrics", "pediatrics": "pediatrics",
    "onc": "oncology", "oncology": "oncology", "cancer": "oncology",
    "nicu": "nicu", "neonatal": "nicu",
}


def _norm(s: str) -> str:
    s = re.sub(r"\b(rn|lpn|lvn|registered nurse|nurse|travel|tech|technologist)\b", " ", (s or "").lower().replace("/", " "))
    s = re.sub(r"[^a-z\- ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def canon_specialty(s: str) -> str:
    n = _norm(s)
    return ALIASES.get(n, n)


def _event(call: Call, name: str, **data) -> None:
    ev = list((call.captured or {}).get("tool_events", []))
    ev.append({"tool": name, "at": utcnow().isoformat(), **{k: v for k, v in data.items() if v is not None}})
    call.captured = {**(call.captured or {}), "tool_events": ev[-40:]}


def _cap(call: Call, **kv) -> None:
    call.captured = {**(call.captured or {}), **kv}


def _flag(call: Call, *flags: str) -> None:
    cur = list(call.scenario_flags or [])
    for f in flags:
        if f in SCENARIO_FLAGS and f not in cur:
            cur.append(f)
    call.scenario_flags = cur


def cand_tz(c: Candidate) -> str:
    return tzs.candidate_timezones(c.phone, c.state, c.timezone)[0]


def parse_when(value: Optional[str], tz: str) -> Optional[datetime]:
    """ISO-8601 (with/without offset). Naive values are interpreted in the candidate's zone."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc)


# ------------------------------------------------------------------ open orders
def get_open_orders(db: Session, call: Call, specialty: str, states: Optional[list[str]] = None) -> dict:
    want = canon_specialty(specialty)
    states = [s.strip().upper()[:2] for s in (states or []) if s and s.strip()]
    orders = db.scalars(select(OpenOrder).where(OpenOrder.active.is_(True))).all()

    want_tokens = set(want.split())

    def matches(o: OpenOrder) -> bool:
        # whole-word match only: "ICU" must never match "NICU"
        for k in {canon_specialty(o.specialty), canon_specialty(o.title)}:
            kt = set(k.split())
            if want and kt and (want == k or want_tokens <= kt or kt <= want_tokens):
                return True
        return False

    spec = [o for o in orders if matches(o)]
    in_state = [o for o in spec if o.state in states] if states else spec
    ranked = in_state or []
    result = [{
        "title": o.title, "state": o.state, "city": o.city, "start": o.start_date or "ASAP",
        "contract_weeks": o.contract_weeks, "shift": o.shift, "credentials": o.credentials,
        "pay": o.rate_display,  # always "Recruiter to advise"
    } for o in ranked[:2]]
    _event(call, "get_open_orders", specialty=specialty, states=states, matched=len(result))
    if result:
        _cap(call, matched_orders=[f"{r['title']} ({r['state']})" for r in result])
        return {"status": "match", "orders": result,
                "message": "Mention at most these 1-2 roles by title and state only. Do NOT mention pay or any role not listed."}
    other_states = sorted({o.state for o in spec})
    _flag(call, "specialty_not_in_orders") if not spec else None
    if spec and states:
        return {"status": "no_match_in_state", "available_states_for_specialty": other_states,
                "message": f"No {specialty} openings in the candidate's states right now, but there are openings in "
                           f"{', '.join(other_states)}. Offer those or a recruiter alert; never invent roles or quote pay."}
    _cap(call, specialty_unmatched=True)
    return {"status": "no_match", "currently_open_specialties": sorted({o.title for o in orders}),
            "message": "We have no current order for that specialty. Say new orders arrive regularly and offer a recruiter alert "
                       "(call schedule_follow_up with follow_up_type=new_order_alert). Never invent roles."}


# --------------------------------------------------------------------- slots
def _recruiter_for(db: Session, call: Call) -> Optional[Recruiter]:
    r = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    if r is None:
        r = scheduling.pick_recruiter(db, db.get(Candidate, call.candidate_id))
        if r:
            call.recruiter_id = r.id
    return r


def _speak(m: Meeting, tz: str) -> dict:
    return {"slot_id": m.id, "start_iso": m.start_utc.astimezone(ZoneInfo(tz)).isoformat(), "spoken": tzs.spoken_time(m.start_utc, tz)}


def check_slots(db: Session, call: Call, *, preferred_date: Optional[str] = None, part_of_day: Optional[str] = None,
                after_iso: Optional[str] = None) -> dict:
    c = db.get(Candidate, call.candidate_id)
    r = _recruiter_for(db, call)
    if r is None:
        _flag(call, "no_slot_fit")
        return {"status": "no_recruiter", "message": "No recruiter calendar is available. Offer to send a booking link (send_booking_link)."}
    tz = cand_tz(c)
    day = None
    if preferred_date:
        try:
            day = date.fromisoformat(preferred_date[:10])
        except ValueError:
            day = None
    try:
        holds = scheduling.offer_slots(
            db, call, r, tz, day=day, part_of_day=(part_of_day or "").lower() or None,
            after=parse_when(after_iso, tz), count=2)
    except scheduling.SchedulingError as e:
        _event(call, "check_slots", error=e.code)
        _flag(call, "no_slot_fit")
        return {"status": "calendar_unavailable", "message": "I can't see the calendar right now. Apologise, and offer to text/email a booking link (send_booking_link)."}
    _event(call, "check_slots", offered=len(holds), day=preferred_date, part_of_day=part_of_day)
    if not holds:
        _flag(call, "no_slot_fit")
        return {"status": "no_slots", "recruiter_name": r.name,
                "message": "No suitable times. Ask if another day/time works (call check_slots again with preferred_date / part_of_day) "
                           "or offer to text/email a booking link (send_booking_link)."}
    slots = [_speak(m, tz) for m in holds]
    return {"status": "ok", "recruiter_name": r.name, "candidate_timezone": tz, "slots": slots,
            "message": f"Offer these slot(s) conversationally: " + " or ".join(s["spoken"] for s in slots)
                       + ". When the candidate chooses, call book_meeting with that slot_id."}


def book(db: Session, call: Call, *, slot_id: Optional[str], start_iso: Optional[str], email: Optional[str],
         kind: str = "discovery", notes: Optional[dict] = None) -> tuple[dict, Optional[Meeting]]:
    c = db.get(Candidate, call.candidate_id)
    r = _recruiter_for(db, call)
    tz = cand_tz(c)
    if r is None:
        return {"status": "no_recruiter", "message": "No recruiter available; offer a booking link."}, None
    start: Optional[datetime] = None
    if slot_id:
        h = db.get(Meeting, slot_id)
        if h and h.call_id == call.id:
            start = h.start_utc
    if start is None:
        start = parse_when(start_iso, tz)
    if start is None:
        return {"status": "invalid_slot", "message": "I couldn't identify that slot. Call check_slots again and use a slot_id."}, None
    email = (email or c.email or "").strip().lower() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return {"status": "invalid_email", "message": "That e-mail looks invalid. Ask the candidate to spell it again, then retry."}, None
    if not email:
        return {"status": "need_email", "message": "Ask for the best e-mail for the calendar invite, read it back, then call book_meeting again."}, None
    try:
        m = scheduling.book_meeting(db, call, r, start, email=email, kind=kind if kind in ("discovery", "planning") else "discovery", notes=notes)
    except scheduling.SchedulingError as e:
        _event(call, "book_meeting", error=e.code)
        alt = check_slots(db, call)
        return {"status": e.code, "message": f"{e.message} Apologise briefly and offer the new options.", "alternatives": alt.get("slots", [])}, None
    _cap(call, booked_meeting_id=m.id, booked_at=utcnow().isoformat())
    _event(call, "book_meeting", meeting_id=m.id, start=m.start_utc.isoformat())
    notifications.queue_booking_confirmation(db, call, m)
    spoken = tzs.spoken_time(m.start_utc, tz)
    return {"status": "booked", "meeting_id": m.id, "recruiter_name": r.name, "when": spoken, "email": email,
            "message": f"Booked with {r.name} for {spoken}. Read back date, time and e-mail ({email}); say a calendar invite and a text are on the way. "
                       "Do not read the meeting link aloud."}, m


# ------------------------------------------------------------- booking link
def send_booking_link(db: Session, call: Call, *, channel: str = "both", email: Optional[str] = None) -> dict:
    c = db.get(Candidate, call.candidate_id)
    r = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    if email and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        c.email = email.strip().lower()
    link = get_registry().calendly.link(name=c.full_name, email=c.email or "", override_url=r.calendly_url if r else None)
    if not link:
        _event(call, "send_booking_link", error="no_link_configured")
        return {"status": "unavailable", "message": "No booking link is configured. Promise a recruiter callback within one business day (request_callback reason=follow_up)."}
    channel = channel if channel in ("sms", "email", "both") else "both"
    if channel in ("email", "both") and not c.email:
        channel = "sms"
    notifications.queue_booking_link(db, call, link, channel)
    _flag(call, "no_slot_fit")
    due = utcnow() + timedelta(hours=24)
    _task(db, call, "booking_link_followup", f"Follow up: {c.full_name} was sent the booking link", due, r,
          notes="No recruiter slot suited the candidate; booking link sent. Follow up within 24h (Scenario 14).")
    _event(call, "send_booking_link", channel=channel)
    where = {"sms": "by text", "email": f"to {c.email}", "both": f"by text and to {c.email}"}[channel]
    return {"status": "sent", "channel": channel,
            "message": f"The booking link is on its way {where}. Say a recruiter will also follow up within 24 hours."}


# ---------------------------------------------------------------------- DNC
def mark_dnc(db: Session, call: Call, *, reason: str, wrong_number: bool = False) -> dict:
    c = db.get(Candidate, call.candidate_id)
    add_dnc(db, c.phone, reason=reason or ("wrong number" if wrong_number else "opt-out on call"),
            source="wrong_number" if wrong_number else "call", actor="aria", call_id=call.id)
    call.dnc_flag = True
    _flag(call, "wrong_number" if wrong_number else "not_interested")
    _cap(call, dnc_reason=reason, wrong_number=wrong_number)
    _event(call, "mark_dnc", wrong_number=wrong_number)
    return {"status": "dnc_recorded",
            "message": "Wrong number noted. Apologise and end the call." if wrong_number else
                       "Opt-out recorded; they will not be called again. Thank them politely and end the call now (end_call)."}


# ----------------------------------------------------------------- callbacks
def _task(db: Session, call: Call, type_: str, title: str, due: datetime, rec: Optional[Recruiter], *, notes: str = "",
          priority: str = "normal") -> Task:
    t = db.scalar(select(Task).where(Task.call_id == call.id, Task.type == type_))
    if t is None:
        t = Task(call_id=call.id, candidate_id=call.candidate_id, type=type_, title=title[:300], due_at=due,
                 recruiter_id=rec.id if rec else None, notes=notes, priority=priority)
        db.add(t)
    else:
        t.due_at, t.title, t.notes, t.priority = due, title[:300], notes or t.notes, priority
    db.flush()
    return t


def _next_business_open(now: datetime, tz: str) -> datetime:
    local = now.astimezone(ZoneInfo(tz))
    nxt = local.replace(hour=9, minute=0, second=0, microsecond=0)
    if local.weekday() < 5 and 9 <= local.hour < 17:
        return now
    if local >= nxt or local.weekday() >= 5:
        nxt += timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.astimezone(timezone.utc)


def request_callback(db: Session, call: Call, *, reason: str, callback_time_iso: Optional[str] = None,
                     best_number: Optional[str] = None, note: str = "", urgent: bool = False) -> dict:
    c = db.get(Candidate, call.candidate_id)
    r = _recruiter_for(db, call)
    tz = cand_tz(c)
    now = utcnow()
    if best_number:
        n = tzs.normalize_phone(best_number)
        if n:
            c.profile = {**(c.profile or {}), "best_number": n}
    reason = reason if reason in ("bad_time", "human_now", "follow_up") else "follow_up"

    if reason == "human_now" or urgent:
        call.escalated = True
        _flag(call, "hot_lead", "human_now")
        due = _next_business_open(now, get_config().default_timezone)
        _task(db, call, "urgent_callback", f"HOT LEAD — urgent recruiter callback: {c.full_name}", due, r, priority="urgent",
              notes=f"Candidate asked for a human. Best number: {(c.profile or {}).get('best_number') or c.phone}. "
                    f"Best time: {note or callback_time_iso or 'ASAP'}. Promised callback within one business day.")
        call.callback_at = due
        _cap(call, escalation=True, escalation_note=note)
        when_phrase = "within one business day" if now.astimezone(ZoneInfo(tz)).weekday() < 5 else "on the next business day"
        notifications.queue_callback_confirmation(db, call, when_phrase)
        _event(call, "request_callback", reason="human_now")
        transfer_ok = bool(get_setting(db, "live_transfer_enabled") and r and r.transfer_number and dialer._in_transfer_hours(db))
        return {"status": "escalated", "live_transfer_available": transfer_ok,
                "message": "Confirm the best number and time, promise a recruiter will call within one business day, "
                           "then thank them. A confirmation text has been queued."}

    when = parse_when(callback_time_iso, tz)
    if reason == "bad_time" and when is None:
        return {"status": "need_time", "message": "Ask what day and time would be better for a 2-minute call, then call request_callback again with callback_time_iso."}
    when = when or (now + timedelta(days=1))
    if when < now + timedelta(minutes=10):
        when = now + timedelta(minutes=10)
    if when > now + timedelta(days=21):
        return {"status": "too_far", "message": "Callbacks can be scheduled up to 3 weeks out. Suggest an earlier time or promise a recruiter follow-up."}
    # never schedule outside the calling window: nudge to the next open window
    zones = tzs.candidate_timezones(c.phone, c.state, c.timezone)
    st, en = tzs.window_for(c.state, get_setting(db, "calling_window_start"), get_setting(db, "calling_window_end"),
                            get_setting(db, "state_call_windows"))
    if not tzs.in_window(when, zones, st, en):
        when = tzs.next_window_open(when, zones, st, en)
    # callbacks always go through the SYSTEM campaign so pausing a list campaign never loses a promised callback
    dialer.enqueue(db, dialer.get_system_campaign(db), c, source="callback", at=when, is_callback=True,
                   note=note or "Candidate requested a callback")
    call.callback_at = when
    _flag(call, "bad_time") if reason == "bad_time" else None
    _task(db, call, "callback", f"Callback: {c.full_name} at {tzs.spoken_time(when, tz)}", when, r,
          notes=note or "Candidate asked to be called back (ARIA will redial automatically).")
    _cap(call, callback_requested=True)
    _event(call, "request_callback", reason=reason, at=when.isoformat())
    return {"status": "scheduled", "callback_at": when.astimezone(ZoneInfo(tz)).isoformat(), "spoken": tzs.spoken_time(when, tz),
            "message": f"Confirm you'll call back {tzs.spoken_time(when, tz)}. Apologise for the timing, thank them, and end the call."}


# ----------------------------------------------------------------- follow-ups
def schedule_follow_up(db: Session, call: Call, *, follow_up_type: str, note: str = "",
                       contract_end_date: Optional[str] = None, specialty: Optional[str] = None) -> dict:
    c = db.get(Candidate, call.candidate_id)
    r = _recruiter_for(db, call)
    now = utcnow()
    t = follow_up_type
    if t == "contract_end":
        try:
            end = date.fromisoformat((contract_end_date or "")[:10])
        except ValueError:
            return {"status": "need_date", "message": "Ask the exact contract end date and call again with contract_end_date (YYYY-MM-DD)."}
        due = datetime.combine(end - timedelta(days=28), datetime.min.time(), tzinfo=timezone.utc).replace(hour=14)
        if due < now:
            due = now + timedelta(days=1)
        c.profile = {**(c.profile or {}), "contract_end_date": end.isoformat(), "assignment_status": "on_assignment"}
        _flag(call, "on_assignment", "future_pipeline_hot")
        task_type, title = "contract_end", f"Contract-end follow-up: {c.full_name} (ends {end:%b %d})"
    elif t == "sixty_day":
        due, task_type, title = now + timedelta(days=60), "follow_up_60d", f"60-day follow-up: {c.full_name} (taking a break)"
        _flag(call, "taking_a_break")
    elif t == "new_order_alert":
        due, task_type = now + timedelta(days=7), "new_order_alert"
        title = f"New-order alert: tell {c.full_name} when a {specialty or c.specialty or 'matching'} order arrives"
        _flag(call, "specialty_not_in_orders")
    elif t == "perm_local_pipeline":
        due, task_type, title = now + timedelta(days=7), "perm_local_pipeline", f"Move {c.full_name} to perm/local pipeline"
        c.profile = {**(c.profile or {}), "open_to_travel": False}
    else:  # future_contact_ok
        due, task_type, title = now + timedelta(days=60), "future_contact", f"Future contact OK: {c.full_name}"
        _flag(call, "future_contact_ok")
    _task(db, call, task_type, title, due, r, notes=note)
    _event(call, "schedule_follow_up", type=t, due=due.isoformat())
    return {"status": "scheduled", "type": t,
            "message": "Follow-up logged. Continue the conversation (or close politely) - do not mention internal task details."}


# ------------------------------------------------------------------- capture
def record_call_data(db: Session, call: Call, data: dict[str, Any]) -> dict:
    c = db.get(Candidate, call.candidate_id)
    prof = dict(c.profile or {})
    keys = ("looking_for_role", "licensed", "open_to_travel", "assignment_status", "contract_end_date", "start_date", "availability",
            "best_time_to_connect", "rate_ballpark", "shift", "certifications", "concerns", "years_experience")
    got = {}
    for k in keys:
        v = data.get(k)
        if v not in (None, "", []):
            prof[k] = v
            got[k] = v
    if data.get("top_states"):
        states = [s.strip().upper()[:2] for s in (data["top_states"] if isinstance(data["top_states"], list) else str(data["top_states"]).split(",")) if s.strip()]
        prof["top_states"] = states[:3]
        got["top_states"] = prof["top_states"]
    if data.get("licensed_states"):
        ls = data["licensed_states"] if isinstance(data["licensed_states"], list) else str(data["licensed_states"]).split(",")
        prof["licensed_states"] = [s.strip().upper()[:2] for s in ls if s.strip()][:10]
        got["licensed_states"] = prof["licensed_states"]
    if data.get("specialty"):
        c.specialty = str(data["specialty"])[:100]
        got["specialty"] = c.specialty
    if data.get("email") and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", str(data["email"]).strip()):
        c.email = str(data["email"]).strip().lower()
        got["email"] = c.email
    if isinstance(data.get("years_experience"), (int, float)):
        c.years_experience = int(data["years_experience"])
    c.profile = prof
    _flag(call, *[f for f in (data.get("scenario_flags") or []) if isinstance(f, str)])
    if data.get("question_count") is not None:
        _cap(call, question_count=data["question_count"])
    if data.get("recording_consent") is not None:
        call.recording_consent = bool(data["recording_consent"])
    _cap(call, **{f"q_{k}": v for k, v in got.items()})
    _event(call, "record_call_data", fields=list(got))
    return {"status": "saved", "saved": list(got), "message": "Saved. Continue naturally; do not announce that you saved anything."}
