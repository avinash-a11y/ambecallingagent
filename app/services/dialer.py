"""Campaign & dialer engine (F2, F4).

``tick`` is called every ~15 s by the scheduler: it picks due queue entries in priority order
(callbacks > hot leads > new applicants > re-engagement), runs each through the compliance gate,
and starts calls via ElevenLabs' outbound SIP-trunk API (-> SIP bridge -> RingCentral).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..integrations.base import IntegrationError, log
from ..integrations.registry import get_registry
from ..models import LEAD_PRIORITY, Call, Campaign, CampaignLead, Candidate, Recruiter
from . import compliance, scheduling
from . import tz as tzs
from .settings import get_setting

SYSTEM_CAMPAIGN = "Callbacks & follow-ups"


def get_system_campaign(db: Session) -> Campaign:
    c = db.scalar(select(Campaign).where(Campaign.name == SYSTEM_CAMPAIGN))
    if c is None:
        c = Campaign(name=SYSTEM_CAMPAIGN, status="active", source_type="manual", concurrency_limit=2,
                     description="System campaign: scheduled callbacks, 48h voicemail retries, follow-ups.")
        db.add(c)
        db.flush()
    return c


def enqueue(
    db: Session, campaign: Campaign, candidate: Candidate, *, source: str = "reengagement",
    at: Optional[datetime] = None, is_callback: bool = False, note: Optional[str] = None,
) -> CampaignLead:
    """Add (or refresh) a queue entry. One live entry per (campaign, candidate)."""
    at = at or utcnow()
    lead = db.scalar(select(CampaignLead).where(
        CampaignLead.campaign_id == campaign.id, CampaignLead.candidate_id == candidate.id,
        CampaignLead.status.in_(("queued", "dialing"))))
    prio = LEAD_PRIORITY.get(source, 3)
    if lead is None:
        lead = CampaignLead(campaign_id=campaign.id, candidate_id=candidate.id, source=source, priority=prio,
                            next_attempt_at=at, is_callback=is_callback, callback_note=note)
        db.add(lead)
    else:
        if lead.status == "queued":
            lead.priority = min(lead.priority, prio)
            lead.next_attempt_at = min(lead.next_attempt_at, at) if not is_callback else at
            lead.is_callback = lead.is_callback or is_callback
            lead.source = source if prio < LEAD_PRIORITY.get(lead.source, 3) else lead.source
            if note:
                lead.callback_note = note
    db.flush()
    return lead


def build_dynamic_variables(db: Session, call: Call, cand: Candidate, rec: Optional[Recruiter], lead: Optional[CampaignLead],
                            campaign: Optional[Campaign]) -> dict[str, str]:
    cfg = get_config()
    tz = tzs.candidate_timezones(cand.phone, cand.state, cand.timezone)[0]
    now_local = utcnow().astimezone(ZoneInfo(tz))
    prof = cand.profile or {}
    transfer = ""
    if get_setting(db, "live_transfer_enabled") and rec and rec.transfer_number and _in_transfer_hours(db):
        transfer = rec.transfer_number
    src = ((campaign.source_params or {}).get("application_source") if campaign else None) or ""
    if not src and "indeed" in (cand.lead_source or "").lower():
        src = "Indeed"
    application_phrase = (f"We received your application through {src}" if src
                          else "We received your application with Ambe Healthcare Staffing")
    default_source = (f"you applied to Ambe Healthcare Staffing through {src}" if src
                      else "you previously applied or registered with Ambe Healthcare Staffing")
    vars_ = {
        "call_id": call.id,
        "candidate_id": cand.id,
        "recruiter_id": rec.id if rec else "",
        "first_name": cand.first_name or "there",
        "candidate_name": cand.full_name or cand.first_name or "",
        "specialty": cand.specialty or prof.get("specialty") or "nursing",
        "candidate_email": cand.email or "",
        "candidate_state": cand.state or "",
        "recruiter_name": rec.name if rec else "one of our recruiters",
        "lead_source": cand.lead_source_note or default_source,
        "application_phrase": application_phrase,
        "campaign_name": campaign.name if campaign else "",
        "callback_number": cfg.company_callback_number or "",
        "is_callback": "true" if (lead and lead.is_callback) else "false",
        "callback_context": (lead.callback_note if lead and lead.callback_note else ""),
        "candidate_timezone": tz,
        "current_local_time": now_local.strftime("%A, %B %d, %Y %I:%M %p"),
        "known_profile": ", ".join(f"{k}={v}" for k, v in prof.items() if v not in (None, "", [])) or "none yet",
        "transfer_number": transfer,
        "live_transfer_available": "true" if transfer else "false",
    }
    return {k: str(v) for k, v in vars_.items()}


def _in_transfer_hours(db: Session) -> bool:
    h = get_setting(db, "transfer_business_hours") or {}
    now = utcnow().astimezone(ZoneInfo(get_config().default_timezone))
    days = h.get("days", [])
    if scheduling.DAYS[now.weekday()] not in days:
        return False
    return scheduling._hm(h.get("start", "09:00")) <= now.time() < scheduling._hm(h.get("end", "17:00"))


def _log_block(db: Session, cand: Candidate, lead: CampaignLead, gate: compliance.GateResult, now: datetime) -> None:
    """One 'blocked' call row per (lead, reason) so managers can see why a lead was skipped."""
    db.add(Call(candidate_id=cand.id, campaign_id=lead.campaign_id, campaign_lead_id=lead.id, recruiter_id=cand.recruiter_id,
                jobdiva_candidate_id=cand.jobdiva_candidate_id, to_number=cand.phone, status="blocked", outcome="blocked",
                block_code=gate.code, block_detail=gate.detail[:300], counts_toward_limit=False,
                post_call_processed_at=now, jobdiva_sync_status="skipped", started_at=now, ended_at=now))


def active_call_count(db: Session, campaign_id: Optional[str] = None) -> int:
    q = select(func.count()).select_from(Call).where(Call.status.in_(("dialing", "in_progress")), Call.block_code.is_(None))
    if campaign_id:
        q = q.where(Call.campaign_id == campaign_id)
    return db.scalar(q) or 0


def tick(db: Session, now: Optional[datetime] = None, max_calls: int = 20) -> dict:
    """Run one dialer pass. Returns counters (useful for the dashboard + tests)."""
    now = now or utcnow()
    stats = {"dialed": 0, "blocked": 0, "deferred": 0, "failed": 0}
    global_cap = int(get_setting(db, "global_concurrency"))
    free_global = global_cap - active_call_count(db)
    if free_global <= 0:
        return stats

    due = db.scalars(
        select(CampaignLead).join(Campaign, Campaign.id == CampaignLead.campaign_id).where(
            CampaignLead.status == "queued", CampaignLead.next_attempt_at <= now, Campaign.status == "active")
        .order_by(CampaignLead.priority, CampaignLead.next_attempt_at).limit(max_calls * 4)
    ).all()
    per_campaign: dict[str, int] = {}
    for lead in due:
        if free_global <= 0 or stats["dialed"] >= max_calls:
            break
        camp = db.get(Campaign, lead.campaign_id)
        used = per_campaign.setdefault(camp.id, active_call_count(db, camp.id))
        if used >= camp.concurrency_limit:
            continue
        cand = db.get(Candidate, lead.candidate_id)
        gate = compliance.evaluate(db, cand, now, is_callback=lead.is_callback, ignore_window=simulation_ignores_window(db))
        if not gate.allowed:
            _log_block(db, cand, lead, gate, now)
            lead.last_block_code, lead.last_block_detail = gate.code, gate.detail
            if gate.permanent:
                lead.status = "blocked"
                stats["blocked"] += 1
            else:
                lead.next_attempt_at = gate.retry_at or now + timedelta(hours=1)
                stats["deferred"] += 1
            db.commit()
            continue
        ok = place_call(db, lead, now)
        stats["dialed" if ok else "failed"] += 1
        if ok:
            free_global -= 1
            per_campaign[camp.id] += 1
    return stats


def simulation_active() -> bool:
    return bool(getattr(get_registry().elevenlabs, "simulated", False))


def simulation_ignores_window(db: Session) -> bool:
    """Simulated calls ring nobody, so by default they run around the clock (setting simulation_respects_calling_window)."""
    return simulation_active() and not get_setting(db, "simulation_respects_calling_window")


def place_call(db: Session, lead: CampaignLead, now: Optional[datetime] = None, *, is_test: bool = False,
               simulate_scenario: Optional[str] = None) -> bool:
    now = now or utcnow()
    cand = db.get(Candidate, lead.candidate_id)
    camp = db.get(Campaign, lead.campaign_id)
    rec = scheduling.pick_recruiter(db, cand, camp.recruiter_id)
    call = Call(candidate_id=cand.id, campaign_id=camp.id, campaign_lead_id=lead.id, recruiter_id=rec.id if rec else None,
                jobdiva_candidate_id=cand.jobdiva_candidate_id, to_number=cand.phone, status="dialing", is_test=is_test)
    db.add(call)
    lead.status = "dialing"
    lead.attempts += 1
    db.flush()
    dv = build_dynamic_variables(db, call, cand, rec, lead, camp)
    db.commit()  # persist "dialing" before the network call -> a crash can't cause a silent double dial
    try:
        res = get_registry().elevenlabs.outbound_call(to_number=cand.phone, dynamic_variables=dv)
    except IntegrationError as e:
        log.error("dial failed for call %s: %s", call.id, e)
        call.status, call.outcome, call.counts_toward_limit = "failed", "failed", False
        call.termination_reason = str(e)[:300]
        call.ended_at = utcnow()
        call.jobdiva_sync_status = "skipped"
        lead.technical_failures += 1
        if e.retryable and lead.technical_failures < int(get_setting(db, "max_technical_failures")):
            lead.status = "queued"
            lead.next_attempt_at = now + timedelta(minutes=int(get_setting(db, "technical_retry_minutes")))
        else:
            lead.status, lead.last_block_code, lead.last_block_detail = "done", "technical_failure", str(e)[:250]
        db.commit()
        return False
    call.conversation_id = res.get("conversation_id")
    call.sip_call_id = res.get("sip_call_id")
    call.started_at = utcnow()
    cand.last_called_at = call.started_at
    db.commit()
    if simulation_active():
        from . import simulator
        try:
            simulator.complete_call(db, call, simulate_scenario)
        except Exception as e:  # noqa: BLE001 - never leave a simulated call hanging in "dialing"
            db.rollback()
            log.exception("simulated call %s failed", call.id)
            call = db.get(Call, call.id)
            call.status, call.outcome, call.termination_reason = "failed", "failed", f"simulation error: {e}"[:300]
            call.ended_at, call.jobdiva_sync_status = utcnow(), "skipped"
            finish_lead(db, call)
            db.commit()
    return True


def finish_lead(db: Session, call: Call, *, requeue_at: Optional[datetime] = None) -> None:
    """Close the queue entry for a finished call, optionally re-queue (voicemail / no answer)."""
    if not call.campaign_lead_id:
        return
    lead = db.get(CampaignLead, call.campaign_lead_id)
    if lead is None:
        return
    if requeue_at and lead.status != "cancelled":
        lead.status, lead.next_attempt_at, lead.is_callback = "queued", requeue_at, False
    elif lead.status in ("dialing", "queued"):
        lead.status = "done"
    db.flush()


def handle_initiation_failure(db: Session, call: Call, reason: str) -> None:
    """ElevenLabs ``call_initiation_failure`` webhook: busy / no-answer / SIP error."""
    now = utcnow()
    call.status, call.ended_at, call.termination_reason = "failed", now, f"initiation failure: {reason}"[:300]
    reason_l = (reason or "").lower()
    candidate_side = any(k in reason_l for k in ("busy", "no-answer", "no_answer", "noanswer", "declined", "rejected"))
    call.outcome = "no_answer" if candidate_side else "failed"
    call.counts_toward_limit = candidate_side  # we really did ring the candidate
    call.jobdiva_sync_status = "skipped"
    retry = now + timedelta(hours=int(get_setting(db, "no_answer_retry_hours")))
    if not candidate_side:
        retry = now + timedelta(minutes=int(get_setting(db, "technical_retry_minutes")))
        lead = db.get(CampaignLead, call.campaign_lead_id) if call.campaign_lead_id else None
        if lead:
            lead.technical_failures += 1
            if lead.technical_failures >= int(get_setting(db, "max_technical_failures")):
                lead.status, lead.last_block_code = "done", "technical_failure"
                db.flush()
                return
    finish_lead(db, call, requeue_at=retry)
