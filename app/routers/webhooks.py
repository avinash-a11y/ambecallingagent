"""Inbound webhooks: ElevenLabs post-call events and RingCentral inbound-SMS (STOP -> DNC)."""
from __future__ import annotations

import json
import re
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import SessionLocal, get_db, utcnow
from ..integrations.base import log
from ..integrations.elevenlabs import verify_webhook_signature
from ..models import Call, WebhookEvent
from ..security import Principal, require
from ..services import dialer, notifications, postcall
from ..services.dnc import add_dnc
from ..services.tz import normalize_phone

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])

STOP_RE = re.compile(r"^\s*(stop|stopall|unsubscribe|cancel|end|quit|opt[\s-]?out)\b", re.I)


def _post_process(call_id: str) -> None:
    """Background: JobDiva handoff (<2 min SLA) + flush notifications (recruiter alerts etc.)."""
    with SessionLocal() as db:
        call = db.get(Call, call_id)
        if call:
            postcall.sync_to_jobdiva(db, call)
            db.commit()
        notifications.process_queue(db)
        db.commit()


def handle_event(db: Session, event_type: str, data: dict) -> Optional[str]:
    """Returns call id to post-process in background (or None)."""
    if event_type == "post_call_transcription":
        call = postcall.process_post_call(db, data)
        return call.id if call else None
    if event_type == "call_initiation_failure":
        call = postcall.find_call(db, data)
        if call and call.status in ("dialing", "in_progress"):
            meta = (data.get("metadata") or {})
            body = meta.get("body") or {}
            reason = str(data.get("failure_reason") or body.get("sip_status_code") or body.get("status") or meta.get("type") or "unknown")
            dialer.handle_initiation_failure(db, call, reason)
        return None
    return None  # post_call_audio etc.: acknowledged, nothing to do (recordings only with consent)


@router.post("/elevenlabs", summary="ElevenLabs post-call webhook (HMAC-signed)")
async def elevenlabs_webhook(request: Request, bg: BackgroundTasks, db: Session = Depends(get_db),
                             elevenlabs_signature: Optional[str] = Header(default=None, alias="ElevenLabs-Signature")):
    cfg = get_config()
    raw = await request.body()
    if cfg.elevenlabs_webhook_secret:
        if not verify_webhook_signature(raw, elevenlabs_signature or "", cfg.elevenlabs_webhook_secret, cfg.elevenlabs_webhook_tolerance_secs):
            raise HTTPException(401, "Invalid signature")
    elif cfg.is_prod:
        raise HTTPException(503, "ELEVENLABS_WEBHOOK_SECRET not configured")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Invalid JSON")
    etype = payload.get("type", "unknown")
    data = payload.get("data") or {}
    dedupe = f"{data.get('conversation_id', 'na')}:{etype}"
    ev = WebhookEvent(source="elevenlabs", event_type=etype, dedupe_key=dedupe, payload=payload)
    db.add(ev)
    try:
        db.commit()
    except IntegrityError:  # ElevenLabs retried a delivery we already have
        db.rollback()
        existing = db.scalar(select(WebhookEvent).where(WebhookEvent.source == "elevenlabs", WebhookEvent.dedupe_key == dedupe))
        if existing and existing.status == "processed":
            return {"ok": True, "duplicate": True}
        ev = existing
    try:
        call_id = handle_event(db, etype, data)
        ev.status, ev.processed_at, ev.error = "processed", utcnow(), None
        db.commit()
        if call_id:
            bg.add_task(_post_process, call_id)
    except Exception as e:  # noqa: BLE001 - never 5xx (ElevenLabs disables webhooks after repeated failures)
        db.rollback()
        log.exception("webhook processing failed")
        ev = db.get(WebhookEvent, ev.id)
        ev.status, ev.error = "failed", repr(e)[:1000]
        db.commit()
        return {"ok": False, "stored": True, "error": "processing failed; stored for replay"}
    return {"ok": True}


@router.post("/events/{event_id}/replay", summary="Re-run a stored webhook (admin)")
def replay(event_id: str, bg: BackgroundTasks, db: Session = Depends(get_db), _: Principal = Depends(require("admin"))):
    ev = db.get(WebhookEvent, event_id)
    if not ev:
        raise HTTPException(404, "No such event")
    call_id = None
    data = ev.payload.get("data") or {}
    if ev.event_type == "post_call_transcription":
        call = postcall.process_post_call(db, data, force=True)
        call_id = call.id if call else None
    else:
        handle_event(db, ev.event_type, data)
    ev.status, ev.processed_at, ev.error = "processed", utcnow(), None
    db.commit()
    if call_id:
        bg.add_task(_post_process, call_id)
    return {"ok": True}


@router.get("/events", summary="Recent webhook deliveries (admin)")
def list_events(status: Optional[str] = None, limit: int = 50, db: Session = Depends(get_db), _: Principal = Depends(require("admin"))):
    q = select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(min(limit, 200))
    if status:
        q = q.where(WebhookEvent.status == status)
    return [{"id": e.id, "source": e.source, "type": e.event_type, "status": e.status, "error": e.error,
             "received_at": e.received_at, "processed_at": e.processed_at} for e in db.scalars(q)]


@router.post("/ringcentral/sms", summary="RingCentral inbound-SMS subscription webhook (STOP -> DNC)")
async def ringcentral_sms(request: Request, response: Response, db: Session = Depends(get_db),
                          validation_token: Optional[str] = Header(default=None, alias="Validation-Token"),
                          verification_token: Optional[str] = Header(default=None, alias="Verification-Token")):
    # RingCentral handshake: echo the Validation-Token header when the subscription is created.
    if validation_token:
        response.headers["Validation-Token"] = validation_token
        return {}
    expected = get_config().ringcentral_webhook_token
    if expected and verification_token != expected:
        raise HTTPException(401, "Bad verification token")
    try:
        payload = await request.json()
    except ValueError:
        return {}
    body = payload.get("body") or {}
    text = body.get("subject") or body.get("text") or ""
    frm = (body.get("from") or {}).get("phoneNumber") or body.get("from") if isinstance(body.get("from"), (dict, str)) else None
    if isinstance(frm, dict):
        frm = frm.get("phoneNumber")
    phone = normalize_phone(frm) if frm else None
    if phone and STOP_RE.match(text or ""):
        add_dnc(db, phone, reason=f"SMS opt-out: {text[:40]}", source="sms_stop", actor="ringcentral")
        db.commit()
        return {"ok": True, "dnc": True}
    return {"ok": True}
