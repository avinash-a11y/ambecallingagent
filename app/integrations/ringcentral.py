"""RingCentral SMS (confirmations, booking links, callback confirmations)."""
from __future__ import annotations

import time
import uuid
from typing import Optional

import httpx

from ..config import get_config
from .base import IntegrationError


class RingCentralSMS:
    live = True

    def __init__(self, server: str, client_id: str, client_secret: str, jwt_assertion: str, from_number: str,
                 http: Optional[httpx.Client] = None):
        self.server = server.rstrip("/")
        self.client_id, self.client_secret, self.jwt, self.from_number = client_id, client_secret, jwt_assertion, from_number
        self._http = http or httpx.Client(timeout=30)
        self._token: Optional[str] = None
        self._exp = 0.0

    def _auth(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        try:
            r = self._http.post(
                f"{self.server}/restapi/oauth/token", auth=(self.client_id, self.client_secret),
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": self.jwt},
            )
        except httpx.HTTPError as e:
            raise IntegrationError(f"RingCentral auth network error: {e}") from e
        if r.status_code != 200:
            raise IntegrationError(f"RingCentral auth failed ({r.status_code}): {r.text[:250]}", retryable=r.status_code >= 500)
        j = r.json()
        self._token, self._exp = j["access_token"], time.time() + int(j.get("expires_in", 3600))
        return self._token

    def send_sms(self, to: str, text: str) -> str:
        try:
            r = self._http.post(
                f"{self.server}/restapi/v1.0/account/~/extension/~/sms",
                headers={"Authorization": f"Bearer {self._auth()}"},
                json={"from": {"phoneNumber": self.from_number}, "to": [{"phoneNumber": to}], "text": text},
            )
        except httpx.HTTPError as e:
            raise IntegrationError(f"RingCentral network error: {e}") from e
        if r.status_code >= 400:
            raise IntegrationError(f"RingCentral SMS -> {r.status_code}: {r.text[:300]}",
                                   retryable=r.status_code >= 500 or r.status_code == 429, status=r.status_code)
        return str(r.json().get("id", ""))


class MockSMS:
    live = False

    def __init__(self):
        self.sent: list[dict] = []
        self.fail = False

    def send_sms(self, to: str, text: str) -> str:
        if self.fail:
            raise IntegrationError("mock sms down")
        self.sent.append({"to": to, "text": text})
        return f"mock-sms-{uuid.uuid4().hex[:8]}"


def build_sms():
    c = get_config()
    if c.ringcentral_live:
        return RingCentralSMS(c.ringcentral_server, c.ringcentral_client_id, c.ringcentral_client_secret,
                              c.ringcentral_jwt, c.ringcentral_sms_from)
    return MockSMS()
