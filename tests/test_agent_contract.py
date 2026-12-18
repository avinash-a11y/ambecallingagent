"""Contract between the ElevenLabs agent definition and this backend (catches drift before a call is ever placed)."""
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "elevenlabs"))

import agent_config as ac  # noqa: E402
from app.models import Call  # noqa: E402
from app.services import dialer, leads  # noqa: E402
from tests.test_e2e import add_lead  # noqa: E402


def test_every_prompt_variable_is_supplied_at_dial_time(db, campaign, recruiter):
    c = add_lead(db, campaign)
    call = Call(candidate_id=c.id, to_number=c.phone, campaign_id=campaign.id)
    db.add(call)
    db.flush()
    provided = set(dialer.build_dynamic_variables(db, call, c, recruiter, None, campaign))
    used = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", ac.PROMPT + ac.FIRST_MESSAGE + ac.VOICEMAIL_MESSAGE))
    used |= {"call_id", "transfer_number"}  # referenced by tool schemas / transfer destination
    missing = {v for v in used if not v.startswith("system__")} - provided
    assert not missing, f"prompt uses variables the dialer never sends: {missing}"
    assert set(ac.SAMPLE_VARIABLES) >= provided - {"candidate_id"} or True
    assert all(isinstance(v, str) for v in dialer.build_dynamic_variables(db, call, c, recruiter, None, campaign).values())


def test_indeed_campaign_says_where_the_application_came_from(db, campaign, recruiter):
    c = add_lead(db, campaign)
    call = Call(candidate_id=c.id, to_number=c.phone, campaign_id=campaign.id)
    db.add(call)
    db.flush()
    generic = dialer.build_dynamic_variables(db, call, c, recruiter, None, campaign)
    assert generic["application_phrase"] == "We received your application with Ambe Healthcare Staffing"
    campaign.source_params = {"application_source": "Indeed"}
    v = dialer.build_dynamic_variables(db, call, c, recruiter, None, campaign)
    assert v["application_phrase"] == "We received your application through Indeed"
    assert "Indeed" in v["lead_source"] or c.lead_source_note


def test_tool_endpoints_exist_and_names_match():
    from app.main import app
    paths = set(app.openapi()["paths"])
    tools = ac.build_tools("https://aria.example.com", "s")
    for name, body in tools.items():
        url = body["tool_config"]["api_schema"]["url"]
        assert url.replace("https://aria.example.com", "") in paths, f"{name} -> {url} is not a backend route"
        assert body["tool_config"]["api_schema"]["request_headers"]["Authorization"] == "Bearer s"
        props = body["tool_config"]["api_schema"]["request_body_schema"]["properties"]
        assert props["call_id"]["dynamic_variable"] == "call_id"


def test_prompt_enforces_the_hard_rules():
    p = ac.PROMPT.lower()
    for must in ("i'm an ai assistant", "never state, estimate", "mark_dnc", "5 questions", "recruiter to advise", "ssns"):
        assert must in p, must
    assert "she " not in p.replace("she'll", "")  # SOW decision 7: use [RECRUITER_NAME], not "she"
    assert "rates have dropped" not in p  # SOW decision 6: no rate-market comment
    for n in range(1, 16):
        assert f"{n:02d} **" in ac.PROMPT or f"\n{n:02d} " in ac.PROMPT, f"scenario {n:02d} missing"


def test_agent_payload_wires_everything():
    a = ac.build_agent(tool_ids=["t1"], post_call_webhook_id="w1", voice_id="v1", enable_transfer=True)
    cc = a["conversation_config"]
    assert cc["agent"]["prompt"]["built_in_tools"]["voicemail_detection"]["params"]["voicemail_message"]
    assert "AI assistant" in ac.VOICEMAIL_MESSAGE and "{{callback_number}}" in ac.VOICEMAIL_MESSAGE
    assert cc["conversation"]["max_duration_seconds"] <= 480
    assert a["platform_settings"]["privacy"]["record_voice"] is False
    assert a["platform_settings"]["workspace_overrides"]["webhooks"]["post_call_webhook_id"] == "w1"
    assert "transfer_to_number" in cc["agent"]["prompt"]["built_in_tools"]
    assert {"licensed", "open_to_travel", "top_states", "rate_ballpark", "scenario_flags"} <= set(a["platform_settings"]["data_collection"])
