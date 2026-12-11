"""Background jobs. Pure functions: run by Celery beat (prod) or the in-process loop (dev/small deploys)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .config import get_config
from .db import SessionLocal, utcnow
from .integrations.base import IntegrationError
from .integrations.registry import get_registry
from .models import AppSetting, Call, Campaign, OpenOrder, Recruiter, User
from .services import dialer, leads, notifications, postcall, reports, scheduling
from .services.settings import get_setting

log = logging.getLogger("aria.jobs")


def dialer_tick() -> dict:
    with SessionLocal() as db:
        res = dialer.tick(db)
        db.commit()
        return res


def send_notifications() -> int:
    with SessionLocal() as db:
        n = notifications.process_queue(db)
        db.commit()
        return n


def release_holds() -> int:
    with SessionLocal() as db:
        n = scheduling.expire_holds(db)
        db.commit()
        return n


def retry_jobdiva() -> int:
    with SessionLocal() as db:
        return postcall.retry_pending_syncs(db)


def reconcile_stuck_calls(max_age_min: int = 20) -> int:
    """Calls whose webhook never arrived: ask ElevenLabs for the final state."""
    fixed = 0
    reg = get_registry()
    with SessionLocal() as db:
        cutoff = utcnow() - timedelta(minutes=max_age_min)
        for call in db.scalars(select(Call).where(Call.status.in_(("dialing", "in_progress")), Call.created_at < cutoff,
                                                  Call.block_code.is_(None))).all():
            try:
                conv = reg.elevenlabs.get_conversation(call.conversation_id) if call.conversation_id else None
            except IntegrationError as e:
                log.warning("reconcile %s: %s", call.id, e)
                conv = None
            if conv and conv.get("status") == "done":
                conv.setdefault("conversation_id", call.conversation_id)
                postcall.process_post_call(db, conv)
                fixed += 1
            elif conv and conv.get("status") == "failed":
                dialer.handle_initiation_failure(db, call, "conversation failed")
                fixed += 1
            elif call.created_at < utcnow() - timedelta(minutes=90):
                call.status, call.outcome, call.termination_reason = "failed", "failed", "timed out waiting for post-call webhook"
                call.counts_toward_limit, call.jobdiva_sync_status = False, "skipped"
                dialer.finish_lead(db, call)
                fixed += 1
            db.commit()
    return fixed


def refresh_campaigns() -> int:
    n = 0
    with SessionLocal() as db:
        for c in db.scalars(select(Campaign).where(Campaign.status == "active", Campaign.auto_refresh.is_(True))).all():
            if c.last_refreshed_at and c.last_refreshed_at > utcnow() - timedelta(minutes=int((c.source_params or {}).get("refresh_minutes", 30))):
                continue
            try:
                leads.refresh_campaign(db, c, actor="scheduler")
                db.commit()
                n += 1
            except IntegrationError as e:
                db.rollback()
                log.warning("campaign refresh %s failed: %s", c.id, e)
    return n


def sync_open_orders_from_jobdiva(actor: str = "scheduler") -> dict:
    """Optional (F7): mirror open JobDiva job orders into ARIA's list. Off unless an admin calls it / enables it."""
    with SessionLocal() as db:
        jobs = get_registry().jobdiva.open_jobs()
        seen, created, updated = set(), 0, 0
        for j in jobs:
            if not j.state:
                continue
            o = db.scalar(select(OpenOrder).where(OpenOrder.jobdiva_job_id == j.jobdiva_id))
            if o is None:
                o = OpenOrder(jobdiva_job_id=j.jobdiva_id, title=j.title or j.specialty, specialty=j.specialty or j.title, state=j.state)
                db.add(o)
                created += 1
            else:
                updated += 1
            o.title, o.specialty, o.state, o.city = j.title or o.title, j.specialty or o.specialty, j.state, j.city or None
            o.start_date, o.contract_weeks, o.shift, o.credentials = j.start_date or None, j.contract_weeks, j.shift or None, j.credentials or None
            o.active, o.updated_by = True, actor
            seen.add(j.jobdiva_id)
        for o in db.scalars(select(OpenOrder).where(OpenOrder.jobdiva_job_id.is_not(None), OpenOrder.active.is_(True))).all():
            if o.jobdiva_job_id not in seen:
                o.active, o.updated_by = False, actor  # filled/closed in JobDiva -> ARIA stops mentioning it
        db.commit()
        return {"created": created, "updated": updated, "deactivated_missing": True}


def _marker(db, key: str) -> str:
    row = db.get(AppSetting, key)
    return row.value if row else ""


def _set_marker(db, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def daily_cron() -> list[str]:
    """Idempotent: daily summary at the configured ET hour; Monday open-orders reminder at 7am ET."""
    done = []
    tz = ZoneInfo(get_config().default_timezone)
    now = utcnow().astimezone(tz)
    with SessionLocal() as db:
        if now.hour >= int(get_setting(db, "daily_summary_hour_et")) and _marker(db, "_last_daily_summary") != now.date().isoformat():
            reports.send_daily_summary(db)
            _set_marker(db, "_last_daily_summary", now.date().isoformat())
            done.append("daily_summary")
        if now.weekday() == 0 and now.hour >= 7 and _marker(db, "_last_monday_reminder") != now.date().isoformat():
            last = db.scalar(select(OpenOrder.updated_at).order_by(OpenOrder.updated_at.desc()).limit(1))
            stale_days = int(get_setting(db, "open_orders_stale_days"))
            if last is None or last < utcnow() - timedelta(days=stale_days - 1):
                for u in db.scalars(select(User).where(User.role.in_(("manager", "admin")), User.active.is_(True))).all():
                    if "@" in u.email and not u.email.endswith(".local"):
                        notifications.queue_internal_email(db, "email_open_orders_reminder", u.email,
                                                           {"last_updated": last.date().isoformat() if last else "never"})
                done.append("monday_reminder")
            _set_marker(db, "_last_monday_reminder", now.date().isoformat())
        db.commit()
    return done


# name -> (callable, interval seconds)
SCHEDULE = {
    "dialer_tick": (dialer_tick, 15),
    "send_notifications": (send_notifications, 20),
    "release_holds": (release_holds, 60),
    "retry_jobdiva": (retry_jobdiva, 60),
    "reconcile_stuck_calls": (reconcile_stuck_calls, 120),
    "refresh_campaigns": (refresh_campaigns, 300),
    "daily_cron": (daily_cron, 900),
}
