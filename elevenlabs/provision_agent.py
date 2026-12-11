#!/usr/bin/env python3
"""Create / update the ARIA agent in ElevenLabs. Idempotent: safe to re-run after every prompt change.

    export ELEVENLABS_API_KEY=sk_...                 # ElevenLabs workspace API key (needs Agents write access)
    export PUBLIC_BASE_URL=https://aria.ambe.example # public HTTPS URL of THIS backend (ElevenLabs calls it)
    export TOOLS_SHARED_SECRET=...                   # same value as the backend's TOOLS_SHARED_SECRET
    python elevenlabs/provision_agent.py             # create/update tools + post-call webhook + agent
    python elevenlabs/provision_agent.py --dry-run   # print payloads, no network, no key needed

What it does
  1. upserts the 8 webhook tools (record_call_data, get_open_orders, check_slots, book_meeting, send_booking_link,
     mark_dnc, request_callback, schedule_follow_up) pointing at {PUBLIC_BASE_URL}/api/v1/tools/*
  2. creates the workspace post-call webhook -> {PUBLIC_BASE_URL}/api/v1/webhooks/elevenlabs (HMAC) and prints the secret ONCE
  3. creates (or PATCHes) the ARIA agent: prompt, voice, voicemail detection, end_call, data collection, evaluation criteria
  4. optional --register-sip: imports the SIP-bridge phone number so the backend can place outbound calls
Optional env: ARIA_VOICE_ID, ARIA_LLM, ARIA_TTS_MODEL, ARIA_CONCURRENCY, ARIA_ENABLE_TRANSFER=true, ARIA_TRANSFER_TYPE,
              ARIA_RETENTION_DAYS, ELEVENLABS_AGENT_ID (to update an existing agent), ELEVENLABS_BASE_URL
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
import agent_config as cfg  # noqa: E402

STATE_FILE = Path(__file__).parent / ".provisioned.json"
WEBHOOK_NAME = "aria-post-call"
DEFAULT_VOICE = "cgSgspJ2msm6clMCkdW9"  # "Jessica" premade voice (warm, bright). Override with ARIA_VOICE_ID.


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class EL:
    def __init__(self, key: str, base: str):
        self.base = base.rstrip("/")
        self.http = httpx.Client(timeout=60, headers={"xi-api-key": key})

    def call(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(method, f"{self.base}{path}", **kw)
        if r.status_code >= 400:
            sys.exit(f"ElevenLabs {method} {path} -> {r.status_code}\n{r.text[:1500]}")
        return r.json() if r.content else {}


def upsert_tools(el: EL, tools: dict) -> dict[str, str]:
    existing: dict[str, str] = {}
    cursor = None
    while True:
        page = el.call("GET", "/v1/convai/tools", params={"page_size": 100, **({"cursor": cursor} if cursor else {})})
        for t in page.get("tools", []):
            existing[(t.get("tool_config") or {}).get("name", "")] = t["id"]
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    ids: dict[str, str] = {}
    for name, body in tools.items():
        if name in existing:
            el.call("PATCH", f"/v1/convai/tools/{existing[name]}", json=body)
            ids[name] = existing[name]
            print(f"  tool updated : {name} ({ids[name]})")
        else:
            res = el.call("POST", "/v1/convai/tools", json=body)
            ids[name] = res["id"]
            print(f"  tool created : {name} ({ids[name]})")
    return ids


def ensure_webhook(el: EL, base_url: str) -> tuple[str, str | None]:
    url = f"{base_url.rstrip('/')}/api/v1/webhooks/elevenlabs"
    listing = el.call("GET", "/v1/workspace/webhooks")
    for w in listing.get("webhooks", []):
        if w.get("name") == WEBHOOK_NAME:
            if w.get("webhook_url") != url:
                el.call("PATCH", f"/v1/workspace/webhooks/{w['webhook_id']}", json={"is_disabled": False, "name": WEBHOOK_NAME, "webhook_url": url})
            print(f"  webhook reused: {w['webhook_id']}  (secret cannot be re-read; keep the one printed at creation)")
            return w["webhook_id"], None
    res = el.call("POST", "/v1/workspace/webhooks", json={"settings": {"auth_type": "hmac", "name": WEBHOOK_NAME, "webhook_url": url}})
    print(f"  webhook created: {res['webhook_id']}")
    return res["webhook_id"], res.get("webhook_secret")


def register_sip(el: EL, agent_id: str) -> None:
    need = ["SIP_BRIDGE_ADDRESS", "SIP_USERNAME", "SIP_PASSWORD", "ARIA_CALLER_ID"]
    missing = [n for n in need if not env(n)]
    if missing:
        sys.exit(f"--register-sip needs env: {', '.join(missing)}")
    body = {
        "phone_number": env("ARIA_CALLER_ID"), "label": "Ambe ARIA (RingCentral via SIP bridge)", "provider": "sip_trunk",
        "supports_inbound": False, "supports_outbound": True, "agent_id": agent_id,
        "outbound_trunk_config": {
            "address": env("SIP_BRIDGE_ADDRESS"), "transport": env("SIP_TRANSPORT", "tls"), "media_encryption": env("SIP_MEDIA_ENCRYPTION", "allowed"),
            "credentials": {"username": env("SIP_USERNAME"), "password": env("SIP_PASSWORD")},
        },
    }
    res = el.call("POST", "/v1/convai/phone-numbers", json=body)
    print(f"  SIP phone number imported: phone_number_id = {res.get('phone_number_id')}")
    print(f"  -> set ELEVENLABS_AGENT_PHONE_NUMBER_ID={res.get('phone_number_id')} in the backend")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print payloads; no network")
    ap.add_argument("--register-sip", action="store_true", help="also import the SIP-bridge phone number (see docs)")
    a = ap.parse_args()

    base_url = env("PUBLIC_BASE_URL", "https://aria.example.com")
    secret = env("TOOLS_SHARED_SECRET", "dry-run-secret")
    if not a.dry_run:
        if not base_url.startswith("https://"):
            sys.exit("PUBLIC_BASE_URL must be a public https:// URL (ElevenLabs must reach it)")
        if not env("ELEVENLABS_API_KEY") or not env("TOOLS_SHARED_SECRET"):
            sys.exit("Set ELEVENLABS_API_KEY, TOOLS_SHARED_SECRET and PUBLIC_BASE_URL (or use --dry-run)")

    tools = cfg.build_tools(base_url, secret)
    agent_kwargs = dict(
        voice_id=env("ARIA_VOICE_ID", DEFAULT_VOICE), llm=env("ARIA_LLM", "gpt-4.1"), tts_model=env("ARIA_TTS_MODEL", "eleven_flash_v2_5"),
        concurrency=int(env("ARIA_CONCURRENCY", "3")), enable_transfer=env("ARIA_ENABLE_TRANSFER").lower() == "true",
        transfer_type=env("ARIA_TRANSFER_TYPE", "conference"),
        retention_days=int(env("ARIA_RETENTION_DAYS")) if env("ARIA_RETENTION_DAYS") else None)

    if a.dry_run:
        out = {"tools": tools, "agent": cfg.build_agent(tool_ids=[f"<id of {n}>" for n in tools], post_call_webhook_id="<webhook id>", **agent_kwargs)}
        print(json.dumps(out, indent=2))
        return

    el = EL(env("ELEVENLABS_API_KEY"), env("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io"))
    print("1/3 tools");   tool_ids = upsert_tools(el, tools)
    print("2/3 post-call webhook"); webhook_id, webhook_secret = ensure_webhook(el, base_url)
    print("3/3 agent")
    body = cfg.build_agent(tool_ids=list(tool_ids.values()), post_call_webhook_id=webhook_id, **agent_kwargs)
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    agent_id = env("ELEVENLABS_AGENT_ID") or state.get("agent_id")
    if agent_id:
        el.call("PATCH", f"/v1/convai/agents/{agent_id}", json=body)
        print(f"  agent updated: {agent_id}")
    else:
        agent_id = el.call("POST", "/v1/convai/agents/create", json=body)["agent_id"]
        print(f"  agent created: {agent_id}")
    STATE_FILE.write_text(json.dumps({"agent_id": agent_id, "tool_ids": tool_ids, "webhook_id": webhook_id}, indent=2))
    if a.register_sip:
        register_sip(el, agent_id)

    print("\n=== Put these in the backend environment ===")
    print(f"ELEVENLABS_AGENT_ID={agent_id}")
    if webhook_secret:
        print(f"ELEVENLABS_WEBHOOK_SECRET={webhook_secret}   # shown only once")
    print("ELEVENLABS_AGENT_PHONE_NUMBER_ID=<from --register-sip or the ElevenLabs dashboard>")
    print("Then run a browser/phone test from the ElevenLabs dashboard (Agents -> ARIA -> Test) before enabling campaigns.")


if __name__ == "__main__":
    main()
