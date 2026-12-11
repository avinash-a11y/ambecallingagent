"""Development helpers (mounted only when ENV != production): simulate an ElevenLabs conversation end-to-end
without placing a real call, so the dashboard team and QA can exercise every outcome."""
from __future__ import annotations

import time
from typing import Any, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Call
from ..security import Principal, require
from ..services import postcall
from . import webhooks

router = APIRouter(prefix="/api/v1/dev", tags=["Dev only (disabled in production)"])


class SimIn(BaseModel):
    call_id: str
    scenario: Literal["booked", "voicemail", "no_answer", "opt_out", "bad_time", "human_now"] = "booked"
    duration_secs: int = 190
    extracted: dict[str, Any] = {}


@router.post("/simulate-post-call", summary="Fake the ElevenLabs post-call webhook for a dialed call")
def simulate(body: SimIn, bg: BackgroundTasks, db: Session = Depends(get_db), _: Principal = Depends(require("admin"))) -> dict:
    call = db.get(Call, body.call_id)
    if not call:
        raise HTTPException(404, "Call not found")
    user_lines = {
        "booked": ["Yes this is Jane", "Sure, go ahead", "ICU, yes I'm open to travel", "California or Oregon", "About a month"],
        "voicemail": [], "no_answer": [],
        "opt_out": ["Please stop calling me and take me off your list"],
        "bad_time": ["I'm at work, can you call tomorrow afternoon?"],
        "human_now": ["Can I just talk to a real person please?"],
    }[body.scenario]
    transcript: list[dict] = [{"role": "agent", "message": "Hi, may I please speak with Jane?", "time_in_call_secs": 0}]
    for i, m in enumerate(user_lines):
        transcript.append({"role": "user", "message": m, "time_in_call_secs": 5 + i * 10})
    if body.scenario == "voicemail":
        transcript.append({"role": "agent", "message": "(voicemail)", "tool_calls": [{"tool_name": "voicemail_detection"}]})
    payload = {
        "conversation_id": call.conversation_id or f"sim_{call.id}", "agent_id": "sim", "status": "done",
        "transcript": transcript,
        "metadata": {"call_duration_secs": 0 if body.scenario == "no_answer" else body.duration_secs, "start_time_unix_secs": int(time.time()) - body.duration_secs},
        "analysis": {"transcript_summary": f"Simulated {body.scenario} call.", "call_successful": "success",
                     "data_collection_results": {k: {"value": v} for k, v in body.extracted.items()}},
        "conversation_initiation_client_data": {"dynamic_variables": {"call_id": call.id}},
    }
    if not call.conversation_id:
        call.conversation_id = payload["conversation_id"]
    done = postcall.process_post_call(db, payload, force=True)
    db.commit()
    if done:
        bg.add_task(webhooks._post_process, done.id)
    return {"call_id": call.id, "outcome": done.outcome if done else None, "tag": done.qualification_tag if done else None}
