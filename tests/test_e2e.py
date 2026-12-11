import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.integrations.elevenlabs import sign_webhook
from app.models import Call, CampaignLead, Candidate, DNCEntry, Meeting, Task
from app.services import dialer, leads
from tests.conftest import TOOL_HEADERS, next_weekday_utc

PHONE = "+12015550142"


def add_lead(db, campaign, phone=PHONE, **kw):
    c = leads.upsert_candidate(db, phone=phone, first_name=kw.get("first", "Jane"), last_name="Doe", state="NJ", specialty="ICU RN",
                               email=kw.get("email", ""), jobdiva_id=kw.get("jd", 9001), consent=True,
                               consent_at=datetime.now(timezone.utc) - timedelta(days=10), consent_source="test")
    dialer.enqueue(db, campaign, c, source=kw.get("source", "reengagement"))
    db.commit()
    return c


def tool(client, name, call_id, **body):
    r = client.post(f"/api/v1/tools/{name}", json={"call_id": call_id, **body}, headers=TOOL_HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def post_call(client, call, *, user_lines, tools=(), duration=200, extracted=None):
    transcript = [{"role": "agent", "message": "Hi, may I speak with Jane?"}]
    transcript += [{"role": "user", "message": m} for m in user_lines]
    transcript += [{"role": "agent", "message": "ok", "tool_calls": [{"tool_name": t} for t in tools]}] if tools else []
    payload = {"type": "post_call_transcription", "event_timestamp": 1, "data": {
        "agent_id": "a", "conversation_id": call.conversation_id, "status": "done", "transcript": transcript,
        "metadata": {"call_duration_secs": duration, "start_time_unix_secs": int(datetime.now(timezone.utc).timestamp()) - duration},
        "analysis": {"transcript_summary": "Candidate is an ICU RN open to CA/OR.",
                     "data_collection_results": {k: {"value": v} for k, v in (extracted or {}).items()}},
        "conversation_initiation_client_data": {"dynamic_variables": {"call_id": call.id}}}}
    raw = json.dumps(payload).encode()
    return client.post("/api/v1/webhooks/elevenlabs", content=raw,
                       headers={"ElevenLabs-Signature": sign_webhook(raw, "whsec_test"), "content-type": "application/json"})


def dial(db, campaign, phone=PHONE, now=None):
    stats = dialer.tick(db, now or next_weekday_utc(15))
    db.commit()
    return stats, db.scalar(select(Call).where(Call.to_number == phone, Call.block_code.is_(None)).order_by(Call.created_at.desc()))


def test_full_booking_flow(client, db, reg, campaign, recruiter):
    add_lead(db, campaign)
    stats, call = dial(db, campaign)
    assert stats["dialed"] == 1 and call.conversation_id.startswith("mock_conv_")

    # ElevenLabs got everything ARIA needs as dynamic variables
    dv = reg.elevenlabs.calls[0]["dynamic_variables"]
    assert dv["first_name"] == "Jane" and dv["call_id"] == call.id and dv["recruiter_name"] == "Alex Rivera"

    # in-call: capture, match orders, offer + book
    tool(client, "record_call_data", call.id, licensed=True, open_to_travel=True, top_states=["CA", "OR"], start_date="in a month",
         rate_ballpark="$2,000-2,300", assignment_status="available", shift="Nights", scenario_flags=["enthusiastic", "rate_concern"])
    orders = tool(client, "get_open_orders", call.id, specialty="ICU", states=["CA"])
    assert orders["status"] == "match" and orders["orders"][0]["state"] == "CA" and orders["orders"][0]["pay"] == "Recruiter to advise"
    assert not any("$" in json.dumps(o) for o in orders["orders"])

    slots = tool(client, "check_slots", call.id)
    assert slots["status"] == "ok" and len(slots["slots"]) == 2
    booked = tool(client, "book_meeting", call.id, slot_id=slots["slots"][0]["slot_id"], email="jane@example.com")
    assert booked["status"] == "booked" and "jane@example.com" in booked["message"]

    m = db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "confirmed"))
    assert m and (m.end_utc - m.start_utc) == timedelta(minutes=20) and m.meet_link
    assert db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "held")) is None  # other slot released
    ev = next(iter(reg.calendar.events.values()))
    assert "Discovery Call with Jane Doe" in ev["summary"] and "jane@example.com" in ev["attendees"]
    assert "CA, OR" in ev["description"] and "$2,000-2,300" in ev["description"]

    # SMS + e-mail went out (BackgroundTasks)
    assert reg.sms.sent and "Alex Rivera" in reg.sms.sent[0]["text"] and "STOP" in reg.sms.sent[0]["text"]
    assert reg.gmail.sent and reg.gmail.sent[0]["from"] == "alex@ambe.test" and reg.gmail.sent[0]["attachments"]

    # retry is idempotent -> same meeting, no duplicate event
    again = tool(client, "book_meeting", call.id, slot_id=slots["slots"][0]["slot_id"], email="jane@example.com")
    assert again["status"] == "booked" and len(reg.calendar.events) == 1

    # post-call webhook
    r = post_call(client, call, user_lines=["Yes this is Jane", "ICU yes", "CA or OR"], duration=210)
    assert r.status_code == 200 and r.json()["ok"]
    db.expire_all()
    call = db.get(Call, call.id)
    assert call.outcome == "booked" and call.connected and call.qualification_tag == "Hot Lead"  # enthusiastic flag
    assert call.jobdiva_sync_status == "synced" and len(reg.jobdiva.notes) == 1
    note = reg.jobdiva.notes[0]["text"]
    assert "BOOKED" in note and "CA, OR" in note and "Nights" in note and "$2,000-2,300" in note and "rate_concern" in note
    assert call.handoff["meeting"]["recruiter"] == "Alex Rivera"
    assert db.get(CampaignLead, call.campaign_lead_id).status == "done"

    # duplicate delivery from ElevenLabs is ignored
    assert post_call(client, call, user_lines=["x"]).json().get("duplicate") is True


def test_webhook_rejects_bad_signature(client):
    r = client.post("/api/v1/webhooks/elevenlabs", content=b"{}", headers={"ElevenLabs-Signature": "t=1,v0=bad"})
    assert r.status_code == 401


def test_tools_require_secret(client):
    assert client.post("/api/v1/tools/get_open_orders", json={"call_id": "x", "specialty": "ICU"}).status_code == 401


def test_no_double_booking_across_calls(client, db, reg, campaign, recruiter):
    from app.services.settings import set_setting
    set_setting(db, "global_concurrency", 10)
    campaign.concurrency_limit = 10
    db.commit()
    for i in range(6):
        add_lead(db, campaign, phone=f"+120155501{i:02d}", jd=9100 + i)
    dialer.tick(db, next_weekday_utc(15), max_calls=10)
    db.commit()
    calls = db.scalars(select(Call).where(Call.block_code.is_(None))).all()
    assert len(calls) == 6
    # all six ask for slots at the same moment, then everybody grabs "their first slot"
    offered = {c.id: tool(client, "check_slots", c.id) for c in calls}
    results = [tool(client, "book_meeting", cid, slot_id=o["slots"][0]["slot_id"], email=f"c{i}@example.com")
               for i, (cid, o) in enumerate(offered.items())]
    assert all(r["status"] == "booked" for r in results)
    starts = [m.start_utc for m in db.scalars(select(Meeting).where(Meeting.status == "confirmed"))]
    assert len(starts) == len(set(starts)) == 6  # distinct slots, no overlaps
    srt = sorted(starts)
    assert all(b - a >= timedelta(minutes=30) for a, b in zip(srt, srt[1:]))  # 20-min meeting + 10-min buffer


def test_slot_taken_returns_alternatives(client, db, reg, campaign, recruiter):
    add_lead(db, campaign, phone="+12015550101", jd=1)
    add_lead(db, campaign, phone="+12015550102", jd=2)
    dialer.tick(db, next_weekday_utc(15))
    db.commit()
    a, b = db.scalars(select(Call).order_by(Call.created_at)).all()
    start = tool(client, "check_slots", a.id)["slots"][0]
    assert tool(client, "book_meeting", a.id, slot_id=start["slot_id"], email="a@example.com")["status"] == "booked"
    # B tries the same instant by ISO time -> refused with fresh alternatives, no calendar event created
    r = tool(client, "book_meeting", b.id, start_iso=start["start_iso"], email="b@example.com")
    assert r["status"] == "slot_taken" and r["alternatives"]
    assert len(reg.calendar.events) == 1


def test_calendar_failure_falls_back_cleanly(client, db, reg, campaign, recruiter):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    slots = tool(client, "check_slots", call.id)
    reg.calendar.fail_create = True
    r = tool(client, "book_meeting", call.id, slot_id=slots["slots"][0]["slot_id"], email="jane@example.com")
    assert r["status"] == "calendar_unavailable"
    assert db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "confirmed")) is None
    reg.calendar.fail_create = False
    link = tool(client, "send_booking_link", call.id, channel="both", email="jane@example.com")
    assert link["status"] == "sent" and "calendly.com/ambe/20min" in reg.sms.sent[-1]["text"]
    assert db.scalar(select(Task).where(Task.call_id == call.id, Task.type == "booking_link_followup"))


def test_opt_out_tool_blocks_next_dial_immediately(client, db, reg, campaign):
    c = add_lead(db, campaign)
    _, call = dial(db, campaign)
    assert tool(client, "mark_dnc", call.id, reason="asked not to be called")["status"] == "dnc_recorded"
    assert db.scalar(select(DNCEntry).where(DNCEntry.phone == PHONE, DNCEntry.active.is_(True)))
    # even a re-queued lead can never be dialled
    dialer.enqueue(db, campaign, db.get(Candidate, c.id), source="manual")
    db.commit()
    stats = dialer.tick(db, next_weekday_utc(15, days_ahead=10))
    db.commit()
    assert stats["dialed"] == 0
    post_call(client, call, user_lines=["please don't call me again"])
    db.expire_all()
    assert db.get(Call, call.id).outcome == "dnc" and db.get(Call, call.id).qualification_tag == "Disqualified"


def test_opt_out_safety_net_when_aria_forgets_tool(client, db, reg, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    post_call(client, call, user_lines=["hello", "stop calling me and take me off your list"])
    db.expire_all()
    assert db.get(Call, call.id).outcome == "dnc"
    assert db.scalar(select(DNCEntry).where(DNCEntry.phone == PHONE, DNCEntry.active.is_(True)))


def test_voicemail_retry_in_48h_then_stops(client, db, reg, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    post_call(client, call, user_lines=[], tools=["voicemail_detection"], duration=25)
    db.expire_all()
    call = db.get(Call, call.id)
    assert call.outcome == "voicemail" and call.voicemail and not call.connected
    lead = db.get(CampaignLead, call.campaign_lead_id)
    assert lead.status == "queued" and lead.next_attempt_at - call.ended_at >= timedelta(hours=47)
    # not dialled before the 48h mark ...
    stats = dialer.tick(db, call.ended_at + timedelta(hours=10))
    assert stats["dialed"] == 0
    # ... but is after it (next weekday-window)
    later = next_weekday_utc(15, days_ahead=3)
    later = max(later, call.ended_at + timedelta(hours=49)).replace(hour=15)
    stats = dialer.tick(db, later)
    db.commit()
    assert stats["dialed"] == 1
    second = db.scalar(select(Call).where(Call.id != call.id, Call.to_number == PHONE, Call.block_code.is_(None)))
    post_call(client, second, user_lines=[], tools=["voicemail_detection"], duration=20)
    db.expire_all()
    assert db.get(CampaignLead, second.campaign_lead_id).status == "done"  # 2 calls/7d reached -> no 3rd attempt


def test_bad_time_callback_redials_at_requested_time(client, db, reg, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    when = (next_weekday_utc(18, days_ahead=2)).astimezone(timezone(timedelta(hours=-5))).isoformat()
    r = tool(client, "request_callback", call.id, reason="bad_time", callback_time_iso=when)
    assert r["status"] == "scheduled"
    post_call(client, call, user_lines=["I'm at work", "call tomorrow afternoon"], duration=40)
    db.expire_all()
    assert db.get(Call, call.id).outcome == "callback"
    sys_lead = db.scalar(select(CampaignLead).where(CampaignLead.is_callback.is_(True), CampaignLead.status == "queued"))
    assert sys_lead and sys_lead.priority == 0
    assert dialer.tick(db, sys_lead.next_attempt_at - timedelta(hours=1))["dialed"] == 0
    assert dialer.tick(db, sys_lead.next_attempt_at + timedelta(minutes=1))["dialed"] == 1


def test_human_now_escalation(client, db, reg, campaign, recruiter):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    r = tool(client, "request_callback", call.id, reason="human_now", best_number="2015550199", note="after 5pm")
    assert r["status"] == "escalated"
    post_call(client, call, user_lines=["can I speak to a person"], duration=45)
    db.expire_all()
    call = db.get(Call, call.id)
    assert call.outcome == "escalated" and call.qualification_tag == "Hot Lead"
    t = db.scalar(select(Task).where(Task.call_id == call.id, Task.type == "urgent_callback"))
    assert t and t.priority == "urgent" and t.recruiter_id == recruiter.id
    assert any("HOT LEAD" in (m["subject"] or "") for m in reg.gmail.sent)
    assert any(n["task"] and "HOT LEAD" in n["text"] for n in reg.jobdiva.notes)


def test_unmatched_specialty_creates_new_order_alert(client, db, reg, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    r = tool(client, "get_open_orders", call.id, specialty="Dialysis", states=["TX"])
    assert r["status"] == "no_match" and "Never invent" in r["message"]
    post_call(client, call, user_lines=["hi", "dialysis nurse"], duration=100)
    db.expire_all()
    assert db.scalar(select(Task).where(Task.call_id == call.id, Task.type == "new_order_alert"))


def test_on_assignment_creates_contract_end_followup_and_hot_tag(client, db, reg, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    end = (datetime.now(timezone.utc) + timedelta(days=40)).date().isoformat()
    tool(client, "record_call_data", call.id, licensed=True, open_to_travel=True, assignment_status="on_assignment", contract_end_date=end)
    post_call(client, call, user_lines=["yes", "on assignment until " + end], duration=150)
    db.expire_all()
    t = db.scalar(select(Task).where(Task.call_id == call.id, Task.type == "contract_end"))
    assert t and abs((t.due_at.date() - (datetime.fromisoformat(end).date() - timedelta(days=28))).days) <= 1
    assert db.get(Call, call.id).qualification_tag == "Hot Lead"  # "future pipeline - hot"


def test_jobdiva_outage_is_retried(client, db, reg, campaign):
    from app.services import postcall
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    reg.jobdiva.fail_notes = True
    post_call(client, call, user_lines=["yes", "ok"], duration=100)
    db.expire_all()
    assert db.get(Call, call.id).jobdiva_sync_status == "pending" and not reg.jobdiva.notes
    reg.jobdiva.fail_notes = False
    assert postcall.retry_pending_syncs(db) == 1
    db.expire_all()
    assert db.get(Call, call.id).jobdiva_sync_status == "synced" and len(reg.jobdiva.notes) == 1


def test_technical_dial_failure_does_not_count_against_limits(client, db, reg, campaign):
    from app.integrations.base import IntegrationError
    add_lead(db, campaign)
    reg.elevenlabs.fail_next = IntegrationError("sip trunk down", retryable=True)
    stats = dialer.tick(db, next_weekday_utc(15))
    db.commit()
    assert stats["failed"] == 1
    call = db.scalar(select(Call))
    assert call.outcome == "failed" and call.counts_toward_limit is False
    lead = db.scalar(select(CampaignLead))
    assert lead.status == "queued"  # retried shortly


def test_priority_callbacks_first(client, db, reg, campaign):
    from app.services.settings import set_setting
    set_setting(db, "global_concurrency", 10)
    db.commit()
    add_lead(db, campaign, phone="+12015550111", jd=1, source="reengagement")
    add_lead(db, campaign, phone="+12015550112", jd=2, source="new_applicant")
    add_lead(db, campaign, phone="+12015550113", jd=3, source="hot_lead")
    cb = leads.upsert_candidate(db, phone="+12015550114", first_name="Cb", state="NJ", jobdiva_id=4, consent=True,
                                consent_at=datetime.now(timezone.utc) - timedelta(days=3), consent_source="t")
    dialer.enqueue(db, campaign, cb, source="callback", is_callback=True)
    db.commit()
    dialer.tick(db, next_weekday_utc(15), max_calls=10)
    db.commit()
    order = [c.to_number for c in db.scalars(select(Call).order_by(Call.created_at, Call.id))]
    assert order[:4] == ["+12015550114", "+12015550113", "+12015550112", "+12015550111"]


def test_compliance_block_is_logged_and_never_dialed(client, db, reg, campaign):
    c = leads.upsert_candidate(db, phone="+12015550150", first_name="No", state="NJ", jobdiva_id=5)  # no consent
    dialer.enqueue(db, campaign, c)
    db.commit()
    stats = dialer.tick(db, next_weekday_utc(15))
    db.commit()
    assert stats["blocked"] == 1 and not reg.elevenlabs.calls
    blocked = db.scalar(select(Call).where(Call.block_code == "no_consent"))
    assert blocked and blocked.outcome == "blocked"


def test_dashboard_test_call_sandbox(client, db, reg):
    """ElevenLabs 'Test AI agent' passes call_id='test-call'; tools must still work against an isolated test call."""
    body = {"call_id": "test-call", "conversation_id": "conv_dash_1"}
    r = client.post("/api/v1/tools/get_open_orders", headers=TOOL_HEADERS, json={**body, "specialty": "ICU", "states": ["CA"]}).json()
    assert r["status"] == "match"
    s = client.post("/api/v1/tools/check_slots", headers=TOOL_HEADERS, json=body).json()
    assert s["status"] == "ok" and len(s["slots"]) == 2
    b = client.post("/api/v1/tools/book_meeting", headers=TOOL_HEADERS, json={**body, "slot_id": s["slots"][0]["slot_id"], "email": "jane.test@example.com"}).json()
    assert b["status"] == "booked"
    from app.models import Call
    from sqlalchemy import select
    calls = db.scalars(select(Call).where(Call.conversation_id == "conv_dash_1")).all()
    assert len(calls) == 1 and calls[0].is_test and calls[0].counts_toward_limit is False
    # an unknown non-placeholder id is still rejected
    assert client.post("/api/v1/tools/check_slots", headers=TOOL_HEADERS, json={"call_id": "nope", "conversation_id": "x"}).json()["status"] == "unknown_call"
