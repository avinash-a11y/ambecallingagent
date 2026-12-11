from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import Call
from app.services import dialer
from tests.conftest import TOOL_HEADERS, next_weekday_utc
from tests.test_e2e import add_lead, dial, post_call, tool


def test_auth_required_and_roles(client, admin_headers):
    assert client.get("/api/v1/calls").status_code == 401
    r = client.post("/api/v1/users", headers=admin_headers, json={"email": "rec@ambe.test", "password": "Recruiter-Pass-1", "role": "recruiter"})
    assert r.status_code == 201
    tok = client.post("/api/v1/auth/login", json={"email": "rec@ambe.test", "password": "Recruiter-Pass-1"}).json()["access_token"]
    rec = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/v1/calls", headers=rec).status_code == 200
    assert client.put("/api/v1/settings", headers=rec, json={"global_concurrency": 9}).status_code == 403
    assert client.post("/api/v1/campaigns", headers=rec, json={"name": "x"}).status_code == 403
    assert client.post("/api/v1/auth/login", json={"email": "rec@ambe.test", "password": "wrong"}).status_code == 401


def test_campaign_lifecycle_and_import(client, db, reg, admin_headers, recruiter):
    c = client.post("/api/v1/campaigns", headers=admin_headers, json={"name": "ICU CA", "concurrency_limit": 2,
                                                                      "filters": {"specialties": ["ICU"]}}).json()
    assert c["status"] == "draft"
    rows = [
        {"phone": "(201) 555-0142", "first_name": "Jane", "last_name": "Doe", "specialty": "ICU RN", "state": "NJ", "consent": True,
         "consent_date": "2026-03-02T10:00:00Z", "consent_source": "web form", "jobdiva_candidate_id": 501},
        {"phone": "not a number", "first_name": "Bad"},
        {"phone": "(201) 555-0143", "first_name": "Sam", "specialty": "ER RN", "state": "NJ", "consent": True},  # filtered (specialty)
        {"phone": "(201) 555-0144", "first_name": "NoConsent", "specialty": "ICU", "state": "NJ"},
    ]
    res = client.post(f"/api/v1/campaigns/{c['id']}/leads", headers=admin_headers, json=rows).json()
    assert res["added"] == 2 and res["invalid_phone"] == 1 and res["filtered_out"] == 1 and res["no_consent"] == 1
    # nothing dials until started
    assert dialer.tick(db, next_weekday_utc(15))["dialed"] == 0
    assert client.post(f"/api/v1/campaigns/{c['id']}/start", headers=admin_headers).json()["status"] == "active"
    assert client.post(f"/api/v1/campaigns/{c['id']}/pause", headers=admin_headers).json()["status"] == "paused"
    assert dialer.tick(db, next_weekday_utc(15))["dialed"] == 0
    client.post(f"/api/v1/campaigns/{c['id']}/resume", headers=admin_headers)
    stats = dialer.tick(db, next_weekday_utc(15))
    assert stats["dialed"] == 1 and stats["blocked"] == 1  # consent-less lead blocked + logged
    calls = client.get("/api/v1/calls", headers=admin_headers).json()
    assert calls["total"] == 2
    blocked = next(x for x in calls["items"] if x["block_code"])
    assert blocked["block_code"] == "no_consent" and blocked["candidate"]["name"] == "NoConsent"


def test_dnc_audit_trail_and_removal_needs_reason(client, db, admin_headers):
    assert client.post("/api/v1/dnc", headers=admin_headers, json={"phone": "201-555-0199", "reason": "asked by email"}).status_code == 201
    assert client.request("DELETE", "/api/v1/dnc/+12015550199", headers=admin_headers, json={"reason": "x"}).status_code == 422
    assert client.request("DELETE", "/api/v1/dnc/+12015550199", headers=admin_headers, json={"reason": "Candidate re-consented in writing"}).status_code == 200
    audit = client.get("/api/v1/dnc/audit", headers=admin_headers).json()["items"]
    assert [a["action"] for a in audit] == ["remove", "add"] and all(a["actor"] == "admin@ambe.test" for a in audit)


def test_open_orders_edit_changes_next_call(client, db, reg, admin_headers, campaign):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    r = tool(client, "get_open_orders", call.id, specialty="ICU", states=["CA"])
    assert r["status"] == "match"
    orders = client.get("/api/v1/open-orders", headers=admin_headers).json()["items"]
    icu = next(o for o in orders if o["title"] == "ICU RN")
    client.delete(f"/api/v1/open-orders/{icu['id']}", headers=admin_headers)  # filled
    assert tool(client, "get_open_orders", call.id, specialty="ICU RN", states=["CA"])["status"] == "no_match"
    client.post("/api/v1/open-orders", headers=admin_headers, json={"title": "Dialysis RN", "state": "tx"})
    assert tool(client, "get_open_orders", call.id, specialty="dialysis", states=["TX"])["orders"][0]["state"] == "TX"


def test_kpis_match_call_database(client, db, reg, admin_headers, campaign, recruiter):
    for i, phone in enumerate(["+12015550201", "+12015550202", "+12015550203"]):
        add_lead(db, campaign, phone=phone, jd=700 + i)
    from app.services.settings import set_setting
    set_setting(db, "global_concurrency", 10)
    db.commit()
    dialer.tick(db, next_weekday_utc(15))
    db.commit()
    calls = db.scalars(select(Call).where(Call.block_code.is_(None)).order_by(Call.to_number)).all()
    s = tool(client, "check_slots", calls[0].id)["slots"][0]["slot_id"]
    tool(client, "book_meeting", calls[0].id, slot_id=s, email="a@example.com")
    post_call(client, calls[0], user_lines=["yes", "ok", "sure"], duration=180)
    post_call(client, calls[1], user_lines=["yes", "no thanks"], duration=60)
    post_call(client, calls[2], user_lines=[], tools=["voicemail_detection"], duration=25)
    k = client.get("/api/v1/kpis", headers=admin_headers).json()
    assert (k["calls_placed"], k["connected"], k["meetings_booked"], k["voicemails"]) == (3, 2, 1, 1)
    assert k["booking_rate"] == 0.5 and k["connect_rate"] == round(2 / 3, 4)
    assert k["avg_call_length_secs"] == 120.0
    detail = client.get(f"/api/v1/calls/{calls[0].id}", headers=admin_headers).json()
    assert detail["outcome"] == "booked" and detail["meeting"]["meet_link"] and detail["handoff"]["call_outcome"] == "booked"
    assert detail["notifications"] and detail["jobdiva_sync_status"] == "synced"
    only_booked = client.get("/api/v1/calls?outcome=booked", headers=admin_headers).json()
    assert only_booked["total"] == 1


def test_test_call_requires_allow_listed_number(client, db, reg, admin_headers):
    r = client.post("/api/v1/calls/test", headers=admin_headers, json={"phone": "+12015550777"})
    assert r.status_code == 403
    client.put("/api/v1/settings", headers=admin_headers, json={"test_numbers": ["+12015550777"]})
    r = client.post("/api/v1/calls/test", headers=admin_headers, json={"phone": "+12015550777"})
    # window depends on wall-clock time: either dialled or cleanly refused by the gate (never a 500)
    assert r.status_code in (200, 409)


def test_templates_must_identify_ambe_and_preview(client, admin_headers):
    ts = client.get("/api/v1/templates", headers=admin_headers).json()
    assert {t["key"] for t in ts} >= {"sms_booking_confirmation", "email_booking_link"}
    assert client.put("/api/v1/templates/sms_booking_link", headers=admin_headers, json={"body": "hi {{first_name}}"}).status_code == 422
    ok = client.put("/api/v1/templates/sms_booking_link", headers=admin_headers,
                    json={"body": "Hi {{first_name}}, Ambe here: {{booking_link}}"})
    assert ok.status_code == 200
    p = client.post("/api/v1/templates/sms_booking_link/preview", headers=admin_headers).json()
    assert "calendly.com" in p["body"] and "Jane" in p["body"]


def test_overview_and_status(client, admin_headers):
    o = client.get("/api/v1/overview", headers=admin_headers).json()
    assert {"today", "live_calls", "queue", "tasks", "open_orders", "integrations"} <= set(o)
    s = client.get("/api/v1/status", headers=admin_headers).json()
    assert s["integrations"]["elevenlabs"] == "mock"


def test_openapi_documents_everything(client):
    spec = client.get("/openapi.json").json()
    assert len(spec["paths"]) > 55


def test_recording_and_transcript_apis(client, db, reg, admin_headers, campaign, monkeypatch):
    add_lead(db, campaign)
    _, call = dial(db, campaign)
    cid = call.id
    # transcript endpoints work regardless of recording settings
    call.transcript = [{"role": "agent", "message": "Hi Jane", "time_in_call_secs": 0}, {"role": "user", "message": "Hello", "time_in_call_secs": 3}]
    call.conversation_id = call.conversation_id or "conv_test"
    db.commit()
    t = client.get(f"/api/v1/calls/{cid}/transcript", headers=admin_headers).json()
    assert [x["message"] for x in t["turns"]] == ["Hi Jane", "Hello"]
    txt = client.get(f"/api/v1/calls/{cid}/transcript?format=text", headers=admin_headers)
    assert "ARIA: Hi Jane" in txt.text and "Candidate: Hello" in txt.text
    # recording is gated, with a clear reason
    r = client.get(f"/api/v1/calls/{cid}/recording", headers=admin_headers).json()
    assert r["available"] is False and r["reason"]
    assert client.get(f"/api/v1/calls/{cid}/audio", headers=admin_headers).status_code == 403
    # enabled + consent -> available; mock ElevenLabs has no audio, which surfaces as 502 not a crash
    from app.config import get_config
    from app.services.settings import set_setting
    monkeypatch.setattr(get_config(), "recording_enabled", True)
    set_setting(db, "recording_enabled", True)
    call.recording_consent = True
    db.commit()
    r = client.get(f"/api/v1/calls/{cid}/recording", headers=admin_headers).json()
    assert r["available"] is True and r["audio_url"].endswith("/audio")
    assert client.get(f"/api/v1/calls/{cid}/audio?download=true", headers=admin_headers).status_code == 502
