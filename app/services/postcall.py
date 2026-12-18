"""Post-call processing (F11): ElevenLabs webhook -> outcome, tags, tasks, retries, JobDiva handoff."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..integrations.base import IntegrationError, log
from ..integrations.registry import get_registry
from ..models import Call, Candidate, Meeting, Recruiter, Task
from . import call_tools, dialer, notifications
from . import tz as tzs
from .dnc import add_dnc
from .settings import get_setting

# Compliance safety net: explicit opt-outs heard in the transcript even if ARIA forgot the tool call.
OPT_OUT_RE = re.compile(
    r"(do not|don't|dont|never) (call|contact|text|phone)( me)?( again| anymore)?|stop (calling|texting|contacting)|"
    r"take me off|remove (me|my number)|put me on (the|your) (do not call|dnc)|unsubscribe|"
    r"(no more|quit) (calls|calling|texts)", re.I)


def _bool(v: Any) -> Optional[bool]:
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("true", "yes", "y", "1"):
        return True
    if s in ("false", "no", "n", "0"):
        return False
    return None


def find_call(db: Session, data: dict) -> Optional[Call]:
    conv = data.get("conversation_id")
    call = db.scalar(select(Call).where(Call.conversation_id == conv)) if conv else None
    if call is None:
        dv = ((data.get("conversation_initiation_client_data") or {}).get("dynamic_variables") or {})
        cid = dv.get("call_id")
        if cid:
            call = db.get(Call, cid)
            if call and conv and not call.conversation_id:
                call.conversation_id = conv
    return call


def _user_turns(transcript: list[dict]) -> list[str]:
    return [t.get("message") or "" for t in transcript if t.get("role") == "user" and (t.get("message") or "").strip()]


def _tool_names(transcript: list[dict]) -> set[str]:
    names = set()
    for t in transcript:
        for tc in t.get("tool_calls") or []:
            n = tc.get("tool_name") or tc.get("name")
            if n:
                names.add(n)
    return names


def determine_outcome(call: Call, *, user_turns: int, duration: int, tools: set[str], meeting: Optional[Meeting]) -> str:
    cap = call.captured or {}
    if call.dnc_flag:
        return "wrong_number" if cap.get("wrong_number") else "dnc"
    if meeting is not None and meeting.status == "confirmed":
        return "booked"
    if call.escalated:
        return "escalated"
    if call.callback_at or cap.get("callback_requested"):
        return "callback"
    if call.voicemail:
        return "voicemail"
    if user_turns == 0 or duration < 6:
        return "no_answer"
    if "not_interested" in (call.scenario_flags or []):
        return "declined"
    return "incomplete"


def qualify(call: Call, cand: Candidate, outcome: str) -> Optional[str]:
    prof = cand.profile or {}
    flags = set(call.scenario_flags or [])
    if outcome in ("dnc", "wrong_number"):
        return "Disqualified"
    if outcome in ("voicemail", "no_answer", "blocked", "failed"):
        return None
    if _bool(prof.get("licensed")) is False or _bool(prof.get("open_to_travel")) is False:
        return "Disqualified"
    if outcome == "escalated" or flags & {"hot_lead", "human_now", "future_pipeline_hot"}:
        return "Hot Lead"
    if outcome == "booked":
        return "Hot Lead" if "enthusiastic" in flags else "Qualified"
    if _bool(prof.get("licensed")) and (_bool(prof.get("open_to_travel")) or _bool(prof.get("looking_for_role"))):
        return "Qualified"
    return "Needs Review"


def _merge_extracted(call: Call, cand: Candidate, results: dict) -> None:
    prof = dict(cand.profile or {})
    for key, item in (results or {}).items():
        val = item.get("value") if isinstance(item, dict) else item
        if val in (None, "", "null", "unknown", "N/A", "n/a"):
            continue
        if key in ("licensed", "open_to_travel"):
            val = _bool(val)
            if val is None:
                continue
        if key == "top_states" and isinstance(val, str):
            val = [s.strip().upper()[:2] for s in re.split(r"[,/;\s]+", val) if s.strip()][:3]
        if key == "scenario_flags":
            flags = val if isinstance(val, list) else re.split(r"[,;\s]+", str(val))
            call.scenario_flags = list(dict.fromkeys(list(call.scenario_flags or []) + [f for f in flags if f in call_tools.SCENARIO_FLAGS]))
            continue
        if key == "question_count":
            call.captured = {**(call.captured or {}), "question_count": val}
            continue
        if key == "email_confirmed":
            if not cand.email and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", str(val)):
                cand.email = str(val).lower()
            continue
        if key == "recording_consent":
            call.recording_consent = bool(_bool(val))
            continue
        if prof.get(key) in (None, "", []):  # real-time tool data wins; extraction fills gaps
            prof[key] = val
    cand.profile = prof


def process_post_call(db: Session, data: dict, *, force: bool = False) -> Optional[Call]:
    call = find_call(db, data)
    if call is None:
        log.warning("post-call webhook for unknown conversation %s", data.get("conversation_id"))
        return None
    if call.post_call_processed_at and not force:
        return call
    cand = db.get(Candidate, call.candidate_id)
    transcript = data.get("transcript") or []
    meta = data.get("metadata") or {}
    analysis = data.get("analysis") or {}
    duration = int(meta.get("call_duration_secs") or 0)
    user_msgs = _user_turns(transcript)
    tools = _tool_names(transcript)

    # ---- timing / transcript ---------------------------------------------------
    start_unix = meta.get("start_time_unix_secs")
    if start_unix:
        call.started_at = datetime.fromtimestamp(int(start_unix), tz=timezone.utc)
    call.duration_secs = duration
    call.ended_at = (call.started_at + timedelta(seconds=duration)) if call.started_at else utcnow()
    call.transcript = transcript
    call.summary = analysis.get("transcript_summary")
    call.analysis = {k: analysis.get(k) for k in ("call_successful", "evaluation_criteria_results", "data_collection_results")}
    call.termination_reason = (meta.get("termination_reason") or "")[:300] or call.termination_reason
    call.voicemail = call.voicemail or ("voicemail_detection" in tools)
    call.connected = bool(user_msgs) and not call.voicemail
    call.status = "completed"
    _merge_extracted(call, cand, analysis.get("data_collection_results") or {})

    # ---- compliance safety net: explicit opt-out heard but tool not called ----------
    if not call.dnc_flag and any(OPT_OUT_RE.search(m) for m in user_msgs):
        add_dnc(db, cand.phone, reason="Opt-out phrase detected in transcript (safety net)", source="call", actor="aria-safety-net", call_id=call.id)
        call.dnc_flag = True
        call.scenario_flags = list(dict.fromkeys(list(call.scenario_flags or []) + ["not_interested"]))
        call.captured = {**(call.captured or {}), "dnc_safety_net": True}

    meeting = db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "confirmed"))
    call.outcome = determine_outcome(call, user_turns=len(user_msgs), duration=duration, tools=tools, meeting=meeting)
    cand.last_outcome = call.outcome
    cand.last_called_at = call.started_at or cand.last_called_at
    if call.recording_consent and get_config().recording_enabled and get_setting(db, "recording_enabled"):
        call.recording_url = f"/api/v1/calls/{call.id}/audio"

    # ---- tasks (idempotent per call/type) -----------------------------------------
    rec = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    prof = cand.profile or {}
    if prof.get("contract_end_date") and call.outcome in ("booked", "callback", "incomplete", "declined"):
        call_tools.schedule_follow_up(db, call, follow_up_type="contract_end", contract_end_date=str(prof["contract_end_date"]))
    if (call.captured or {}).get("specialty_unmatched") and call.outcome not in ("dnc", "wrong_number"):
        call_tools.schedule_follow_up(db, call, follow_up_type="new_order_alert", specialty=cand.specialty)
    if call.escalated and rec:
        _alert_recruiter(db, call, cand, rec)

    # tags last: follow-up tasks may add flags (e.g. "future pipeline - hot")
    call.qualification_tag = qualify(call, cand, call.outcome)
    cand.qualification_tag = call.qualification_tag or cand.qualification_tag

    # ---- queue management (voicemail / no-answer retries) -------------------------
    requeue = None
    if call.outcome in ("voicemail", "no_answer"):
        week = utcnow() - timedelta(days=7)
        dialed = db.scalar(select(func.count()).select_from(Call).where(
            Call.to_number == call.to_number, Call.counts_toward_limit.is_(True), Call.block_code.is_(None),
            Call.status.in_(("dialing", "in_progress", "completed", "failed")), Call.created_at >= week)) or 0
        if dialed < int(get_setting(db, "max_calls_per_7d")):
            hrs = int(get_setting(db, "voicemail_retry_hours" if call.outcome == "voicemail" else "no_answer_retry_hours"))
            requeue = (call.ended_at or utcnow()) + timedelta(hours=hrs)
    dialer.finish_lead(db, call, requeue_at=requeue)

    # ---- handoff package + JobDiva ---------------------------------------------------
    call.handoff = build_handoff(db, call, cand, rec, meeting)
    call.post_call_processed_at = utcnow()
    call.jobdiva_sync_status = "pending" if call.outcome in ("booked", "callback", "voicemail", "declined", "dnc", "escalated", "incomplete", "wrong_number") else "skipped"
    db.flush()
    return call


def _alert_recruiter(db: Session, call: Call, cand: Candidate, rec: Recruiter) -> None:
    to = rec.calendar_email or rec.email
    if not to:
        return
    notifications.queue_internal_email(db, "email_hot_lead_alert", to, {
        "candidate_name": cand.full_name, "phone": (cand.profile or {}).get("best_number") or cand.phone,
        "best_time": (call.captured or {}).get("escalation_note") or "as soon as possible",
        "specialty": cand.specialty or "n/a", "states": ", ".join((cand.profile or {}).get("top_states") or []) or "n/a",
        "summary": call.summary or "see dashboard"}, call=call)


def build_handoff(db: Session, call: Call, cand: Candidate, rec: Optional[Recruiter], meeting: Optional[Meeting]) -> dict:
    """SOW section 8 'Data captured & JobDiva handoff' package."""
    p = cand.profile or {}
    tz = call_tools.cand_tz(cand)
    return {
        "candidate": {"name": cand.full_name, "phone": cand.phone, "email": cand.email, "jobdiva_candidate_id": cand.jobdiva_candidate_id},
        "specialty": cand.specialty, "years_experience": cand.years_experience or p.get("years_experience"),
        "assignment_status": p.get("assignment_status"), "contract_end_date": p.get("contract_end_date"),
        "top_states": p.get("top_states") or [], "target_start_date": p.get("start_date"),
        "weekly_rate_expectation": p.get("rate_ballpark"), "shift": p.get("shift"), "certifications": p.get("certifications"),
        "concerns": p.get("concerns"), "licensed": p.get("licensed"), "open_to_travel": p.get("open_to_travel"),
        "looking_for_role": p.get("looking_for_role"), "licensed_states": p.get("licensed_states") or [],
        "availability": p.get("availability"), "best_time_to_connect": p.get("best_time_to_connect"),
        "lead_source": cand.lead_source,
        "scenario_flags": list(call.scenario_flags or []), "qualification_tag": call.qualification_tag, "call_outcome": call.outcome,
        "meeting": ({"recruiter": rec.name if rec else None, "start_utc": meeting.start_utc.isoformat(),
                     "start_local": tzs.spoken_time(meeting.start_utc, tz), "meet_link": meeting.meet_link} if meeting else None),
        "callback_at": call.callback_at.isoformat() if call.callback_at else None,
        "summary": call.summary, "duration_secs": call.duration_secs,
        "transcript_url": f"{get_config().public_base_url}/calls/{call.id}", "call_id": call.id,
    }


def handoff_note(h: dict) -> str:
    c = h["candidate"]
    m = h.get("meeting")
    lines = [
        "ARIA AI CALL (Ambe Recruiter Intelligence Assistant)",
        f"Outcome: {(h.get('call_outcome') or '').upper()} | Tag: {h.get('qualification_tag') or '-'} | Flags: {', '.join(h['scenario_flags']) or '-'}",
    ]
    if m:
        lines.append(f"Meeting: {m['start_local']} with {m['recruiter']} | {m.get('meet_link') or ''}")
    if h.get("callback_at"):
        lines.append(f"Callback due: {h['callback_at']}")
    lines += [
        f"Candidate: {c['name']} | {c['phone']} | {c.get('email') or 'no email'}",
        f"Source: {h.get('lead_source') or '-'} | Looking for a role: {h.get('looking_for_role')}",
        f"Specialty: {h.get('specialty') or '-'} ({h.get('years_experience') or '?'} yrs) | Licensed: {h.get('licensed')}"
        f" ({', '.join(h.get('licensed_states') or []) or '-'}) | Open to travel: {h.get('open_to_travel')}",
        f"Available to start: {h.get('availability') or h.get('target_start_date') or '-'} | Best time to connect: {h.get('best_time_to_connect') or '-'}",
        f"Assignment: {h.get('assignment_status') or '-'}" + (f", ends {h['contract_end_date']}" if h.get("contract_end_date") else ""),
        f"Top states: {', '.join(h['top_states']) or '-'} | Target start: {h.get('target_start_date') or '-'}",
        f"Weekly rate (candidate-stated): {h.get('weekly_rate_expectation') or 'not discussed'}",
        f"Shift: {h.get('shift') or '-'} | Certifications: {h.get('certifications') or '-'}",
        f"Concerns / notable: {h.get('concerns') or '-'}",
        f"Summary: {h.get('summary') or '-'}",
        f"Duration: {h.get('duration_secs') or 0}s | Transcript: {h['transcript_url']}",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ JobDiva sync
def sync_to_jobdiva(db: Session, call: Call) -> bool:
    """Write note (+UDFs, hotlist, task-notes). Returns True when fully synced."""
    if call.jobdiva_sync_status in ("synced", "skipped"):
        return True
    cand = db.get(Candidate, call.candidate_id)
    if not cand.jobdiva_candidate_id:
        call.jobdiva_sync_status, call.jobdiva_error = "skipped", "Candidate has no JobDiva ID"
        return True
    jd = get_registry().jobdiva
    rec = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    call.jobdiva_attempts += 1
    try:
        if not call.jobdiva_note_id:
            call.jobdiva_note_id = jd.create_note(cand.jobdiva_candidate_id, handoff_note(call.handoff or build_handoff(db, call, cand, rec, None)),
                                                  recruiter_jobdiva_id=rec.jobdiva_user_id if rec else None)
            db.flush()
        jd.update_udfs(cand.jobdiva_candidate_id, {
            "aria_qualification_tag": call.qualification_tag or "", "aria_last_outcome": call.outcome or "",
            "aria_scenario_flags": ", ".join(call.scenario_flags or []),
            "aria_last_call": (call.ended_at or utcnow()).strftime("%m/%d/%Y")})
        if call.qualification_tag == "Hot Lead" and get_config().jobdiva_hot_leads_hotlist_id:
            jd.add_to_hotlist(get_config().jobdiva_hot_leads_hotlist_id, [cand.jobdiva_candidate_id])
        for t in db.scalars(select(Task).where(Task.call_id == call.id, Task.jobdiva_synced_at.is_(None), Task.status == "open")).all():
            ref = jd.create_note(cand.jobdiva_candidate_id,
                                 f"TASK ({t.priority.upper()}) due {t.due_at:%Y-%m-%d %H:%M} UTC: {t.title}\n{t.notes or ''}",
                                 recruiter_jobdiva_id=rec.jobdiva_user_id if rec else None, task=True)
            t.jobdiva_synced_at, t.jobdiva_ref = utcnow(), ref
        call.jobdiva_sync_status, call.jobdiva_synced_at, call.jobdiva_error = "synced", utcnow(), None
        return True
    except IntegrationError as e:
        call.jobdiva_error = str(e)[:500]
        if not e.retryable or call.jobdiva_attempts >= 8:
            call.jobdiva_sync_status = "failed"
        log.warning("JobDiva sync failed for call %s (attempt %s): %s", call.id, call.jobdiva_attempts, e)
        return False


def retry_pending_syncs(db: Session, limit: int = 25) -> int:
    rows = db.scalars(select(Call).where(Call.jobdiva_sync_status == "pending", Call.post_call_processed_at.is_not(None))
                      .order_by(Call.post_call_processed_at).limit(limit)).all()
    ok = 0
    for c in rows:
        ok += 1 if sync_to_jobdiva(db, c) else 0
        db.commit()
    return ok
