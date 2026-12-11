"""Lead intake (F2): JobDiva lists / new applicants / manual import -> candidates + campaign queue."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..integrations.base import RemoteCandidate
from ..integrations.registry import get_registry
from ..models import Campaign, Candidate, ConsentRecord, Recruiter
from . import dialer
from .tz import normalize_phone


def record_consent(db: Session, c: Candidate, *, source: str, evidence: str = "", obtained_at: Optional[datetime] = None,
                   actor: str = "system") -> None:
    c.consent, c.consent_at, c.consent_revoked_at = True, obtained_at or utcnow(), None
    c.consent_source, c.consent_evidence = source[:200], evidence or c.consent_evidence
    db.add(ConsentRecord(candidate_id=c.id, kind="granted", source=source[:200], evidence=evidence or None,
                         obtained_at=c.consent_at, recorded_by=actor))
    db.flush()


def upsert_candidate(db: Session, *, phone: str, first_name: str = "", last_name: str = "", email: str = "", state: str = "",
                     city: str = "", specialty: str = "", jobdiva_id: Optional[int] = None, lead_source: str = "reengagement",
                     lead_source_note: Optional[str] = None, recruiter_id: Optional[str] = None,
                     consent: Optional[bool] = None, consent_at: Optional[datetime] = None,
                     consent_source: str = "", actor: str = "system") -> Optional[Candidate]:
    e164 = normalize_phone(phone)
    if not e164:
        return None
    c = db.scalar(select(Candidate).where(Candidate.jobdiva_candidate_id == jobdiva_id)) if jobdiva_id else None
    if c is None:
        c = db.scalar(select(Candidate).where(Candidate.phone == e164))
    if c is None:
        c = Candidate(phone=e164, first_name=first_name, last_name=last_name, lead_source=lead_source)
        db.add(c)
    if jobdiva_id:
        c.jobdiva_candidate_id = jobdiva_id
    c.phone = e164
    for attr, val in (("first_name", first_name), ("last_name", last_name), ("email", email.lower() if email else ""),
                      ("state", state[:2].upper() if state else ""), ("city", city), ("specialty", specialty),
                      ("lead_source_note", lead_source_note), ("recruiter_id", recruiter_id)):
        if val:
            setattr(c, attr, val)
    if lead_source and not c.lead_source:
        c.lead_source = lead_source
    db.flush()
    if consent and not c.has_valid_consent and not c.consent_revoked_at:
        record_consent(db, c, source=consent_source or "import", obtained_at=consent_at, actor=actor,
                       evidence="" if consent_at else "Consent flag imported; original timestamp not available")
    return c


def _passes_filters(c: Candidate, filters: dict) -> bool:
    specs = [s.lower() for s in filters.get("specialties", [])]
    states = [s.upper() for s in filters.get("states", [])]
    if specs and not any(s in (c.specialty or "").lower() for s in specs):
        return False
    if states and (c.state or "").upper() not in states:
        return False
    return True


def _ingest(db: Session, campaign: Campaign, remotes: Iterable[RemoteCandidate], source: str, actor: str) -> dict[str, int]:
    out = {"added": 0, "invalid_phone": 0, "filtered_out": 0, "already_queued": 0, "no_consent": 0, "dnc": 0}
    from .dnc import is_dnc
    for rc in remotes:
        c = upsert_candidate(db, phone=rc.phone, first_name=rc.first_name, last_name=rc.last_name, email=rc.email, state=rc.state,
                             city=rc.city, specialty=rc.specialty, jobdiva_id=rc.jobdiva_id, lead_source=source,
                             consent=rc.consent, consent_at=rc.consent_date, consent_source="JobDiva user-defined field", actor=actor)
        if c is None:
            out["invalid_phone"] += 1
            continue
        if not _passes_filters(c, campaign.filters or {}):
            out["filtered_out"] += 1
            continue
        if is_dnc(db, c.phone):
            out["dnc"] += 1
            continue
        if not c.has_valid_consent:
            out["no_consent"] += 1  # still queued: the gate blocks + logs it, and it becomes dialable once consent is recorded
        before = db.scalar(select(dialer.CampaignLead.id).where(
            dialer.CampaignLead.campaign_id == campaign.id, dialer.CampaignLead.candidate_id == c.id,
            dialer.CampaignLead.status.in_(("queued", "dialing"))))
        dialer.enqueue(db, campaign, c, source=source)
        if before:
            out["already_queued"] += 1
        else:
            out["added"] += 1
    return out


def refresh_campaign(db: Session, campaign: Campaign, actor: str = "system") -> dict[str, Any]:
    """Pull the campaign's source list from JobDiva (or no-op for manual campaigns)."""
    jd = get_registry().jobdiva
    p = campaign.source_params or {}
    st = campaign.source_type
    if st == "jobdiva_hotlist":
        remotes = jd.hotlist_candidates(int(p["hotlist_id"]), limit=int(p.get("limit", 500)))
        source = p.get("lead_source", "reengagement")
    elif st == "jobdiva_search":
        remotes = jd.search_candidates(state=p.get("state", ""), city=p.get("city", ""), udfs=p.get("udfs"), limit=int(p.get("limit", 200)))
        source = p.get("lead_source", "reengagement")
    elif st == "jobdiva_new_applicants":
        since = campaign.last_refreshed_at or (utcnow() - timedelta(hours=int(p.get("since_hours", 48))))
        remotes = jd.new_applicants(since)
        source = "new_applicant"
    else:
        return {"added": 0, "note": "manual campaign - add leads via POST /campaigns/{id}/leads"}
    res = _ingest(db, campaign, remotes, source, actor)
    campaign.last_refreshed_at = utcnow()
    db.flush()
    return res


def import_rows(db: Session, campaign: Campaign, rows: list[dict], actor: str) -> dict[str, int]:
    """Manual/CSV import. Row keys: phone*, first_name, last_name, email, state, specialty, jobdiva_candidate_id,
    recruiter_email, source, consent (bool), consent_date (ISO), consent_source."""
    remotes: list[RemoteCandidate] = []
    out_extra = 0
    for r in rows:
        cd = None
        if r.get("consent_date"):
            try:
                cd = datetime.fromisoformat(str(r["consent_date"]).replace("Z", "+00:00"))
            except ValueError:
                cd = None
        rec_id = None
        if r.get("recruiter_email"):
            rec = db.scalar(select(Recruiter).where(Recruiter.email == str(r["recruiter_email"]).lower()))
            rec_id = rec.id if rec else None
        c = upsert_candidate(
            db, phone=str(r.get("phone", "")), first_name=r.get("first_name", ""), last_name=r.get("last_name", ""),
            email=r.get("email", ""), state=r.get("state", ""), specialty=r.get("specialty", ""),
            jobdiva_id=int(r["jobdiva_candidate_id"]) if r.get("jobdiva_candidate_id") else None,
            lead_source=r.get("source", "manual"), lead_source_note=r.get("lead_source_note"), recruiter_id=rec_id,
            consent=bool(r.get("consent")), consent_at=cd, consent_source=r.get("consent_source", "manual import"), actor=actor)
        if c is None:
            out_extra += 1
            continue
        remotes.append(RemoteCandidate(jobdiva_id=c.jobdiva_candidate_id or 0, phone=c.phone, first_name=c.first_name,
                                       last_name=c.last_name, email=c.email or "", state=c.state or "", specialty=c.specialty or ""))
    # candidates already upserted above (keeps consent we just wrote); enqueue them
    res = {"added": 0, "invalid_phone": out_extra, "already_queued": 0, "no_consent": 0, "filtered_out": 0, "dnc": 0}
    from .dnc import is_dnc
    for rc in remotes:
        c = db.scalar(select(Candidate).where(Candidate.phone == rc.phone))
        if not _passes_filters(c, campaign.filters or {}):
            res["filtered_out"] += 1
            continue
        if is_dnc(db, c.phone):
            res["dnc"] += 1
            continue
        if not c.has_valid_consent:
            res["no_consent"] += 1
        existing = db.scalar(select(dialer.CampaignLead.id).where(
            dialer.CampaignLead.campaign_id == campaign.id, dialer.CampaignLead.candidate_id == c.id,
            dialer.CampaignLead.status.in_(("queued", "dialing"))))
        dialer.enqueue(db, campaign, c, source=next((r.get("source") for r in rows if normalize_phone(str(r.get("phone", ""))) == c.phone), None) or "manual")
        res["already_queued" if existing else "added"] += 1
    return res
