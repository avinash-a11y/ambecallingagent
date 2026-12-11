"""KPIs for the dashboard + the daily manager e-mail (F13)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..models import Call, Recruiter, User
from . import notifications
from .settings import get_setting


def _ratio(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def kpis(db: Session, start: datetime, end: datetime, *, campaign_id: Optional[str] = None,
         recruiter_id: Optional[str] = None, include_tests: bool = False) -> dict:
    q = select(Call).where(Call.created_at >= start, Call.created_at < end)
    if campaign_id:
        q = q.where(Call.campaign_id == campaign_id)
    if recruiter_id:
        q = q.where(Call.recruiter_id == recruiter_id)
    if not include_tests:
        q = q.where(Call.is_test.is_(False))
    calls = db.scalars(q).all()
    placed = [c for c in calls if c.block_code is None]
    blocked = [c for c in calls if c.block_code is not None]
    connected = [c for c in placed if c.connected]
    booked = [c for c in placed if c.outcome == "booked"]
    tz = ZoneInfo(get_config().default_timezone)
    by_day: dict[str, Counter] = defaultdict(Counter)
    for c in placed:
        d = c.created_at.astimezone(tz).date().isoformat()
        by_day[d]["calls_placed"] += 1
        by_day[d]["connected"] += int(c.connected)
        by_day[d]["booked"] += int(c.outcome == "booked")
    durations = [c.duration_secs for c in connected if c.duration_secs]
    scenario = Counter(f for c in placed for f in (c.scenario_flags or []))
    return {
        "range": {"start": start, "end": end},
        "calls_placed": len(placed),
        "connected": len(connected),
        "connect_rate": _ratio(len(connected), len(placed)),
        "avg_call_length_secs": round(sum(durations) / len(durations), 1) if durations else 0,
        "meetings_booked": len(booked),
        "booking_rate": _ratio(len(booked), len(connected)),  # primary KPI: meetings booked per connected call
        "voicemails": sum(1 for c in placed if c.outcome == "voicemail"),
        "no_answer": sum(1 for c in placed if c.outcome == "no_answer"),
        "callbacks_requested": sum(1 for c in placed if c.outcome == "callback"),
        "escalations": sum(1 for c in placed if c.escalated),
        "opt_outs": sum(1 for c in placed if c.dnc_flag),
        "blocked_by_compliance": len(blocked),
        "blocked_reasons": dict(Counter(c.block_code for c in blocked)),
        "technical_failures": sum(1 for c in placed if c.outcome == "failed"),
        "jobdiva_sync_failures": sum(1 for c in placed if c.jobdiva_sync_status == "failed"),
        "jobdiva_sync_pending": sum(1 for c in placed if c.jobdiva_sync_status == "pending"),
        "calls_over_4_min": sum(1 for d in durations if d > 240),
        "by_outcome": dict(Counter(c.outcome for c in placed if c.outcome)),
        "by_qualification_tag": dict(Counter(c.qualification_tag for c in placed if c.qualification_tag)),
        "by_scenario_flag": dict(scenario),
        "by_day": [{"date": d, **dict(v)} for d, v in sorted(by_day.items())],
    }


def _fmt_secs(s: float) -> str:
    return f"{int(s // 60)}m {int(s % 60)}s"


def send_daily_summary(db: Session, day: Optional[date] = None) -> int:
    tz = ZoneInfo(get_config().default_timezone)
    day = day or (utcnow().astimezone(tz).date() - timedelta(days=1))
    start = datetime.combine(day, time(0, 0), tz).astimezone(timezone.utc)
    k = kpis(db, start, start + timedelta(days=1))
    recipients = list(get_setting(db, "daily_summary_recipients") or [])
    if not recipients:
        recipients = [u.email for u in db.scalars(select(User).where(User.role.in_(("manager", "admin")), User.active.is_(True)))
                      if "@" in u.email and not u.email.endswith(".local")]
    ctx = {"date": day.isoformat(), "calls_placed": k["calls_placed"], "connected": k["connected"],
           "connect_rate": f"{k['connect_rate']:.0%}", "meetings_booked": k["meetings_booked"],
           "booking_rate": f"{k['booking_rate']:.0%}", "voicemails": k["voicemails"], "escalations": k["escalations"],
           "opt_outs": k["opt_outs"], "blocked": k["blocked_by_compliance"],
           "avg_call_length": _fmt_secs(k["avg_call_length_secs"]), "jobdiva_failures": k["jobdiva_sync_failures"]}
    for to in recipients:
        notifications.queue_internal_email(db, "email_daily_summary", to, ctx)
    return len(recipients)
