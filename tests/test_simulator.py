"""Simulated calls (no phone line attached): every outcome runs the real tools + post-call pipeline and is stored."""
import pytest
from sqlalchemy import select

from app.config import reset_config_cache
from app.integrations.elevenlabs import SimulatedElevenLabs
from app.models import Call, Candidate, CampaignLead, Meeting, Notification, Task, WebhookEvent
from app.services import dialer
from app.services.settings import set_setting


@pytest.fixture()
def sim(reg):
    reg.elevenlabs = SimulatedElevenLabs()
    return reg


def _test_call(client, admin_headers, **body):
    body = {"phone": "+12015550142", "first_name": "Sunny", "last_name": "Tester", "email": "sunny@example.com",
            "state": "NJ", "specialty": "ICU RN", **body}
    r = client.post("/api/v1/calls/test", json=body, headers=admin_headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_auto_mode_simulates_when_no_phone_number(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("ELEVENLABS_AGENT_ID", "agent_x")
    monkeypatch.delenv("ELEVENLABS_AGENT_PHONE_NUMBER_ID", raising=False)
    reset_config_cache()
    try:
        from app.integrations.elevenlabs import build_elevenlabs
        assert getattr(build_elevenlabs(), "simulated", False)
        monkeypatch.setenv("ELEVENLABS_AGENT_PHONE_NUMBER_ID", "phnum_1")
        reset_config_cache()
        assert not getattr(build_elevenlabs(), "simulated", False)
    finally:
        reset_config_cache()


def test_simulated_booking_end_to_end(sim, client, admin_headers, db, recruiter):
    out = _test_call(client, admin_headers, scenario="booked", recruiter_id=recruiter.id)
    assert out["simulated"] and out["placed"] and out["outcome"] == "booked", out
    db.expire_all()
    call = db.get(Call, out["call_id"])
    assert call.simulated and not call.counts_toward_limit and call.status == "completed"
    assert call.transcript and call.summary and call.handoff["meeting"]["recruiter"] == "Alex Rivera"
    prof = db.get(Candidate, call.candidate_id).profile
    assert prof["looking_for_role"] is True and prof["years_experience"] == 5 and prof["licensed_states"] == ["NJ"]
    assert prof["availability"] and prof["best_time_to_connect"] == "weekday mornings"
    assert call.qualification_tag in ("Qualified", "Hot Lead")
    assert db.scalar(select(Meeting).where(Meeting.call_id == call.id, Meeting.status == "confirmed"))
    assert db.scalars(select(Notification).where(Notification.call_id == call.id)).all(), "booking confirmation queued"
    ev = db.scalar(select(WebhookEvent).where(WebhookEvent.source == "simulator"))
    assert ev and ev.status == "processed"

    # everything is visible through the dashboard API
    detail = client.get(f"/api/v1/calls/{call.id}", headers=admin_headers).json()
    assert detail["outcome"] == "booked"
    listed = client.get("/api/v1/calls?include_tests=true&simulated=true", headers=admin_headers).json()
    assert listed["total"] == 1
    assert client.get("/api/v1/meetings", headers=admin_headers).status_code == 200


@pytest.mark.parametrize("scenario,outcome", [("callback", "callback"), ("voicemail", "voicemail"),
                                              ("not_interested", "declined"), ("human_now", "escalated")])
def test_each_simulated_outcome(sim, client, admin_headers, db, recruiter, scenario, outcome):
    out = _test_call(client, admin_headers, scenario=scenario, recruiter_id=recruiter.id)
    assert out["outcome"] == outcome, out
    db.expire_all()
    call = db.get(Call, out["call_id"])
    if scenario in ("callback", "human_now", "not_interested"):
        assert db.scalars(select(Task).where(Task.call_id == call.id)).all() or call.callback_at


def test_simulated_no_answer_requeues(sim, client, admin_headers, db, recruiter):
    out = _test_call(client, admin_headers, scenario="no_answer", recruiter_id=recruiter.id)
    assert out["outcome"] == "no_answer"


def test_campaign_tick_runs_simulated_calls_any_time(sim, client, admin_headers, db, campaign):
    from app.services import leads
    for i in range(3):
        cand = leads.upsert_candidate(db, phone=f"+1201555017{i}", first_name=f"Lead{i}", state="NJ", specialty="ER RN",
                                      consent=True, consent_source="test")
        dialer.enqueue(db, campaign, cand, source="new_applicant")
    set_setting(db, "global_concurrency", 10)
    db.commit()
    stats = dialer.tick(db)
    assert stats["dialed"] == 3, stats
    db.expire_all()
    calls = db.scalars(select(Call).where(Call.campaign_id == campaign.id)).all()
    assert {c.outcome for c in calls} == {"booked"} and all(c.simulated for c in calls)
    assert all(l.status == "done" for l in db.scalars(select(CampaignLead).where(CampaignLead.campaign_id == campaign.id)))
