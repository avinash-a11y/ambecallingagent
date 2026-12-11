"""Internal Do-Not-Call list. Opt-outs take effect immediately (F3)."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import Candidate, CampaignLead, ConsentRecord, DNCAudit, DNCEntry
from .tz import normalize_phone


def is_dnc(db: Session, phone: str) -> bool:
    return db.scalar(select(DNCEntry.id).where(DNCEntry.phone == phone, DNCEntry.active.is_(True)).limit(1)) is not None


def add_dnc(
    db: Session, phone: str, *, reason: str = "", source: str = "manual",
    actor: str = "system", call_id: Optional[str] = None,
) -> DNCEntry:
    e164 = normalize_phone(phone) or phone
    existing = db.scalar(select(DNCEntry).where(DNCEntry.phone == e164, DNCEntry.active.is_(True)))
    if existing:
        return existing
    entry = DNCEntry(phone=e164, reason=reason[:300], source=source, added_by=actor, call_id=call_id)
    db.add(entry)
    db.add(DNCAudit(phone=e164, action="add", actor=actor, reason=reason[:300], source=source))
    # revoke consent + cancel everything queued for this number, right now
    cands = db.scalars(select(Candidate).where(Candidate.phone == e164)).all()
    now = utcnow()
    for c in cands:
        c.consent_revoked_at = now
        db.add(ConsentRecord(candidate_id=c.id, kind="revoked", source=source, evidence=reason, recorded_by=actor))
        db.execute(
            update(CampaignLead)
            .where(CampaignLead.candidate_id == c.id, CampaignLead.status.in_(("queued", "dialing")))
            .values(status="cancelled", last_block_code="dnc", last_block_detail="Opted out / on DNC")
        )
    db.flush()
    return entry


def remove_dnc(db: Session, phone: str, *, reason: str, actor: str) -> bool:
    e164 = normalize_phone(phone) or phone
    entries = db.scalars(select(DNCEntry).where(DNCEntry.phone == e164, DNCEntry.active.is_(True))).all()
    if not entries:
        return False
    now = utcnow()
    for e in entries:
        e.active = False
        e.removed_at = now
        e.removed_by = actor
        e.removal_reason = reason[:300]
    db.add(DNCAudit(phone=e164, action="remove", actor=actor, reason=reason[:300], source="manual"))
    db.flush()
    # NOTE: removal does NOT restore consent; a fresh consent record is required to dial again.
    return True
