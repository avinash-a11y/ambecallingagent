"""Outbound dialing picks the right ElevenLabs endpoint for a Twilio number vs a SIP trunk."""
import httpx

from app.integrations.elevenlabs import ElevenLabsClient


def _client(provider_reply: str, seen: list):
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.method == "GET":
            return httpx.Response(200, json={"phone_number_id": "pn1", "provider": provider_reply})
        return httpx.Response(200, json={"success": True, "conversation_id": "conv1", "callSid": "CA1"})
    return ElevenLabsClient("k", "https://api.elevenlabs.io", "agent1", "pn1", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_twilio_number_uses_twilio_endpoint():
    seen: list = []
    c = _client("twilio", seen)
    out = c.outbound_call(to_number="+12015550100", dynamic_variables={"first_name": "Jane"})
    c.outbound_call(to_number="+12015550101", dynamic_variables={})
    assert out["conversation_id"] == "conv1" and out["sip_call_id"] == "CA1"
    assert ("POST", "/v1/convai/twilio/outbound-call") in seen
    assert [s for s in seen if s[0] == "GET"] == [("GET", "/v1/convai/phone-numbers/pn1")]  # looked up once


def test_sip_trunk_number_uses_sip_endpoint():
    seen: list = []
    _client("sip_trunk", seen).outbound_call(to_number="+12015550100", dynamic_variables={})
    assert ("POST", "/v1/convai/sip-trunk/outbound-call") in seen
