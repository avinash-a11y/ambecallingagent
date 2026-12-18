"""Call simulator: end-to-end calls before a phone line is attached to ARIA.

When ``SimulatedElevenLabs`` is the active dialer client, every placed call is played out here instead of ringing a
phone.  The script goes through the SAME code paths as a real call:

  1. in-call tools (``call_tools``: record_call_data, check_slots, book_meeting, request_callback, ...),
     exactly what ElevenLabs would invoke over HTTP during the conversation;
  2. a post-call webhook payload in ElevenLabs' format (transcript with tool calls, analysis, data collection),
     stored as a ``WebhookEvent`` (source ``simulator``) and run through ``postcall.process_post_call``;
  3. the background hand-off: JobDiva sync + notification queue (SMS / e-mail confirmations).

So the dashboard shows the call, transcript, captured profile, meeting, tasks, notifications and KPIs exactly as it
will for real calls.  Simulated calls carry ``simulated=True`` and never count toward the 7-day call limits.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import utcnow
from ..integrations.base import log
from ..models import Call, Candidate, WebhookEvent
from . import call_tools, dialer, notifications, postcall
from .settings import get_setting

SCENARIOS = ("booked", "callback", "voicemail", "not_interested", "human_now", "no_answer")
MIX = ("booked", "booked", "callback", "voicemail", "not_interested", "human_now")


def pick_scenario(db: Session, requested: Optional[str] = None) -> str:
    choice = (requested or get_setting(db, "simulated_outcome") or "booked").strip().lower()
    if choice in SCENARIOS:
        return choice
    done = db.scalar(select(func.count()).select_from(Call).where(Call.simulated.is_(True))) or 0
    return MIX[done % len(MIX)]


class _Script:
    """Builds an ElevenLabs-shaped transcript while calling the real tool functions."""

    def __init__(self, db: Session, call: Call):
        self.db, self.call, self.turns, self.t = db, call, [], 0

    def say(self, role: str, message: str, secs: int = 4) -> None:
        self.turns.append({"role": role, "message": message, "time_in_call_secs": self.t, "tool_calls": [], "tool_results": []})
        self.t += secs

    def tool(self, name: str, params: dict[str, Any], result: dict) -> dict:
        self.turns.append({
            "role": "agent", "message": None, "time_in_call_secs": self.t,
            "tool_calls": [{"tool_name": name, "type": "webhook", "params_as_json": json.dumps(params)}],
            "tool_results": [{"tool_name": name, "type": "webhook", "is_error": False, "result_value": json.dumps(result, default=str)}],
        })
        self.t += 1
        return result

    # real tool calls --------------------------------------------------------
    def record(self, **data) -> dict:
        return self.tool("record_call_data", data, call_tools.record_call_data(self.db, self.call, data))

    def check_slots(self, **kw) -> dict:
        return self.tool("check_slots", kw, call_tools.check_slots(self.db, self.call, **kw))

    def book(self, slot_id: str, email: str) -> dict:
        out, _ = call_tools.book(self.db, self.call, slot_id=slot_id, start_iso=None, email=email)
        return self.tool("book_meeting", {"slot_id": slot_id, "email": email}, out)

    def callback(self, **kw) -> dict:
        out = call_tools.request_callback(self.db, self.call, reason=kw["reason"], callback_time_iso=kw.get("callback_time_iso"),
                                          best_number=kw.get("best_number"), note=kw.get("note", ""))
        return self.tool("request_callback", kw, out)

    def follow_up(self, **kw) -> dict:
        out = call_tools.schedule_follow_up(self.db, self.call, follow_up_type=kw["follow_up_type"], note=kw.get("note", ""),
                                            contract_end_date=kw.get("contract_end_date"), specialty=kw.get("specialty"))
        return self.tool("schedule_follow_up", kw, out)

    def end(self, reason: str) -> None:
        self.tool("end_call", {"reason": reason}, {"status": "success"})


def _next_business_morning(tz: str) -> datetime:
    d = utcnow().astimezone(ZoneInfo(tz)) + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.replace(hour=10, minute=0, second=0, microsecond=0)


def _play(db: Session, call: Call, cand: Candidate, scenario: str) -> tuple[list[dict], dict, str]:
    """Returns (transcript, data_collection_results, summary)."""
    s = _Script(db, call)
    first = cand.first_name or "there"
    spec = cand.specialty or "ICU RN"
    state = (cand.state or "NJ").upper()[:2]
    tz = call_tools.cand_tz(cand)
    email = cand.email or f"{first.lower()}.{(cand.last_name or 'candidate').lower()}@example.com"
    dc: dict[str, Any] = {}

    if scenario == "voicemail":
        s.say("agent", f"Hi, may I please speak with {first}?")
        s.tool("voicemail_detection", {"reason": "answering machine greeting"}, {"status": "voicemail_left"})
        return s.turns, dc, f"Reached {first}'s voicemail and left ARIA's callback message."

    s.say("agent", f"Hi, may I please speak with {first}?")
    s.say("user", "Yes, speaking.")
    s.say("agent", f"Hi {first}, this is ARIA, an AI assistant from Ambe Healthcare Staffing. We received your application, "
                   "so thank you for applying! We'd love to set you up with a quick call with one of our recruiters. "
                   "Do you have two minutes for a few quick questions?", 9)

    if scenario == "callback":
        s.say("user", "I'm at work right now, can you call me tomorrow morning?")
        when = _next_business_morning(tz)
        s.record(scenario_flags=["bad_time"])
        out = s.callback(reason="bad_time", callback_time_iso=when.isoformat(), note="Asked for a call tomorrow morning")
        s.say("agent", f"No problem at all. I'll call you back {out.get('spoken', 'tomorrow morning')}. Have a great day!")
        s.end("callback scheduled")
        return s.turns, {"best_time_to_connect": {"value": "tomorrow morning"}}, f"{first} was at work and asked for a callback tomorrow morning."

    s.say("user", "Sure, go ahead.")
    s.say("agent", "Are you currently looking for a new role or travel assignment?")

    if scenario == "not_interested":
        s.say("user", "Not right now, I just started a permanent job.")
        s.record(looking_for_role=False, assignment_status="unknown", scenario_flags=["not_interested"], question_count=1)
        s.say("agent", "Congratulations! Would it be alright if a recruiter reaches out in the future if something comes up?")
        s.say("user", "Yes, that's fine.")
        s.follow_up(follow_up_type="future_contact_ok", note="Started a permanent job; OK to contact in future")
        s.say("agent", f"Thanks {first}, have a great day!")
        s.end("not looking")
        return s.turns, {"looking_for_role": {"value": False}}, f"{first} is not looking right now (new permanent job); OK to contact later."

    s.say("user", "Yes, I am.")
    s.record(looking_for_role=True, assignment_status="available", question_count=1)
    s.say("agent", f"And your specialty is {spec}, is that right?")
    s.say("user", "Yes, that's right.")
    s.record(specialty=spec, question_count=2)
    s.say("agent", f"How many years of experience do you have as a {spec}?")
    s.say("user", "About five years.")
    s.record(years_experience=5, question_count=3)
    s.say("agent", "Are you currently licensed, and in which state or states?")
    s.say("user", f"Yes, I have a compact licence, home state {state}.")
    s.record(licensed=True, licensed_states=[state], question_count=4)
    s.say("agent", "When would you be available to start an assignment?")
    s.say("user", "In about two weeks.")
    s.record(availability="in about two weeks", question_count=5)
    dc = {"looking_for_role": {"value": True}, "years_experience": {"value": 5}, "licensed": {"value": True},
          "licensed_states": {"value": state}, "availability": {"value": "in about two weeks"}}

    if scenario == "human_now":
        s.say("user", "Honestly, can I just talk to a recruiter today?")
        s.record(scenario_flags=["human_now", "hot_lead"])
        s.callback(reason="human_now", best_number=cand.phone, note="Wants to speak with a recruiter today")
        s.say("agent", "Absolutely. A recruiter will call you within one business day. Thanks so much!")
        s.end("escalated to recruiter")
        return s.turns, dc, f"{first} ({spec}, 5 yrs, licensed {state}) asked to speak with a recruiter now; escalated."

    # booked
    s.say("agent", "Thank you, that's really helpful. What day and time usually works best for a quick 20-minute call?")
    s.say("user", "Mornings are best.")
    s.record(best_time_to_connect="weekday mornings")
    dc["best_time_to_connect"] = {"value": "weekday mornings"}
    slots = s.check_slots(part_of_day="morning")
    if not slots.get("slots"):
        slots = s.check_slots()
    if slots.get("slots"):
        pick = slots["slots"][0]
        s.say("agent", f"I have {pick['spoken']}" + (f" or {slots['slots'][1]['spoken']}" if len(slots["slots"]) > 1 else "")
              + ". Which works better?")
        s.say("user", "The first one.")
        s.say("agent", "Should I send the invite to the e-mail on your application?")
        s.say("user", f"Yes, {email}.")
        out = s.book(pick["slot_id"], email)
        if out.get("status") == "booked":
            s.say("agent", f"Perfect. You're booked with {out['recruiter_name']} on {out['when']}. You'll get a calendar invite "
                           f"at {email}. Thanks again for applying with Ambe, {first}!", 7)
            s.end("meeting booked")
            return s.turns, dc, f"{first} ({spec}, 5 yrs, licensed {state}, available in two weeks) booked a recruiter call for {out['when']}."
    # no slot / no recruiter -> recruiter callback
    s.callback(reason="follow_up", note="No calendar slot available during the call")
    s.say("agent", "A recruiter will reach out within one business day to set up a time. Thank you!")
    s.end("callback promised")
    return s.turns, dc, f"{first} qualified but no slot was available; recruiter callback promised."


def complete_call(db: Session, call: Call, scenario: Optional[str] = None) -> dict:
    """Play the call and run the full post-call pipeline. Returns {"scenario", "outcome"}."""
    scenario = pick_scenario(db, scenario)
    cand = db.get(Candidate, call.candidate_id)
    call.simulated, call.counts_toward_limit = True, False
    if scenario == "no_answer":
        dialer.handle_initiation_failure(db, call, "no-answer (simulated)")
        call.counts_toward_limit = False
        db.commit()
        return {"scenario": scenario, "outcome": call.outcome}

    call.status, call.connected = "in_progress", True
    db.flush()
    transcript, dc, summary = _play(db, call, cand, scenario)
    db.flush()
    duration = max(8, transcript[-1]["time_in_call_secs"] + 3) if transcript else 8
    data = {
        "agent_id": "simulated", "conversation_id": call.conversation_id, "status": "done", "transcript": transcript,
        "metadata": {"start_time_unix_secs": int(time.time()) - duration, "call_duration_secs": duration,
                     "termination_reason": "simulated call", "simulated": True},
        "analysis": {"call_successful": "success" if scenario == "booked" else "unknown", "transcript_summary": summary,
                     "data_collection_results": dc, "evaluation_criteria_results": {}},
        "conversation_initiation_client_data": {"dynamic_variables": {"call_id": call.id}},
    }
    payload = {"type": "post_call_transcription", "event_timestamp": int(time.time()), "data": data}
    ev = WebhookEvent(source="simulator", event_type="post_call_transcription",
                      dedupe_key=f"{call.conversation_id}:post_call_transcription", payload=payload)
    db.add(ev)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        ev = None
    postcall.process_post_call(db, data)
    if ev is not None:
        ev.status, ev.processed_at = "processed", utcnow()
    db.commit()
    # background hand-off, same as the real webhook route
    try:
        postcall.sync_to_jobdiva(db, call)
        db.commit()
        notifications.process_queue(db)
        db.commit()
    except Exception:  # noqa: BLE001 - the sweeper jobs retry both
        db.rollback()
        log.exception("simulated hand-off failed for call %s", call.id)
    return {"scenario": scenario, "outcome": call.outcome}
