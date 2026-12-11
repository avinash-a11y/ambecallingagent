"""SMS (RingCentral) + e-mail (Gmail) notifications with editable templates (F12)."""
from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_config
from ..db import utcnow
from ..integrations.base import IntegrationError, log
from ..integrations.google import ics_invite
from ..integrations.registry import get_registry
from ..models import Call, Candidate, MessageTemplate, Meeting, Notification, Recruiter
from . import tz as tzs
from .dnc import is_dnc
from .settings import get_setting

OPT_OUT_SMS = "Reply STOP to opt out."
MAX_ATTEMPTS = 5

DEFAULT_TEMPLATES: dict[str, dict[str, Any]] = {
    "sms_booking_confirmation": {
        "channel": "sms", "name": "SMS - booking confirmation", "subject": None,
        "body": "Hi {{first_name}}, this is Ambe Healthcare Staffing. You're booked with {{recruiter_name}} on {{when}}. "
                "Join: {{meet_link}} {{opt_out}}",
    },
    "sms_booking_link": {
        "channel": "sms", "name": "SMS - booking link (no slot fit)", "subject": None,
        "body": "Hi {{first_name}}, Ambe Healthcare Staffing here. Pick a time that suits you for a 20-minute call with a "
                "recruiter: {{booking_link}} {{opt_out}}",
    },
    "sms_callback_confirmation": {
        "channel": "sms", "name": "SMS - callback confirmation", "subject": None,
        "body": "Hi {{first_name}}, Ambe Healthcare Staffing: a recruiter will call you {{when_phrase}}. "
                "Need to change it? Call us at {{callback_number}}. {{opt_out}}",
    },
    "email_booking_confirmation": {
        "channel": "email", "name": "Email - booking confirmation",
        "subject": "Your call with {{recruiter_name}} — {{when}}",
        "body": "Hi {{first_name}},\n\nThanks for speaking with ARIA, Ambe Healthcare Staffing's AI assistant. "
                "Your 20-minute call with {{recruiter_name}} is booked:\n\n  When: {{when}}\n  Join: {{meet_link}}\n\n"
                "{{recruiter_name}} will have your preferences ({{specialty}}, {{states}}) in front of them.\n"
                "Need to reschedule? Just reply to this email.\n\nAmbe Healthcare Staffing\nJoint Commission Certified · Women-Owned Minority Certified",
    },
    "email_booking_link": {
        "channel": "email", "name": "Email - booking link (no slot fit)",
        "subject": "Pick a time to talk with an Ambe recruiter",
        "body": "Hi {{first_name}},\n\nThanks for your time today. None of the times we discussed worked, so here is a link "
                "to choose your own slot for a 20-minute call with a recruiter:\n\n  {{booking_link}}\n\n"
                "A recruiter will also follow up within 24 hours.\n\nAmbe Healthcare Staffing",
    },
    "email_callback_confirmation": {
        "channel": "email", "name": "Email - callback confirmation",
        "subject": "A recruiter will call you {{when_phrase}}",
        "body": "Hi {{first_name}},\n\nAs requested, an Ambe Healthcare Staffing recruiter will call you {{when_phrase}}.\n"
                "If you'd rather be reached another way, reply to this email.\n\nAmbe Healthcare Staffing",
    },
    "email_hot_lead_alert": {
        "channel": "email", "name": "Email - HOT LEAD alert (to recruiter)",
        "subject": "HOT LEAD — {{candidate_name}} asked for a recruiter now",
        "body": "{{candidate_name}} ({{phone}}) asked to speak with a person.\nBest number/time: {{best_time}}\n"
                "Specialty: {{specialty}} · States: {{states}}\n\nPromised callback within one business day.\n"
                "Summary: {{summary}}\nDashboard: {{dashboard_url}}",
    },
    "email_daily_summary": {
        "channel": "email", "name": "Email - daily summary (to managers)",
        "subject": "ARIA daily summary — {{date}}",
        "body": "ARIA daily summary for {{date}}\n\nCalls placed: {{calls_placed}}\nConnected: {{connected}} ({{connect_rate}})\n"
                "Meetings booked: {{meetings_booked}} ({{booking_rate}} of connected)\nVoicemails: {{voicemails}}\n"
                "Escalations: {{escalations}}\nOpt-outs: {{opt_outs}}\nBlocked by compliance: {{blocked}}\n"
                "Avg call length: {{avg_call_length}}\nJobDiva sync failures: {{jobdiva_failures}}\n",
    },
    "email_open_orders_reminder": {
        "channel": "email", "name": "Email - Monday open-orders reminder",
        "subject": "Reminder: update ARIA's open orders before this week's campaigns",
        "body": "Open orders were last updated {{last_updated}}. ARIA only mentions roles on this list, so please review it "
                "before the week's calls start.\n{{dashboard_url}}",
    },
}


def seed_templates(db: Session) -> None:
    for key, t in DEFAULT_TEMPLATES.items():
        if db.get(MessageTemplate, key) is None:
            db.add(MessageTemplate(key=key, channel=t["channel"], name=t["name"], subject=t["subject"], body=t["body"]))
    db.flush()


def render(text: str, ctx: dict[str, Any]) -> str:
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: str(ctx.get(m.group(1), "") or ""), text).strip()


def _template(db: Session, key: str) -> MessageTemplate:
    t = db.get(MessageTemplate, key)
    if t is None:
        seed_templates(db)
        t = db.get(MessageTemplate, key)
    return t


def _ctx(db: Session, c: Candidate, r: Optional[Recruiter], m: Optional[Meeting] = None, **extra) -> dict[str, Any]:
    tz = tzs.candidate_timezones(c.phone, c.state, c.timezone)[0]
    p = c.profile or {}
    ctx: dict[str, Any] = {
        "first_name": c.first_name or "there", "candidate_name": c.full_name, "phone": c.phone,
        "recruiter_name": r.name if r else "an Ambe recruiter", "specialty": c.specialty or "your specialty",
        "states": ", ".join(p.get("top_states") or []) or "your preferred states",
        "callback_number": get_config().company_callback_number or "our main line",
        "opt_out": OPT_OUT_SMS, "company": get_config().company_name,
        "dashboard_url": get_config().public_base_url,
    }
    if m:
        ctx["when"] = tzs.spoken_time(m.start_utc, tz)
        ctx["meet_link"] = m.meet_link or "(link in your calendar invite)"
    ctx.update(extra)
    return ctx


def _enqueue(db: Session, *, key: str, to: str, ctx: dict, call: Optional[Call], candidate: Optional[Candidate],
             from_address: Optional[str] = None, attachments: Optional[list] = None) -> Notification:
    t = _template(db, key)
    body = render(t.body, ctx)
    if t.channel == "sms":
        if "STOP" not in body.upper():
            body = f"{body} {OPT_OUT_SMS}"
        if "ambe" not in body.lower():
            body = f"Ambe Healthcare Staffing: {body}"
    n = Notification(call_id=call.id if call else None, candidate_id=candidate.id if candidate else None, channel=t.channel,
                     template_key=key, to_address=to, from_address=from_address,
                     subject=render(t.subject, ctx) if t.subject else None, body=body, attachments=attachments or [])
    db.add(n)
    db.flush()
    return n


def queue_booking_confirmation(db: Session, call: Call, meeting: Meeting) -> list[Notification]:
    c, r = db.get(Candidate, call.candidate_id), db.get(Recruiter, meeting.recruiter_id)
    ctx = _ctx(db, c, r, meeting)
    out = [_enqueue(db, key="sms_booking_confirmation", to=c.phone, ctx=ctx, call=call, candidate=c)]
    if c.email:
        ics = ics_invite(uid=meeting.ical_uid or f"{meeting.id}@ambe-aria", start=meeting.start_utc, end=meeting.end_utc,
                         summary=meeting.title or "Ambe discovery call", description="Discovery call with an Ambe recruiter",
                         organizer=r.calendar_email or r.email, attendee=c.email, location=meeting.meet_link or "")
        out.append(_enqueue(db, key="email_booking_confirmation", to=c.email, ctx=ctx, call=call, candidate=c,
                            from_address=r.calendar_email or r.email,
                            attachments=[{"filename": "invite.ics", "mime": "text/calendar", "content_b64": base64.b64encode(ics).decode()}]))
    return out


def queue_booking_link(db: Session, call: Call, link: str, channel: str = "both") -> list[Notification]:
    c = db.get(Candidate, call.candidate_id)
    r = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    ctx = _ctx(db, c, r, booking_link=link)
    out = []
    if channel in ("sms", "both"):
        out.append(_enqueue(db, key="sms_booking_link", to=c.phone, ctx=ctx, call=call, candidate=c))
    if channel in ("email", "both") and c.email:
        out.append(_enqueue(db, key="email_booking_link", to=c.email, ctx=ctx, call=call, candidate=c,
                            from_address=(r.calendar_email or r.email) if r else None))
    return out


def queue_callback_confirmation(db: Session, call: Call, when_phrase: str) -> list[Notification]:
    c = db.get(Candidate, call.candidate_id)
    r = db.get(Recruiter, call.recruiter_id) if call.recruiter_id else None
    ctx = _ctx(db, c, r, when_phrase=when_phrase)
    out = [_enqueue(db, key="sms_callback_confirmation", to=c.phone, ctx=ctx, call=call, candidate=c)]
    if c.email:
        out.append(_enqueue(db, key="email_callback_confirmation", to=c.email, ctx=ctx, call=call, candidate=c,
                            from_address=(r.calendar_email or r.email) if r else None))
    return out


def queue_internal_email(db: Session, key: str, to: str, ctx: dict, call: Optional[Call] = None) -> Notification:
    ctx = {"dashboard_url": get_config().public_base_url, **ctx}
    return _enqueue(db, key=key, to=to, ctx=ctx, call=call, candidate=None,
                    from_address=get_config().system_email_sender or None)


def process_queue(db: Session, limit: int = 50) -> int:
    reg = get_registry()
    rows = db.scalars(select(Notification).where(Notification.status == "queued").order_by(Notification.created_at).limit(limit)).all()
    sent = 0
    for n in rows:
        try:
            if n.channel == "sms":
                if is_dnc(db, n.to_address):
                    n.status, n.error = "skipped", "Recipient is on the DNC list"
                    continue
                n.provider_id = reg.sms.send_sms(n.to_address, n.body)
            else:
                sender = n.from_address or get_config().system_email_sender or "no-reply@ambe.local"
                recruiter = db.scalar(select(Recruiter).where((Recruiter.calendar_email == sender) | (Recruiter.email == sender)))
                n.provider_id = reg.gmail.send(
                    from_email=sender, to=n.to_address, subject=n.subject or "", body=n.body, attachments=n.attachments or None,
                    from_name=f"{recruiter.name} | {get_config().company_name}" if recruiter else get_config().company_name,
                )
            n.status, n.sent_at, n.error = "sent", utcnow(), None
            sent += 1
        except IntegrationError as e:
            n.attempts += 1
            n.error = str(e)[:500]
            if not e.retryable or n.attempts >= MAX_ATTEMPTS:
                n.status = "failed"
            log.warning("notification %s failed (%s): %s", n.id, n.template_key, e)
        finally:
            db.flush()
    return sent
