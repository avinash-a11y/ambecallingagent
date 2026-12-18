"""ElevenLabs Agents client: outbound calls (Twilio number or SIP trunk) + conversation lookups."""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from typing import Any, Optional

import httpx

from ..config import get_config
from .base import IntegrationError


def verify_webhook_signature(raw_body: bytes, header: str, secret: str, tolerance_secs: int = 1800) -> bool:
    """ElevenLabs header: ``ElevenLabs-Signature: t=<unix>,v0=<hex hmac_sha256("<t>.<body>")>``."""
    if not header or not secret:
        return False
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts, sig = parts["t"], parts["v0"]
    except (ValueError, KeyError):
        return False
    try:
        if abs(time.time() - int(ts)) > tolerance_secs:
            return False
    except ValueError:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def sign_webhook(raw_body: bytes, secret: str, ts: Optional[int] = None) -> str:
    """Build a valid signature header (used by tests and the dev simulator)."""
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v0={sig}"


class ElevenLabsClient:
    live = True

    def __init__(self, api_key: str, base_url: str, agent_id: str, phone_number_id: str, client: Optional[httpx.Client] = None,
                 provider: str = "auto"):
        self.api_key, self.base_url = api_key, base_url.rstrip("/")
        self.agent_id, self.phone_number_id = agent_id, phone_number_id
        self._http = client or httpx.Client(timeout=30)
        self._provider = provider if provider in ("twilio", "sip_trunk") else None

    def provider(self) -> str:
        """twilio or sip_trunk: from config, else looked up once from the ElevenLabs phone number."""
        if not self._provider:
            if not self.phone_number_id:
                raise IntegrationError("No ElevenLabs phone number configured (ELEVENLABS_AGENT_PHONE_NUMBER_ID)", retryable=False)
            info = self._req("GET", f"/v1/convai/phone-numbers/{self.phone_number_id}").json()
            self._provider = "twilio" if info.get("provider") == "twilio" else "sip_trunk"
        return self._provider

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = self._http.request(method, f"{self.base_url}{path}", headers={"xi-api-key": self.api_key}, **kw)
        except httpx.HTTPError as e:
            raise IntegrationError(f"ElevenLabs network error: {e}") from e
        if r.status_code >= 400:
            raise IntegrationError(
                f"ElevenLabs {method} {path} -> {r.status_code}: {r.text[:300]}",
                retryable=r.status_code >= 500 or r.status_code == 429, status=r.status_code,
            )
        return r

    def outbound_call(self, *, to_number: str, dynamic_variables: dict[str, Any], agent_id: Optional[str] = None) -> dict:
        body = {
            "agent_id": agent_id or self.agent_id,
            "agent_phone_number_id": self.phone_number_id,
            "to_number": to_number,
            "conversation_initiation_client_data": {"dynamic_variables": dynamic_variables},
        }
        path = "/v1/convai/twilio/outbound-call" if self.provider() == "twilio" else "/v1/convai/sip-trunk/outbound-call"
        data = self._req("POST", path, json=body).json()
        if not data.get("success", True):
            raise IntegrationError(f"ElevenLabs refused the call: {data.get('message')}", retryable=False)
        return {"conversation_id": data.get("conversation_id"),
                "sip_call_id": data.get("sip_call_id") or data.get("callSid") or data.get("call_sid")}

    def get_conversation(self, conversation_id: str) -> dict:
        return self._req("GET", f"/v1/convai/conversations/{conversation_id}").json()

    def get_audio(self, conversation_id: str) -> httpx.Response:
        return self._req("GET", f"/v1/convai/conversations/{conversation_id}/audio")

    def get_agent(self) -> dict:
        return self._req("GET", f"/v1/convai/agents/{self.agent_id}").json()


class MockElevenLabs:
    """Offline stand-in: records dial requests, never touches the network."""

    live = False

    def __init__(self):
        self.calls: list[dict] = []
        self.fail_next: Optional[IntegrationError] = None

    def outbound_call(self, *, to_number: str, dynamic_variables: dict[str, Any], agent_id: Optional[str] = None) -> dict:
        if self.fail_next:
            err, self.fail_next = self.fail_next, None
            raise err
        conv = f"mock_conv_{uuid.uuid4().hex[:16]}"
        self.calls.append({"to_number": to_number, "dynamic_variables": dynamic_variables, "conversation_id": conv})
        return {"conversation_id": conv, "sip_call_id": f"mock_sip_{uuid.uuid4().hex[:8]}"}

    def get_conversation(self, conversation_id: str) -> dict:
        return {"conversation_id": conversation_id, "status": "processing"}

    def get_audio(self, conversation_id: str):
        raise IntegrationError("No audio in mock mode", retryable=False)

    def get_agent(self) -> dict:
        return {"agent_id": "mock", "name": "ARIA (mock)"}


class SimulatedElevenLabs:
    """No phone line yet: ``outbound_call`` dials nothing and returns a simulated conversation id; the dialer then plays
    a scripted conversation through the real tools and post-call pipeline (services/simulator.py).  Conversation and
    agent lookups still go to the real ElevenLabs account when one is configured."""

    live = False
    simulated = True

    def __init__(self, real: Optional["ElevenLabsClient"] = None):
        self._real = real

    def outbound_call(self, *, to_number: str, dynamic_variables: dict[str, Any], agent_id: Optional[str] = None) -> dict:
        return {"conversation_id": f"sim_conv_{uuid.uuid4().hex[:20]}", "sip_call_id": f"sim_{uuid.uuid4().hex[:10]}"}

    def get_conversation(self, conversation_id: str) -> dict:
        if self._real and not conversation_id.startswith("sim_"):
            return self._real.get_conversation(conversation_id)
        raise IntegrationError("Simulated call: no ElevenLabs conversation to fetch", retryable=False)

    def get_audio(self, conversation_id: str):
        if self._real and not conversation_id.startswith("sim_"):
            return self._real.get_audio(conversation_id)
        raise IntegrationError("Simulated call: no recording", retryable=False)

    def get_agent(self) -> dict:
        return self._real.get_agent() if self._real else {"agent_id": "simulated", "name": "ARIA (simulated)"}


def build_elevenlabs():
    c = get_config()
    real = (ElevenLabsClient(c.elevenlabs_api_key, c.elevenlabs_base_url, c.elevenlabs_agent_id, c.elevenlabs_agent_phone_number_id,
                             provider=c.elevenlabs_phone_provider) if c.elevenlabs_live else None)
    if c.call_simulation_active:
        return SimulatedElevenLabs(real)
    if c.elevenlabs_live:
        return ElevenLabsClient(c.elevenlabs_api_key, c.elevenlabs_base_url, c.elevenlabs_agent_id, c.elevenlabs_agent_phone_number_id,
                                provider=c.elevenlabs_phone_provider)
    return MockElevenLabs()
