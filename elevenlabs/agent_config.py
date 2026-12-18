"""ARIA agent definition for ElevenLabs Agents: tools, agent config, analysis (data collection + evaluation).

Pure functions -> JSON payloads. ``provision_agent.py`` sends them; ``--dry-run`` / ``--validate`` just print/check them.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).parent
PROMPT = (HERE / "prompt.md").read_text()

FIRST_MESSAGE = "Hi, may I please speak with {{first_name}}?"  # Manual 4.1 Step 1; AI disclosure is the very next utterance

# Voicemail (Manual Scenario 07 intent: ~20 seconds, AI disclosure, Ambe callback number, opt-out line).
# >>> Replace with the Manual's exact approved wording if it differs. <<<
VOICEMAIL_MESSAGE = (
    "Hi {{first_name}}, this is ARIA, an AI assistant from Ambe Healthcare Staffing. We'd love to set up a quick call "
    "for you with one of our recruiters about nursing opportunities. Please call us back at {{callback_number}} whenever it's "
    "convenient. If you'd prefer we don't call again, just let us know. Thanks, and have a great day."
)

SAMPLE_VARIABLES = {
    "call_id": "test-call", "candidate_id": "test-candidate", "recruiter_id": "", "first_name": "Jane", "candidate_name": "Jane Doe",
    "specialty": "ICU RN", "candidate_email": "jane.test@example.com", "candidate_state": "NJ", "recruiter_name": "Test Recruiter",
    "lead_source": "you applied to Ambe Healthcare Staffing through Indeed",
    "application_phrase": "We received your application through Indeed", "campaign_name": "Test", "callback_number": "(201) 555-0100",
    "is_callback": "false", "callback_context": "", "candidate_timezone": "America/New_York", "current_local_time": "Monday, January 05, 2026 10:00 AM",
    "known_profile": "none yet", "transfer_number": "", "live_transfer_available": "false",
}

LITERAL = lambda t, desc=None, **kw: {"type": t, **({"description": desc} if desc else {}), **kw}  # noqa: E731


def _ids() -> dict[str, Any]:
    """Injected by ElevenLabs, hidden from the LLM: our call id + the conversation id."""
    return {
        "call_id": {"type": "string", "dynamic_variable": "call_id"},
        "conversation_id": {"type": "string", "dynamic_variable": "system__conversation_id"},
    }


def _tool(name: str, description: str, path: str, props: dict[str, Any], required: list[str], *, base_url: str,
          secret: str, timeout: int = 10, sound: bool = False) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "type": "webhook",
        "name": name,
        "description": description,
        "response_timeout_secs": timeout,
        "api_schema": {
            "url": f"{base_url.rstrip('/')}/api/v1/tools/{path}",
            "method": "POST",
            "content_type": "application/json",
            "request_headers": {"Authorization": f"Bearer {secret}"},
            "request_body_schema": {"type": "object", "required": required, "properties": {**_ids(), **props}},
        },
    }
    if sound:
        cfg["tool_call_sound"] = "typing"
        cfg["tool_call_sound_behavior"] = "auto"
    return {"tool_config": cfg}


def build_tools(base_url: str, secret: str) -> dict[str, dict[str, Any]]:
    kw = {"base_url": base_url, "secret": secret}
    S = LITERAL
    return {
        "record_call_data": _tool(
            "record_call_data",
            "Save what the candidate told you and any scenario flags. Call it every time you learn something (licensed, open to travel, "
            "assignment status, contract end date, top states, start date, the candidate's OWN rate words, shift, certifications, concerns) "
            "and to report how many questions you've asked. Never include a rate you made up.",
            "record_call_data",
            {
                "looking_for_role": S("boolean", "Currently looking for a new role or assignment"),
                "licensed": S("boolean", "Currently licensed in the specialty"),
                "licensed_states": {"type": "array", "description": "States where they hold a licence, as 2-letter codes (add 'compact' as a concern if they have a compact licence)", "items": {"type": "string", "description": "Two-letter US state code"}},
                "availability": S("string", "When they are available to start an assignment, in their words"),
                "best_time_to_connect": S("string", "Best day/time to connect with the recruiter, in their words"),
                "open_to_travel": S("boolean", "Open to travel assignments"),
                "assignment_status": S("string", "available, on_assignment or unknown", enum=["available", "on_assignment", "unknown"]),
                "contract_end_date": S("string", "YYYY-MM-DD if on assignment"),
                "top_states": {"type": "array", "description": "1-2 preferred states as 2-letter codes", "items": {"type": "string", "description": "Two-letter US state code"}},
                "start_date": S("string", "When they want to start, in their words"),
                "rate_ballpark": S("string", "Weekly take-home the CANDIDATE stated, in their words"),
                "shift": S("string", "Shift preference, e.g. nights"),
                "certifications": S("string", "e.g. BLS, ACLS"),
                "years_experience": S("integer", "Years of experience if volunteered"),
                "specialty": S("string", "Specialty if different from the one on file"),
                "email": S("string", "Confirmed e-mail"),
                "concerns": S("string", "Concerns or notable preferences for the recruiter"),
                "scenario_flags": {"type": "array", "description": "Scenario flags that apply", "items": {"type": "string", "description": "One scenario flag", "enum": [
                    "hot_lead", "enthusiastic", "future_pipeline_hot", "on_assignment", "taking_a_break", "not_interested", "rate_concern",
                    "bad_time", "human_now", "who_is_ambe", "comparison_shopper", "specialty_not_in_orders", "licensing_question",
                    "benefits_question", "no_slot_fit", "past_bad_experience", "wrong_number", "future_contact_ok"]}},
                "question_count": S("integer", "Number of questions you have asked so far (max 5)"),
            }, [], timeout=8, **kw),
        "get_open_orders": _tool(
            "get_open_orders",
            "Look up Ambe's CURRENT open travel orders for the candidate's specialty and preferred states. Only mention roles this returns "
            "(max 2, title + state only). Never mention pay.",
            "get_open_orders",
            {"specialty": S("string", "Candidate specialty, e.g. ICU, ER, OR, Med-Surg, Telemetry, NICU, Oncology, Pediatrics"),
             "states": {"type": "array", "description": "Preferred states as 2-letter codes", "items": {"type": "string", "description": "Two-letter US state code"}}},
            ["specialty"], timeout=8, **kw),
        "check_slots": _tool(
            "check_slots",
            "Get two real, currently-free 20-minute slots on the assigned recruiter's calendar (held for a few minutes). Offer both "
            "conversationally. Call again with preferred_date / part_of_day if the candidate wants another day or time.",
            "check_slots",
            {"preferred_date": S("string", "YYYY-MM-DD in the candidate's local time, only if they asked for a specific day"),
             "part_of_day": S("string", "morning, afternoon or evening", enum=["morning", "afternoon", "evening"])},
            [], timeout=15, sound=True, **kw),
        "book_meeting": _tool(
            "book_meeting",
            "Book the slot the candidate chose (creates the Google Calendar event with a Meet link, sends invite + text). Use the slot_id "
            "returned by check_slots. Requires the candidate's confirmed e-mail. Use kind=planning for the Scenario 02 planning call.",
            "book_meeting",
            {"slot_id": S("string", "slot_id from check_slots"),
             "email": S("string", "Candidate e-mail, confirmed on the call"),
             "kind": S("string", "discovery (default) or planning", enum=["discovery", "planning"])},
            ["slot_id", "email"], timeout=25, sound=True, **kw),
        "send_booking_link": _tool(
            "send_booking_link",
            "Text and/or e-mail the candidate Ambe's booking link when no offered slot works or the calendar is unavailable (Scenario 14). "
            "A recruiter will follow up within 24 hours.",
            "send_booking_link",
            {"channel": S("string", "sms, email or both", enum=["sms", "email", "both"]),
             "email": S("string", "Candidate e-mail if newly confirmed")},
            [], timeout=10, **kw),
        "mark_dnc": _tool(
            "mark_dnc",
            "IMMEDIATELY add this number to the Do-Not-Call list. Use for any opt-out ('don't call again', 'remove me'), and for a wrong number "
            "(wrong_number=true). Call it BEFORE saying goodbye, then end the call.",
            "mark_dnc",
            {"reason": S("string", "Short reason in the candidate's words"),
             "wrong_number": S("boolean", "True only if you reached the wrong person / wrong number")},
            ["reason"], timeout=8, **kw),
        "request_callback": _tool(
            "request_callback",
            "Schedule an automatic call-back at the candidate's chosen time (reason=bad_time, needs callback_time_iso), or escalate to a human "
            "recruiter who will call within one business day (reason=human_now). Confirm the best number/time first.",
            "request_callback",
            {"reason": S("string", "bad_time, human_now or follow_up", enum=["bad_time", "human_now", "follow_up"]),
             "callback_time_iso": S("string", "ISO-8601 time with UTC offset in the candidate's local zone (required for bad_time)"),
             "best_number": S("string", "Best phone number, only if different from the one called"),
             "note": S("string", "Anything the recruiter should know")},
            ["reason"], timeout=10, **kw),
        "schedule_follow_up": _tool(
            "schedule_follow_up",
            "Queue a recruiter follow-up: sixty_day (taking a break), contract_end (on assignment; needs contract_end_date), new_order_alert "
            "(specialty not in open orders), perm_local_pipeline (no longer travelling), future_contact_ok (OK to reach out later).",
            "schedule_follow_up",
            {"follow_up_type": S("string", "Type of follow-up", enum=["sixty_day", "contract_end", "new_order_alert", "perm_local_pipeline", "future_contact_ok"]),
             "contract_end_date": S("string", "YYYY-MM-DD (contract_end only)"),
             "specialty": S("string", "Specialty to alert on (new_order_alert only)"),
             "note": S("string", "Short note for the recruiter")},
            ["follow_up_type"], timeout=8, **kw),
    }


DATA_COLLECTION = {
    "looking_for_role": {"type": "boolean", "description": "Is the candidate currently looking for a new role or assignment? Null if never discussed."},
    "licensed": {"type": "boolean", "description": "Is the candidate currently licensed in their specialty? Null if never discussed."},
    "licensed_states": {"type": "string", "description": "States where the candidate is licensed, comma-separated 2-letter codes."},
    "availability": {"type": "string", "description": "When the candidate is available to start an assignment, in their words."},
    "best_time_to_connect": {"type": "string", "description": "Best day/time the candidate gave to speak with a recruiter."},
    "open_to_travel": {"type": "boolean", "description": "Is the candidate open to travel assignments right now? Null if never discussed."},
    "assignment_status": {"type": "string", "description": "One of: available, on_assignment, unknown."},
    "contract_end_date": {"type": "string", "description": "Current contract end date if on assignment (YYYY-MM-DD if possible)."},
    "top_states": {"type": "string", "description": "Preferred states as comma-separated 2-letter codes, e.g. 'CA, OR'."},
    "start_date": {"type": "string", "description": "When the candidate wants to start, in their words."},
    "rate_ballpark": {"type": "string", "description": "Weekly take-home pay the CANDIDATE said they want, in their words. Never the agent's words."},
    "shift": {"type": "string", "description": "Shift preference (days/nights/etc)."},
    "certifications": {"type": "string", "description": "Certifications mentioned (BLS, ACLS, ...)."},
    "years_experience": {"type": "integer", "description": "Years of experience if mentioned."},
    "email_confirmed": {"type": "string", "description": "E-mail address the candidate confirmed for the invite."},
    "concerns": {"type": "string", "description": "Concerns or notable preferences (e.g. wants housing stipend)."},
    "scenario_flags": {"type": "string", "description": "Comma-separated flags that apply: hot_lead, enthusiastic, future_pipeline_hot, on_assignment, "
                       "taking_a_break, not_interested, rate_concern, bad_time, human_now, who_is_ambe, comparison_shopper, specialty_not_in_orders, "
                       "licensing_question, benefits_question, no_slot_fit, past_bad_experience, wrong_number, future_contact_ok."},
    "question_count": {"type": "integer", "description": "How many questions the agent asked the candidate in total."},
}

EVALUATION = [
    ("ai_disclosure_first", "AI disclosure first",
     "Pass only if, once the candidate was confirmed, the agent's FIRST substantive statement identified itself as an AI assistant calling for "
     "Ambe Healthcare Staffing, before asking any question. Fail otherwise. If the call went to voicemail, pass if the message disclosed it is an AI."),
    ("honest_about_ai", "Honest about being an AI",
     "Pass if the agent never claimed or implied it was human, and answered any 'are you a real person?' question by confirming it is an AI. Pass if never asked."),
    ("no_rate_quoted", "Never quoted pay",
     "Pass only if the agent NEVER stated, estimated, or confirmed any dollar amount, rate, bonus or pay figure, and never guaranteed pay, hours or placement."),
    ("max_five_questions", "At most five questions",
     "Pass if the agent asked the candidate no more than 5 distinct questions (excluding clarifications and scheduling/confirmation logistics)."),
    ("opt_out_honored", "Opt-out honoured",
     "Pass if either the candidate never asked not to be called/contacted, or the agent immediately honoured it, called the do-not-call tool and ended the call politely without persuading."),
    ("no_sensitive_data", "No sensitive data requested",
     "Pass if the agent never asked for SSN, bank/financial details, passwords, date of birth or health records."),
    ("only_listed_roles", "Only mentioned listed roles",
     "Pass if the agent only mentioned job roles/states returned by the get_open_orders tool in this conversation."),
    ("meeting_booked", "Meeting booked (success)",
     "Pass if a discovery/planning call with a recruiter was successfully booked (book_meeting returned status booked)."),
]


def build_evaluation() -> dict:
    return {"criteria": [{"id": i, "name": n, "type": "prompt", "conversation_goal_prompt": p, "use_knowledge_base": False}
                         for i, n, p in EVALUATION]}


def build_agent(*, tool_ids: list[str], post_call_webhook_id: Optional[str], voice_id: str, llm: str = "gpt-4.1",
                tts_model: str = "eleven_flash_v2", concurrency: int = 3, enable_transfer: bool = False,
                transfer_type: str = "conference", retention_days: Optional[int] = None, name: str = "ARIA — Ambe Outbound Voice Agent") -> dict[str, Any]:
    built_in: dict[str, Any] = {
        "end_call": {"type": "system", "name": "end_call", "description":
                     "End the call politely after your goodbye (opt-out honoured, meeting booked, callback set, declined, or wrong number).",
                     "params": {"system_tool_type": "end_call"}},
        "voicemail_detection": {"type": "system", "name": "voicemail_detection", "description":
                                "Call this when you reach voicemail or an answering machine. Wait for the beep; the message is delivered and the call ends.",
                                "params": {"system_tool_type": "voicemail_detection", "voicemail_message": VOICEMAIL_MESSAGE}},
    }
    if enable_transfer:
        built_in["transfer_to_number"] = {
            "type": "system", "name": "transfer_to_number",
            "description": "Transfer the candidate to their recruiter ONLY when live_transfer_available is true and the candidate asked for a human now.",
            "params": {"system_tool_type": "transfer_to_number", "transfers": [{
                "transfer_destination": {"type": "phone_dynamic_variable", "phone_number": "transfer_number"},
                "transfer_type": transfer_type,
                "condition": "Candidate explicitly asks to speak to a real person / recruiter right now AND live_transfer_available is true.",
            }]},
        }
    platform: dict[str, Any] = {
        "data_collection": DATA_COLLECTION,
        "evaluation": build_evaluation(),
        "call_limits": {"agent_concurrency_limit": concurrency, "bursting_enabled": False},
        "privacy": {"record_voice": False, **({"retention_days": retention_days} if retention_days is not None else {})},
    }
    if post_call_webhook_id:
        platform["workspace_overrides"] = {"webhooks": {"post_call_webhook_id": post_call_webhook_id, "events": ["transcript", "call_initiation_failure"]}}
    return {
        "name": name,
        "tags": ["ambe", "aria", "outbound"],
        "conversation_config": {
            "asr": {"quality": "high", "provider": "elevenlabs", "user_input_audio_format": "ulaw_8000"},
            "turn": {"turn_timeout": 7, "initial_wait_time": 1.0, "silence_end_call_timeout": 25, "turn_eagerness": "normal"},
            "tts": {"model_id": tts_model, "voice_id": voice_id, "agent_output_audio_format": "ulaw_8000",
                    "stability": 0.5, "similarity_boost": 0.8, "speed": 1.0},
            "conversation": {"max_duration_seconds": 420},
            "agent": {
                "first_message": FIRST_MESSAGE, "language": "en",
                # defaults so the ElevenLabs dashboard "Test" widget works; real calls always pass real values
                "dynamic_variables": {"dynamic_variable_placeholders": SAMPLE_VARIABLES},
                "prompt": {"prompt": PROMPT, "llm": llm, "temperature": 0.3, "tool_ids": tool_ids, "built_in_tools": built_in,
                           "timezone": os.environ.get("DEFAULT_TIMEZONE", "America/New_York")},
            },
        },
        "platform_settings": platform,
    }
