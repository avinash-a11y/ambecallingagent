"""Admin-dashboard read APIs: call log, KPIs, queue, meetings, tasks, notifications, audit, status (F13)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import get_db, utcnow
from ..integrations.base import IntegrationError
from ..integrations.registry import get_registry
from ..models import (
    AuditLog, Call, Campaign, CampaignLead, Candidate, Meeting, Notification, Recruiter, Task,
)
from ..security import Principal, current_principal, require
from ..services import compliance, dialer, postcall, reports, scheduling
from ..services.settings import get_setting
from .common import Page, PageParams, audit, default_range, paginate

router = APIRouter(prefix="/api/v1", tags=["Dashboard"])


# --------------------------------------------------------------------- serializers
def _meeting(m: Meeting) -> dict:
    return {"id": m.id, "recruiter_id": m.recruiter_id, "start_utc": m.start_utc, "end_utc": m.end_utc, "status": m.status,
            "kind": m.kind, "title": m.title, "meet_link": m.meet_link, "calendar_event_id": m.calendar_event_id}


def call_row(c: Call) -> dict:
    m = next((m for m in c.meetings if m.status == "confirmed"), None)
    return {
        "id": c.id, "conversation_id": c.conversation_id, "status": c.status, "outcome": c.outcome,
        "qualification_tag": c.qualification_tag, "scenario_flags": c.scenario_flags or [],
        "candidate": {"id": c.candidate.id, "name": c.candidate.full_name, "phone": c.to_number,
                      "specialty": c.candidate.specialty, "state": c.candidate.state,
                      "jobdiva_candidate_id": c.jobdiva_candidate_id},
        "campaign": {"id": c.campaign.id, "name": c.campaign.name} if c.campaign else None,
        "recruiter": {"id": c.recruiter.id, "name": c.recruiter.name} if c.recruiter else None,
        "created_at": c.created_at, "started_at": c.started_at, "ended_at": c.ended_at, "duration_secs": c.duration_secs,
        "connected": c.connected, "voicemail": c.voicemail, "escalated": c.escalated, "dnc": c.dnc_flag,
        "block_code": c.block_code, "block_detail": c.block_detail, "is_test": c.is_test, "simulated": c.simulated,
        "meeting": _meeting(m) if m else None, "summary": c.summary,
        "jobdiva_sync_status": c.jobdiva_sync_status, "jobdiva_synced_at": c.jobdiva_synced_at,
        "has_recording": bool(c.recording_url),
    }


def task_row(t: Task) -> dict:
    return {"id": t.id, "type": t.type, "title": t.title, "notes": t.notes, "priority": t.priority, "status": t.status,
            "due_at": t.due_at, "call_id": t.call_id, "candidate": {"id": t.candidate_id, "name": t.candidate.full_name, "phone": t.candidate.phone},
            "recruiter": {"id": t.recruiter_id, "name": t.recruiter.name} if t.recruiter else None,
            "jobdiva_synced_at": t.jobdiva_synced_at, "completed_at": t.completed_at}


def _scope_calls(q, p: Principal):
    """Recruiters only see their own calls; managers/admins see everything."""
    if p.role == "recruiter":
        return q.where(Call.recruiter_id == p.recruiter_id) if p.recruiter_id else q.where(Call.id == "")
    return q


# --------------------------------------------------------------------------- calls
@router.get("/calls", response_model=Page[dict], summary="Call log with filters (date, campaign, recruiter, outcome, scenario)")
def list_calls(
    start: Optional[datetime] = None, end: Optional[datetime] = None, campaign_id: Optional[str] = None,
    recruiter_id: Optional[str] = None, outcome: Optional[str] = None, scenario: Optional[str] = Query(None, description="scenario flag, e.g. rate_concern"),
    tag: Optional[str] = None, status: Optional[str] = None, q: Optional[str] = Query(None, description="name / phone search"),
    include_blocked: bool = True, include_tests: bool = False,
    simulated: Optional[bool] = Query(None, description="true = only simulated calls, false = only real calls"), sort: str = "-created_at",
    pp: PageParams = Depends(), db: Session = Depends(get_db), p: Principal = Depends(current_principal),
):
    s, e = default_range(start, end, 30)
    st = select(Call).join(Candidate, Candidate.id == Call.candidate_id).where(Call.created_at >= s, Call.created_at < e)
    st = _scope_calls(st, p)
    for col, val in ((Call.campaign_id, campaign_id), (Call.recruiter_id, recruiter_id), (Call.outcome, outcome),
                     (Call.qualification_tag, tag), (Call.status, status)):
        if val:
            st = st.where(col == val)
    if not include_blocked:
        st = st.where(Call.block_code.is_(None))
    if not include_tests:
        st = st.where(Call.is_test.is_(False))
    if simulated is not None:
        st = st.where(Call.simulated.is_(simulated))
    if q:
        like = f"%{q.lower()}%"
        st = st.where(or_(func.lower(Candidate.first_name + " " + Candidate.last_name).like(like), Call.to_number.like(f"%{q}%")))
    if scenario:
        st = st.where(cast(Call.scenario_flags, String).like(f'%"{scenario}"%'))
    order = {"created_at": Call.created_at, "duration": Call.duration_secs}.get(sort.lstrip("-"), Call.created_at)
    st = st.order_by(order.desc() if sort.startswith("-") else order.asc())
    rows, total = paginate(db, st, pp)
    return Page(items=[call_row(c) for c in rows], total=total, page=pp.page, page_size=pp.page_size)


@router.get("/calls/{call_id}", summary="Call detail: transcript, captured data, JobDiva handoff, meeting, notifications, tasks")
def get_call(call_id: str, db: Session = Depends(get_db), p: Principal = Depends(current_principal)) -> dict:
    c = db.get(Call, call_id)
    if not c or (p.role == "recruiter" and c.recruiter_id != p.recruiter_id):
        raise HTTPException(404, "Call not found")
    out = call_row(c)
    out.update({
        "transcript": c.transcript, "analysis": c.analysis, "captured": c.captured, "handoff": c.handoff,
        "termination_reason": c.termination_reason, "jobdiva_error": c.jobdiva_error, "jobdiva_attempts": c.jobdiva_attempts,
        "jobdiva_note_id": c.jobdiva_note_id, "callback_at": c.callback_at,
        "meetings": [_meeting(m) for m in c.meetings if m.status in ("confirmed", "cancelled")],
        "notifications": [{"id": n.id, "channel": n.channel, "template": n.template_key, "to": n.to_address, "status": n.status,
                           "sent_at": n.sent_at, "error": n.error} for n in db.scalars(select(Notification).where(Notification.call_id == c.id))],
        "tasks": [task_row(t) for t in db.scalars(select(Task).where(Task.call_id == c.id))],
    })
    return out


def _recording_gate(db: Session, c: Call) -> Optional[str]:
    """None when playback is allowed, else the human-readable reason it is not."""
    if not c.conversation_id:
        return "This call has no ElevenLabs conversation yet"
    if not get_config().recording_enabled:
        return "Recording is disabled on the server (set RECORDING_ENABLED=true)"
    if not get_setting(db, "recording_enabled"):
        return "Recording is disabled in business settings (PUT /api/v1/settings {recording_enabled: true})"
    if not c.recording_consent:
        return "The candidate did not consent to recording on this call"
    return None


def _visible_call(db: Session, call_id: str, p: Principal) -> Call:
    c = db.get(Call, call_id)
    if not c or (p.role == "recruiter" and c.recruiter_id != p.recruiter_id):
        raise HTTPException(404, "Call not found")
    return c


@router.get("/calls/{call_id}/recording", summary="Recording availability for a call (and the URL to play it)")
def call_recording(call_id: str, db: Session = Depends(get_db), p: Principal = Depends(current_principal)) -> dict:
    c = _visible_call(db, call_id, p)
    reason = _recording_gate(db, c)
    return {"call_id": c.id, "conversation_id": c.conversation_id, "available": reason is None, "reason": reason,
            "recording_consent": c.recording_consent, "audio_url": f"/api/v1/calls/{c.id}/audio" if reason is None else None,
            "duration_secs": c.duration_secs}


@router.get("/calls/{call_id}/audio", summary="Recording playback / download (only if enabled and the candidate consented)")
def call_audio(call_id: str, download: bool = False, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))):
    c = _visible_call(db, call_id, p)
    reason = _recording_gate(db, c)
    if reason:
        raise HTTPException(403, reason)
    try:
        r = get_registry().elevenlabs.get_audio(c.conversation_id)
    except IntegrationError as e:
        raise HTTPException(502, str(e))
    audit(db, p.actor, "recording.download" if download else "recording.play", "call", c.id)
    db.commit()
    headers = {"Content-Disposition": f'attachment; filename="aria-call-{c.id}.mp3"'} if download else {}
    return Response(r.content, media_type=r.headers.get("content-type", "audio/mpeg"), headers=headers)


@router.get("/calls/{call_id}/transcript", summary="Transcript as JSON turns, or plain text with ?format=text")
def call_transcript(call_id: str, format: str = Query("json", pattern="^(json|text)$"), db: Session = Depends(get_db),
                    p: Principal = Depends(current_principal)):
    c = _visible_call(db, call_id, p)
    turns = c.transcript or []
    if format == "json":
        return {"call_id": c.id, "turns": turns, "summary": (c.analysis or {}).get("transcript_summary")}
    lines = [f"[{int(t.get('time_in_call_secs') or 0):>4}s] {'ARIA' if t.get('role') == 'agent' else 'Candidate'}: {t.get('message') or ''}"
             for t in turns if t.get("message")]
    return Response("\n".join(lines) + "\n", media_type="text/plain; charset=utf-8")


@router.post("/calls/{call_id}/sync-elevenlabs", summary="Pull this call's transcript/analysis from ElevenLabs and re-run post-call processing")
def sync_from_elevenlabs(call_id: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Call, call_id)
    if not c or not c.conversation_id:
        raise HTTPException(404, "Call not found or has no conversation id")
    try:
        data = get_registry().elevenlabs.get_conversation(c.conversation_id)
    except IntegrationError as e:
        raise HTTPException(502, str(e))
    data.setdefault("conversation_id", c.conversation_id)
    call = postcall.process_post_call(db, data, force=True)
    audit(db, p.actor, "call.sync_elevenlabs", "call", c.id)
    db.commit()
    return {"ok": True, "call_id": call.id if call else c.id, "outcome": getattr(call, "outcome", None)}


@router.post("/calls/{call_id}/resync-jobdiva", summary="Retry the JobDiva handoff for one call")
def resync(call_id: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Call, call_id)
    if not c:
        raise HTTPException(404, "Call not found")
    c.jobdiva_sync_status, c.jobdiva_attempts = "pending", 0
    ok = postcall.sync_to_jobdiva(db, c)
    db.commit()
    return {"synced": ok, "status": c.jobdiva_sync_status, "error": c.jobdiva_error}


class TestCallIn(BaseModel):
    phone: str
    first_name: str = "Test"
    last_name: Optional[str] = None
    email: Optional[str] = None
    state: Optional[str] = None
    specialty: str = "ICU RN"
    recruiter_id: Optional[str] = None
    scenario: Optional[Literal["booked", "callback", "voicemail", "not_interested", "human_now", "no_answer", "mix"]] = Field(
        default=None, description="Simulated calls only (no phone line attached): which outcome to play. Default: setting simulated_outcome.")


@router.post("/calls/test", summary="Place a test call (admin). Live: allow-listed numbers only. Simulated: any number, nothing is dialled")
def test_call(body: TestCallIn, db: Session = Depends(get_db), p: Principal = Depends(require("admin"))) -> dict:
    from ..services import leads
    from ..services.tz import normalize_phone
    phone = normalize_phone(body.phone)
    if not phone:
        raise HTTPException(422, "Invalid phone number")
    simulated = dialer.simulation_active()
    if not simulated and phone not in (get_setting(db, "test_numbers") or []):
        raise HTTPException(403, "Number is not in the test_numbers allow-list (Settings). Test calls skip the consent check only for listed numbers.")
    cand = leads.upsert_candidate(db, phone=phone, first_name=body.first_name, last_name=body.last_name or "", email=body.email or "",
                                  state=body.state or "", specialty=body.specialty, recruiter_id=body.recruiter_id,
                                  lead_source="manual", actor=p.actor)
    if simulated and not cand.has_valid_consent:  # nothing is dialled; record why the gate lets it through
        cand.consent, cand.consent_at, cand.consent_source = True, utcnow(), "simulated test call (no phone line attached)"
        db.flush()
    gate = compliance.evaluate(db, cand, utcnow(), is_callback=True, allow_test_consent=True,
                               ignore_window=dialer.simulation_ignores_window(db))
    if not gate.allowed:
        raise HTTPException(409, {"blocked": gate.code, "detail": gate.detail})
    camp = dialer.get_system_campaign(db)
    lead = dialer.enqueue(db, camp, cand, source="manual", is_callback=True, note="Test call")
    ok = dialer.place_call(db, lead, is_test=True, simulate_scenario=body.scenario)
    audit(db, p.actor, "call.test", "candidate", cand.id, phone=phone, simulated=simulated)
    db.commit()
    call = db.scalar(select(Call).where(Call.campaign_lead_id == lead.id).order_by(Call.created_at.desc()))
    return {"placed": ok, "simulated": simulated, "call_id": call.id if call else None,
            "conversation_id": call.conversation_id if call else None, "status": call.status if call else None,
            "outcome": call.outcome if call else None,
            "error": call.termination_reason if call and (not ok or call.status == "failed") else None}


# ---------------------------------------------------------------------------- KPIs
@router.get("/kpis", summary="KPIs for a date range (calls placed, connect rate, meetings booked, booking rate, ...)")
def get_kpis(start: Optional[datetime] = None, end: Optional[datetime] = None, campaign_id: Optional[str] = None,
             recruiter_id: Optional[str] = None, include_tests: bool = False, db: Session = Depends(get_db),
             p: Principal = Depends(current_principal)) -> dict:
    s, e = default_range(start, end, 7)
    if p.role == "recruiter":
        recruiter_id = p.recruiter_id
    return reports.kpis(db, s, e, campaign_id=campaign_id, recruiter_id=recruiter_id, include_tests=include_tests)


@router.get("/overview", summary="Home-screen snapshot: today's KPIs, live calls, queue depth, open tasks, integration modes")
def overview(db: Session = Depends(get_db), p: Principal = Depends(current_principal)) -> dict:
    now = utcnow()
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5)
    live = db.scalars(select(Call).where(Call.status.in_(("dialing", "in_progress")), Call.block_code.is_(None))).all()
    queued = db.scalar(select(func.count()).select_from(CampaignLead).where(CampaignLead.status == "queued")) or 0
    due_now = db.scalar(select(func.count()).select_from(CampaignLead).where(CampaignLead.status == "queued", CampaignLead.next_attempt_at <= now)) or 0
    open_tasks = db.scalar(select(func.count()).select_from(Task).where(Task.status == "open")) or 0
    overdue = db.scalar(select(func.count()).select_from(Task).where(Task.status == "open", Task.due_at < now)) or 0
    from ..models import OpenOrder
    last_orders = db.scalar(select(func.max(OpenOrder.updated_at)))
    stale = last_orders is None or last_orders < now - timedelta(days=int(get_setting(db, "open_orders_stale_days")))
    return {
        "today": reports.kpis(db, start_today, now + timedelta(minutes=1)),
        "live_calls": [call_row(c) for c in live], "queue": {"queued": queued, "due_now": due_now},
        "tasks": {"open": open_tasks, "overdue": overdue},
        "open_orders": {"last_updated": last_orders, "stale": stale},
        "integrations": get_registry().status(),
    }


# --------------------------------------------------------------------------- queue
@router.get("/queue", summary="Dialer queue entries incl. why a lead is waiting/blocked")
def queue(campaign_id: Optional[str] = None, status: Optional[str] = None, pp: PageParams = Depends(),
          db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> dict:
    st = select(CampaignLead).order_by(CampaignLead.priority, CampaignLead.next_attempt_at)
    if campaign_id:
        st = st.where(CampaignLead.campaign_id == campaign_id)
    if status:
        st = st.where(CampaignLead.status == status)
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": l.id, "campaign_id": l.campaign_id, "candidate": {"id": l.candidate.id, "name": l.candidate.full_name, "phone": l.candidate.phone},
        "source": l.source, "priority": l.priority, "status": l.status, "next_attempt_at": l.next_attempt_at, "attempts": l.attempts,
        "is_callback": l.is_callback, "last_block_code": l.last_block_code, "last_block_detail": l.last_block_detail} for l in rows]}


@router.post("/dialer/tick", summary="Run one dialer pass now (admin; normally automatic every 15 s)")
def force_tick(db: Session = Depends(get_db), _: Principal = Depends(require("admin"))) -> dict:
    res = dialer.tick(db)
    db.commit()
    return res


# ------------------------------------------------------------------------- meetings
@router.get("/meetings", summary="Booked meetings")
def list_meetings(start: Optional[datetime] = None, end: Optional[datetime] = None, recruiter_id: Optional[str] = None,
                  status: Optional[str] = "confirmed", pp: PageParams = Depends(), db: Session = Depends(get_db),
                  p: Principal = Depends(current_principal)) -> dict:
    s = start or utcnow() - timedelta(days=7)
    e = end or utcnow() + timedelta(days=30)
    st = select(Meeting).where(Meeting.start_utc >= s, Meeting.start_utc < e).order_by(Meeting.start_utc)
    if status:
        st = st.where(Meeting.status == status)
    if p.role == "recruiter":
        recruiter_id = p.recruiter_id
    if recruiter_id:
        st = st.where(Meeting.recruiter_id == recruiter_id)
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        **_meeting(m), "call_id": m.call_id, "candidate": {"id": m.candidate.id, "name": m.candidate.full_name, "phone": m.candidate.phone},
        "recruiter": {"id": m.recruiter.id, "name": m.recruiter.name}} for m in rows]}


@router.post("/meetings/{meeting_id}/cancel", summary="Cancel a booked meeting (also removes the calendar event)")
def cancel_meeting(meeting_id: str, db: Session = Depends(get_db), p: Principal = Depends(require("recruiter"))) -> dict:
    m = db.get(Meeting, meeting_id)
    if not m:
        raise HTTPException(404, "Meeting not found")
    scheduling.cancel_meeting(db, m)
    audit(db, p.actor, "meeting.cancel", "meeting", m.id)
    db.commit()
    return _meeting(m)


# --------------------------------------------------------------------------- tasks
@router.get("/tasks", summary="Recruiter follow-up tasks (callbacks, 60-day, contract-end, new-order alerts, ...)")
def list_tasks(status: Optional[str] = "open", type: Optional[str] = None, recruiter_id: Optional[str] = None,
               due_before: Optional[datetime] = None, pp: PageParams = Depends(), db: Session = Depends(get_db),
               p: Principal = Depends(current_principal)) -> dict:
    st = select(Task).order_by(Task.priority.desc(), Task.due_at)
    if status:
        st = st.where(Task.status == status)
    if type:
        st = st.where(Task.type == type)
    if due_before:
        st = st.where(Task.due_at <= due_before)
    if p.role == "recruiter":
        recruiter_id = p.recruiter_id
    if recruiter_id:
        st = st.where(Task.recruiter_id == recruiter_id)
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [task_row(t) for t in rows]}


@router.post("/tasks/{task_id}/complete", summary="Mark a task done")
def complete_task(task_id: str, db: Session = Depends(get_db), p: Principal = Depends(require("recruiter"))) -> dict:
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "Task not found")
    t.status, t.completed_at, t.completed_by = "done", utcnow(), p.actor
    db.commit()
    return task_row(t)


# ------------------------------------------------------------------- notifications / audit
@router.get("/notifications", summary="SMS / e-mail delivery log")
def list_notifications(status: Optional[str] = None, call_id: Optional[str] = None, pp: PageParams = Depends(),
                       db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> dict:
    st = select(Notification).order_by(Notification.created_at.desc())
    if status:
        st = st.where(Notification.status == status)
    if call_id:
        st = st.where(Notification.call_id == call_id)
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": n.id, "channel": n.channel, "template": n.template_key, "to": n.to_address, "subject": n.subject, "status": n.status,
        "attempts": n.attempts, "error": n.error, "created_at": n.created_at, "sent_at": n.sent_at, "call_id": n.call_id} for n in rows]}


@router.get("/audit-log", summary="Who changed what (DNC, settings, templates, campaigns, ...)")
def audit_log(action: Optional[str] = None, pp: PageParams = Depends(), db: Session = Depends(get_db),
              _: Principal = Depends(require("admin"))) -> dict:
    st = select(AuditLog).order_by(AuditLog.at.desc())
    if action:
        st = st.where(AuditLog.action.like(f"{action}%"))
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": a.id, "actor": a.actor, "action": a.action, "entity": a.entity, "entity_id": a.entity_id, "details": a.details, "at": a.at} for a in rows]}


# ------------------------------------------------------------------ system status
@router.get("/status", summary="Integration modes (live/mock) + agent reachability. Safe for a status page.")
def system_status(db: Session = Depends(get_db), _: Principal = Depends(current_principal)) -> dict:
    reg = get_registry()
    cfg = get_config()
    agent: dict[str, Any] = {"mode": "live" if reg.elevenlabs.live else "mock"}
    try:
        a = reg.elevenlabs.get_agent()
        agent.update({"reachable": True, "name": a.get("name"), "agent_id": a.get("agent_id")})
    except Exception as e:  # noqa: BLE001
        agent.update({"reachable": False, "error": str(e)[:200]})
    jd: dict[str, Any] = {"mode": "live" if reg.jobdiva.live else "mock"}
    try:
        jd["authenticated"] = bool(reg.jobdiva.ping())
    except Exception as e:  # noqa: BLE001
        jd.update({"authenticated": False, "error": str(e)[:200]})
    return {"environment": cfg.env, "integrations": reg.status(), "agent": agent, "jobdiva": jd,
            "scheduler_mode": cfg.scheduler_mode, "public_base_url": cfg.public_base_url,
            "recruiters_with_calendar": db.scalar(select(func.count()).select_from(Recruiter).where(Recruiter.active.is_(True))) or 0}


@router.post("/reports/daily-summary/send", summary="Send the daily summary e-mail now (manager)")
def send_summary(bg: BackgroundTasks, db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> dict:
    n = reports.send_daily_summary(db)
    db.commit()
    from ..jobs import send_notifications
    bg.add_task(send_notifications)
    return {"queued_for": n}
