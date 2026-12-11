"""Admin dashboard write APIs: auth/users, campaigns, candidates & consent, DNC, open orders, templates, recruiters, settings."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_db, utcnow
from ..integrations.base import IntegrationError
from ..models import (
    ROLES, Campaign, CampaignLead, Candidate, ConsentRecord, DNCAudit, DNCEntry, MessageTemplate, OpenOrder, Recruiter, User,
)
from ..security import Principal, current_principal, hash_password, make_token, require, verify_password
from ..services import dialer, leads, notifications
from ..services.dnc import add_dnc, remove_dnc
from ..services.settings import DEFAULTS, all_settings, set_setting
from ..services.tz import normalize_phone
from .common import PageParams, audit, paginate

router = APIRouter(prefix="/api/v1", tags=["Admin"])


# =========================================================================== auth / users
class LoginIn(BaseModel):
    email: str
    password: str


def user_out(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "recruiter_id": u.recruiter_id, "active": u.active,
            "last_login_at": u.last_login_at}


@router.post("/auth/login", summary="Dashboard login -> JWT (role: admin | manager | recruiter)")
def login(body: LoginIn, db: Session = Depends(get_db)) -> dict:
    u = db.scalar(select(User).where(User.email == body.email.lower().strip()))
    if not u or not u.active or not verify_password(body.password, u.password_hash):
        raise HTTPException(401, "Invalid email or password")
    u.last_login_at = utcnow()
    db.commit()
    return {"access_token": make_token(u), "token_type": "bearer", "user": user_out(u)}


@router.get("/auth/me")
def me(p: Principal = Depends(current_principal), db: Session = Depends(get_db)) -> dict:
    u = db.get(User, p.id)
    return user_out(u) if u else {"id": p.id, "email": p.email, "role": p.role}


class UserIn(BaseModel):
    email: str
    name: str = ""
    password: str = Field(min_length=10)
    role: Literal["admin", "manager", "recruiter"] = "recruiter"
    recruiter_id: Optional[str] = None


class UserPatch(BaseModel):
    name: Optional[str] = None
    password: Optional[str] = Field(default=None, min_length=10)
    role: Optional[Literal["admin", "manager", "recruiter"]] = None
    recruiter_id: Optional[str] = None
    active: Optional[bool] = None


@router.get("/users", summary="List dashboard users (admin)")
def list_users(db: Session = Depends(get_db), _: Principal = Depends(require("admin"))) -> list[dict]:
    return [user_out(u) for u in db.scalars(select(User).order_by(User.email))]


@router.post("/users", status_code=201, summary="Create a dashboard user (admin)")
def create_user(body: UserIn, db: Session = Depends(get_db), p: Principal = Depends(require("admin"))) -> dict:
    u = User(email=body.email.lower().strip(), name=body.name, password_hash=hash_password(body.password), role=body.role,
             recruiter_id=body.recruiter_id)
    db.add(u)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "Email already exists")
    audit(db, p.actor, "user.create", "user", u.id, role=u.role)
    db.commit()
    return user_out(u)


@router.patch("/users/{user_id}", summary="Update a dashboard user (admin)")
def patch_user(user_id: str, body: UserPatch, db: Session = Depends(get_db), p: Principal = Depends(require("admin"))) -> dict:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "User not found")
    data = body.model_dump(exclude_unset=True)
    if "password" in data:
        u.password_hash = hash_password(data.pop("password"))
    for k, v in data.items():
        setattr(u, k, v)
    audit(db, p.actor, "user.update", "user", u.id, fields=list(body.model_dump(exclude_unset=True)))
    db.commit()
    return user_out(u)


# =========================================================================== campaigns
class CampaignIn(BaseModel):
    name: str
    description: Optional[str] = None
    source_type: Literal["manual", "jobdiva_hotlist", "jobdiva_search", "jobdiva_new_applicants"] = "manual"
    source_params: dict[str, Any] = Field(default_factory=dict, description="hotlist_id | state/city/udfs | since_hours, lead_source, limit")
    filters: dict[str, Any] = Field(default_factory=dict, description='{"specialties":["ICU"],"states":["CA"]}')
    recruiter_id: Optional[str] = None
    concurrency_limit: int = Field(default=2, ge=1, le=50)
    auto_refresh: bool = False


class CampaignPatch(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    source_params: Optional[dict[str, Any]] = None
    filters: Optional[dict[str, Any]] = None
    recruiter_id: Optional[str] = None
    concurrency_limit: Optional[int] = Field(default=None, ge=1, le=50)
    auto_refresh: Optional[bool] = None


def campaign_out(db: Session, c: Campaign) -> dict:
    counts = dict(db.execute(select(CampaignLead.status, func.count()).where(CampaignLead.campaign_id == c.id).group_by(CampaignLead.status)).all())
    return {"id": c.id, "name": c.name, "description": c.description, "status": c.status, "source_type": c.source_type,
            "source_params": c.source_params, "filters": c.filters, "recruiter_id": c.recruiter_id,
            "concurrency_limit": c.concurrency_limit, "auto_refresh": c.auto_refresh, "last_refreshed_at": c.last_refreshed_at,
            "created_by": c.created_by, "created_at": c.created_at, "leads": {"total": sum(counts.values()), **counts}}


@router.get("/campaigns", summary="List campaigns with lead counts")
def list_campaigns(status: Optional[str] = None, db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> list[dict]:
    st = select(Campaign).order_by(Campaign.created_at.desc())
    if status:
        st = st.where(Campaign.status == status)
    return [campaign_out(db, c) for c in db.scalars(st)]


@router.post("/campaigns", status_code=201, summary="Create a campaign (per specialty / state / recruiter)")
def create_campaign(body: CampaignIn, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = Campaign(**body.model_dump(), created_by=p.actor)
    db.add(c)
    db.flush()
    audit(db, p.actor, "campaign.create", "campaign", c.id, name=c.name)
    db.commit()
    return campaign_out(db, c)


@router.get("/campaigns/{cid}")
def get_campaign(cid: str, db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> dict:
    c = db.get(Campaign, cid)
    if not c:
        raise HTTPException(404, "Campaign not found")
    return campaign_out(db, c)


@router.patch("/campaigns/{cid}")
def patch_campaign(cid: str, body: CampaignPatch, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Campaign, cid)
    if not c:
        raise HTTPException(404, "Campaign not found")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(c, k, v)
    audit(db, p.actor, "campaign.update", "campaign", c.id)
    db.commit()
    return campaign_out(db, c)


def _make_campaign_action(action: str):
    def endpoint(cid: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
        c = db.get(Campaign, cid)
        if not c:
            raise HTTPException(404, "Campaign not found")
        if c.name == dialer.SYSTEM_CAMPAIGN and action == "stop":
            raise HTTPException(400, "The system campaign cannot be stopped")
        if action in ("start", "resume") and c.status == "completed":
            raise HTTPException(409, "Campaign is completed; create a new one")
        c.status = {"start": "active", "resume": "active", "pause": "paused", "stop": "completed"}[action]
        if action == "stop":
            for l in db.scalars(select(CampaignLead).where(CampaignLead.campaign_id == c.id, CampaignLead.status == "queued")):
                l.status = "cancelled"
        audit(db, p.actor, f"campaign.{action}", "campaign", c.id)
        db.commit()
        return campaign_out(db, c)
    endpoint.__name__ = f"campaign_{action}"
    return endpoint


for _a in ("start", "pause", "resume", "stop"):
    router.add_api_route(f"/campaigns/{{cid}}/{_a}", _make_campaign_action(_a), methods=["POST"],
                         summary=f"{_a.capitalize()} a campaign (dashboard control)")


@router.post("/campaigns/{cid}/refresh", summary="Pull leads from the campaign's JobDiva source now")
def refresh_campaign(cid: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Campaign, cid)
    if not c:
        raise HTTPException(404, "Campaign not found")
    try:
        res = leads.refresh_campaign(db, c, actor=p.actor)
    except (IntegrationError, KeyError) as e:
        raise HTTPException(502, f"JobDiva import failed: {e}")
    audit(db, p.actor, "campaign.refresh", "campaign", c.id, **{k: v for k, v in res.items() if isinstance(v, int)})
    db.commit()
    return res


class LeadRow(BaseModel):
    phone: str
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    state: str = ""
    specialty: str = ""
    jobdiva_candidate_id: Optional[int] = None
    recruiter_email: Optional[str] = None
    source: Literal["hot_lead", "new_applicant", "reengagement", "manual"] = "reengagement"
    lead_source_note: Optional[str] = Field(default=None, description="Wording for 'How did you get my number?' (Scenario 09)")
    consent: bool = False
    consent_date: Optional[str] = None
    consent_source: Optional[str] = None


@router.post("/campaigns/{cid}/leads", summary="Add / import leads (manual or CSV-parsed rows)")
def add_leads(cid: str, rows: list[LeadRow], db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Campaign, cid)
    if not c:
        raise HTTPException(404, "Campaign not found")
    if len(rows) > 5000:
        raise HTTPException(413, "Max 5000 rows per request")
    res = leads.import_rows(db, c, [r.model_dump() for r in rows], p.actor)
    audit(db, p.actor, "campaign.import", "campaign", c.id, **res)
    db.commit()
    return res


@router.get("/campaigns/{cid}/leads", summary="Queue entries for one campaign")
def campaign_leads(cid: str, status: Optional[str] = None, pp: PageParams = Depends(), db: Session = Depends(get_db),
                   _: Principal = Depends(require("recruiter"))) -> dict:
    st = select(CampaignLead).where(CampaignLead.campaign_id == cid).order_by(CampaignLead.priority, CampaignLead.next_attempt_at)
    if status:
        st = st.where(CampaignLead.status == status)
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": l.id, "candidate": {"id": l.candidate.id, "name": l.candidate.full_name, "phone": l.candidate.phone,
                                  "specialty": l.candidate.specialty, "state": l.candidate.state, "consent": l.candidate.has_valid_consent},
        "source": l.source, "status": l.status, "next_attempt_at": l.next_attempt_at, "attempts": l.attempts,
        "last_block_code": l.last_block_code, "last_block_detail": l.last_block_detail} for l in rows]}


@router.delete("/campaigns/{cid}/leads/{lead_id}", summary="Remove a lead from the queue")
def cancel_lead(cid: str, lead_id: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    l = db.get(CampaignLead, lead_id)
    if not l or l.campaign_id != cid:
        raise HTTPException(404, "Lead not found")
    l.status = "cancelled"
    audit(db, p.actor, "lead.cancel", "campaign_lead", l.id)
    db.commit()
    return {"ok": True}


# =========================================================================== candidates & consent
def cand_out(c: Candidate) -> dict:
    return {"id": c.id, "jobdiva_candidate_id": c.jobdiva_candidate_id, "name": c.full_name, "first_name": c.first_name,
            "last_name": c.last_name, "phone": c.phone, "email": c.email, "specialty": c.specialty, "state": c.state,
            "timezone": c.timezone, "recruiter_id": c.recruiter_id, "lead_source": c.lead_source,
            "consent": c.has_valid_consent, "consent_at": c.consent_at, "consent_source": c.consent_source,
            "consent_revoked_at": c.consent_revoked_at, "profile": c.profile, "qualification_tag": c.qualification_tag,
            "last_outcome": c.last_outcome, "last_called_at": c.last_called_at}


@router.get("/candidates", summary="Search candidates")
def list_candidates(q: Optional[str] = None, tag: Optional[str] = None, consent: Optional[bool] = None, pp: PageParams = Depends(),
                    db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> dict:
    st = select(Candidate).order_by(Candidate.updated_at.desc())
    if q:
        like = f"%{q.lower()}%"
        st = st.where(or_(func.lower(Candidate.first_name + " " + Candidate.last_name).like(like), Candidate.phone.like(f"%{q}%"),
                          func.lower(Candidate.email).like(like)))
    if tag:
        st = st.where(Candidate.qualification_tag == tag)
    if consent is not None:
        st = st.where(Candidate.consent.is_(consent))
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [cand_out(c) for c in rows]}


@router.get("/candidates/{cid}")
def get_candidate(cid: str, db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> dict:
    c = db.get(Candidate, cid)
    if not c:
        raise HTTPException(404, "Candidate not found")
    out = cand_out(c)
    out["consent_history"] = [{"kind": r.kind, "source": r.source, "evidence": r.evidence, "obtained_at": r.obtained_at, "recorded_by": r.recorded_by}
                              for r in db.scalars(select(ConsentRecord).where(ConsentRecord.candidate_id == c.id).order_by(ConsentRecord.obtained_at.desc()))]
    return out


class ConsentIn(BaseModel):
    phone: Optional[str] = None
    candidate_id: Optional[str] = None
    source: str = Field(description="Where consent was captured, e.g. 'Application form 2026-03-02'")
    evidence: Optional[str] = Field(default=None, description="Link / reference to the signed consent record")
    obtained_at: Optional[datetime] = None


@router.post("/consent", summary="Record prior written consent for a candidate (manager)")
def record_consent(body: ConsentIn, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    c = db.get(Candidate, body.candidate_id) if body.candidate_id else None
    if c is None and body.phone:
        phone = normalize_phone(body.phone)
        c = db.scalar(select(Candidate).where(Candidate.phone == phone)) if phone else None
    if c is None:
        raise HTTPException(404, "Candidate not found")
    from ..services.dnc import is_dnc
    if is_dnc(db, c.phone):
        raise HTTPException(409, "Number is on the DNC list. Remove it from DNC first (with a reason), then record fresh consent.")
    leads.record_consent(db, c, source=body.source, evidence=body.evidence or "", obtained_at=body.obtained_at, actor=p.actor)
    audit(db, p.actor, "consent.record", "candidate", c.id, source=body.source)
    db.commit()
    return cand_out(c)


class ConsentBulkRow(BaseModel):
    phone: str
    obtained_at: Optional[datetime] = None
    source: str = "bulk import"
    evidence: Optional[str] = None


@router.post("/consent/bulk", summary="Bulk-record consent from Ambe's consent records (manager)")
def consent_bulk(rows: list[ConsentBulkRow], db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    from ..services.dnc import is_dnc
    done = missing = skipped_dnc = 0
    for r in rows:
        phone = normalize_phone(r.phone)
        c = db.scalar(select(Candidate).where(Candidate.phone == phone)) if phone else None
        if c is None:
            missing += 1
        elif is_dnc(db, c.phone):
            skipped_dnc += 1
        else:
            leads.record_consent(db, c, source=r.source, evidence=r.evidence or "", obtained_at=r.obtained_at, actor=p.actor)
            done += 1
    audit(db, p.actor, "consent.bulk", "candidate", None, recorded=done, missing=missing, skipped_dnc=skipped_dnc)
    db.commit()
    return {"recorded": done, "candidate_not_found": missing, "skipped_dnc": skipped_dnc}


# =========================================================================== DNC
class DNCIn(BaseModel):
    phone: str
    reason: str = "added by manager"


class DNCRemove(BaseModel):
    reason: str = Field(min_length=5, description="Mandatory: why is this number being removed from DNC?")


@router.get("/dnc", summary="DNC list")
def list_dnc(q: Optional[str] = None, active: bool = True, pp: PageParams = Depends(), db: Session = Depends(get_db),
             _: Principal = Depends(require("recruiter"))) -> dict:
    st = select(DNCEntry).where(DNCEntry.active.is_(active)).order_by(DNCEntry.added_at.desc())
    if q:
        st = st.where(DNCEntry.phone.like(f"%{q}%"))
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": e.id, "phone": e.phone, "reason": e.reason, "source": e.source, "call_id": e.call_id, "added_by": e.added_by,
        "added_at": e.added_at, "active": e.active, "removed_by": e.removed_by, "removed_at": e.removed_at,
        "removal_reason": e.removal_reason} for e in rows]}


@router.post("/dnc", status_code=201, summary="Add a number to DNC (blocks the very next dial)")
def add_dnc_ep(body: DNCIn, db: Session = Depends(get_db), p: Principal = Depends(require("recruiter"))) -> dict:
    phone = normalize_phone(body.phone)
    if not phone:
        raise HTTPException(422, "Invalid phone number")
    e = add_dnc(db, phone, reason=body.reason, source="manual", actor=p.actor)
    db.commit()
    return {"id": e.id, "phone": e.phone}


@router.post("/dnc/import", summary="Bulk-add numbers to DNC (manager)")
def import_dnc(rows: list[DNCIn], db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    n = bad = 0
    for r in rows:
        phone = normalize_phone(r.phone)
        if not phone:
            bad += 1
            continue
        add_dnc(db, phone, reason=r.reason, source="import", actor=p.actor)
        n += 1
    db.commit()
    return {"added": n, "invalid": bad}


@router.delete("/dnc/{phone}", summary="Remove from DNC - reason required, fully audited (manager). Consent is NOT restored.")
def remove_dnc_ep(phone: str, body: DNCRemove, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    ok = remove_dnc(db, phone, reason=body.reason, actor=p.actor)
    if not ok:
        raise HTTPException(404, "Number is not on the DNC list")
    db.commit()
    return {"removed": True, "note": "Record fresh consent (POST /consent) before this number can be dialled again."}


@router.get("/dnc/audit", summary="Who added/removed which number, when and why")
def dnc_audit(phone: Optional[str] = None, pp: PageParams = Depends(), db: Session = Depends(get_db),
              _: Principal = Depends(require("manager"))) -> dict:
    st = select(DNCAudit).order_by(DNCAudit.at.desc())
    if phone:
        st = st.where(DNCAudit.phone.like(f"%{phone}%"))
    rows, total = paginate(db, st, pp)
    return {"total": total, "page": pp.page, "page_size": pp.page_size, "items": [{
        "id": a.id, "phone": a.phone, "action": a.action, "actor": a.actor, "reason": a.reason, "source": a.source, "at": a.at} for a in rows]}


# =========================================================================== open orders
class OrderIn(BaseModel):
    title: str = Field(description="e.g. 'ICU RN'")
    specialty: Optional[str] = None
    state: str = Field(min_length=2, max_length=2)
    city: Optional[str] = None
    start_date: Optional[str] = "ASAP"
    contract_weeks: int = 13
    shift: Optional[str] = None
    credentials: Optional[str] = None
    active: bool = True


class OrderPatch(BaseModel):
    title: Optional[str] = None
    specialty: Optional[str] = None
    state: Optional[str] = Field(default=None, min_length=2, max_length=2)
    city: Optional[str] = None
    start_date: Optional[str] = None
    contract_weeks: Optional[int] = None
    shift: Optional[str] = None
    credentials: Optional[str] = None
    active: Optional[bool] = None


def order_out(o: OpenOrder) -> dict:
    return {"id": o.id, "title": o.title, "specialty": o.specialty, "state": o.state, "city": o.city, "start_date": o.start_date,
            "contract_weeks": o.contract_weeks, "shift": o.shift, "credentials": o.credentials, "rate": o.rate_display,
            "active": o.active, "jobdiva_job_id": o.jobdiva_job_id, "updated_by": o.updated_by, "updated_at": o.updated_at}


@router.get("/open-orders", summary="Open orders ARIA may mention (takes effect on the very next call)")
def list_orders(active: Optional[bool] = None, db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> dict:
    st = select(OpenOrder).order_by(OpenOrder.state, OpenOrder.title)
    if active is not None:
        st = st.where(OpenOrder.active.is_(active))
    rows = db.scalars(st).all()
    last = max((o.updated_at for o in rows), default=None)
    return {"items": [order_out(o) for o in rows], "last_updated": last,
            "stale": last is None or last < utcnow() - timedelta(days=7)}


@router.post("/open-orders", status_code=201)
def create_order(body: OrderIn, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    d = body.model_dump()
    d["specialty"] = d["specialty"] or d["title"]
    d["state"] = d["state"].upper()
    o = OpenOrder(**d, updated_by=p.actor)
    db.add(o)
    db.flush()
    audit(db, p.actor, "order.create", "open_order", o.id, title=o.title, state=o.state)
    db.commit()
    return order_out(o)


@router.patch("/open-orders/{oid}")
def patch_order(oid: str, body: OrderPatch, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    o = db.get(OpenOrder, oid)
    if not o:
        raise HTTPException(404, "Order not found")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(o, k, v.upper() if k == "state" and v else v)
    o.updated_by = p.actor
    audit(db, p.actor, "order.update", "open_order", o.id, **body.model_dump(exclude_unset=True))
    db.commit()
    return order_out(o)


@router.delete("/open-orders/{oid}", summary="Mark filled/closed (ARIA stops mentioning it immediately)")
def close_order(oid: str, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    o = db.get(OpenOrder, oid)
    if not o:
        raise HTTPException(404, "Order not found")
    o.active, o.updated_by = False, p.actor
    audit(db, p.actor, "order.close", "open_order", o.id)
    db.commit()
    return order_out(o)


@router.put("/open-orders", summary="Monday update: replace the whole list in one call (manager)")
def replace_orders(rows: list[OrderIn], db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    for o in db.scalars(select(OpenOrder).where(OpenOrder.active.is_(True))):
        o.active, o.updated_by = False, p.actor
    for r in rows:
        d = r.model_dump()
        d["specialty"], d["state"] = d["specialty"] or d["title"], d["state"].upper()
        db.add(OpenOrder(**d, updated_by=p.actor))
    audit(db, p.actor, "order.replace_all", "open_order", None, count=len(rows))
    db.commit()
    return {"active": len(rows)}


@router.post("/open-orders/sync-jobdiva", summary="Mirror open JobDiva job orders into ARIA's list (manager)")
def sync_orders(p: Principal = Depends(require("manager"))) -> dict:
    from ..jobs import sync_open_orders_from_jobdiva
    try:
        return sync_open_orders_from_jobdiva(actor=p.actor)
    except IntegrationError as e:
        raise HTTPException(502, f"JobDiva sync failed: {e}")


# =========================================================================== templates
class TemplatePatch(BaseModel):
    subject: Optional[str] = None
    body: str


@router.get("/templates", summary="SMS / e-mail templates ({{first_name}}, {{recruiter_name}}, {{when}}, {{meet_link}}, {{booking_link}} ...)")
def list_templates(db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> list[dict]:
    notifications.seed_templates(db)
    db.commit()
    return [{"key": t.key, "channel": t.channel, "name": t.name, "subject": t.subject, "body": t.body, "updated_by": t.updated_by,
             "updated_at": t.updated_at} for t in db.scalars(select(MessageTemplate).order_by(MessageTemplate.key))]


@router.put("/templates/{key}")
def put_template(key: str, body: TemplatePatch, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    t = db.get(MessageTemplate, key)
    if not t:
        raise HTTPException(404, "Template not found")
    if t.channel == "sms" and "ambe" not in body.body.lower():
        raise HTTPException(422, "SMS templates must identify Ambe Healthcare Staffing")
    t.body, t.updated_by = body.body, p.actor
    if t.channel == "email":
        t.subject = body.subject if body.subject is not None else t.subject
    audit(db, p.actor, "template.update", "template", key)
    db.commit()
    return {"key": t.key, "ok": True, "note": "Opt-out text is appended automatically to every SMS"}


@router.post("/templates/{key}/preview", summary="Render a template with sample data")
def preview_template(key: str, db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> dict:
    t = db.get(MessageTemplate, key)
    if not t:
        raise HTTPException(404, "Template not found")
    sample = {"first_name": "Jane", "recruiter_name": "Alex Rivera", "when": "Tuesday, December 15 at 2:30 PM Eastern",
              "meet_link": "https://meet.google.com/abc-defg-hij", "booking_link": "https://calendly.com/ambe/20min",
              "opt_out": notifications.OPT_OUT_SMS, "specialty": "ICU RN", "states": "CA, OR", "when_phrase": "within one business day",
              "callback_number": "(201) 555-0100"}
    return {"subject": notifications.render(t.subject, sample) if t.subject else None, "body": notifications.render(t.body, sample)}


# =========================================================================== recruiters
class RecruiterIn(BaseModel):
    name: str
    email: str
    calendar_email: Optional[str] = None
    phone: Optional[str] = None
    transfer_number: Optional[str] = Field(default=None, description="RingCentral extension/DID for live transfer")
    jobdiva_user_id: Optional[int] = None
    timezone: str = "America/New_York"
    working_hours: dict[str, list[str]] = Field(
        default_factory=dict, description='{"mon":["09:00","17:00"], ...}; empty = Mon-Fri 9-5 in their time zone')
    meeting_minutes: int = 20
    buffer_minutes: int = 10
    min_notice_minutes: int = 45
    max_days_ahead: int = 10
    max_meetings_per_day: int = 12
    calendly_url: Optional[str] = None
    accepts_bookings: bool = True
    active: bool = True


def rec_out(r: Recruiter) -> dict:
    return {c.name: getattr(r, c.name) for c in Recruiter.__table__.columns}


@router.get("/recruiters")
def list_recruiters(db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> list[dict]:
    return [rec_out(r) for r in db.scalars(select(Recruiter).order_by(Recruiter.name))]


@router.post("/recruiters", status_code=201)
def create_recruiter(body: RecruiterIn, db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    r = Recruiter(**body.model_dump())
    r.email = r.email.lower()
    r.calendar_email = (r.calendar_email or r.email).lower()
    db.add(r)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "Recruiter e-mail already exists")
    audit(db, p.actor, "recruiter.create", "recruiter", r.id)
    db.commit()
    return rec_out(r)


@router.patch("/recruiters/{rid}")
def patch_recruiter(rid: str, body: dict[str, Any], db: Session = Depends(get_db), p: Principal = Depends(require("manager"))) -> dict:
    r = db.get(Recruiter, rid)
    if not r:
        raise HTTPException(404, "Recruiter not found")
    allowed = set(RecruiterIn.model_fields)
    for k, v in body.items():
        if k in allowed:
            setattr(r, k, v)
    audit(db, p.actor, "recruiter.update", "recruiter", r.id, fields=[k for k in body if k in allowed])
    db.commit()
    return rec_out(r)


@router.get("/recruiters/{rid}/availability", summary="Preview the slots ARIA would offer this recruiter's candidates")
def availability(rid: str, tz: str = "America/New_York", db: Session = Depends(get_db), _: Principal = Depends(require("recruiter"))) -> dict:
    from ..services import scheduling
    r = db.get(Recruiter, rid)
    if not r:
        raise HTTPException(404, "Recruiter not found")
    try:
        slots = scheduling.find_slots(db, r, candidate_tz=tz, count=6)
    except scheduling.SchedulingError as e:
        raise HTTPException(502, e.message)
    return {"calendar": r.calendar_email or r.email, "slots": [{"start": s.start, "end": s.end} for s in slots]}


# =========================================================================== settings
@router.get("/settings", summary="Runtime business rules (calling window, frequency limits, concurrency, transfer, recording...)")
def get_settings(db: Session = Depends(get_db), _: Principal = Depends(require("manager"))) -> dict:
    return all_settings(db)


@router.put("/settings", summary="Update one or more settings (admin)")
def put_settings(body: dict[str, Any], db: Session = Depends(get_db), p: Principal = Depends(require("admin"))) -> dict:
    unknown = [k for k in body if k not in DEFAULTS]
    if unknown:
        raise HTTPException(422, f"Unknown settings: {unknown}")
    for k, v in body.items():
        set_setting(db, k, v, p.actor)
    audit(db, p.actor, "settings.update", "settings", None, keys=list(body))
    db.commit()
    return all_settings(db)
