"""Lazily-built singletons for every external system (swap them in tests)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from ..config import get_config
from .base import IntegrationError
from .elevenlabs import build_elevenlabs
from .google import build_google
from .jobdiva import build_jobdiva
from .ringcentral import build_sms


class CalendlyLinks:
    """Booking-link fallback (Manual sec. 8.1, Scenario 14).

    Static event-type URL (+ name/e-mail prefill), or a single-use link if an API token and
    the event-type URI are configured.
    """

    def __init__(self, static_url_getter, api_token: str = "", event_type_uri: str = ""):
        self._static = static_url_getter
        self.api_token, self.event_type_uri = api_token, event_type_uri

    def link(self, *, name: str = "", email: str = "", override_url: Optional[str] = None) -> Optional[str]:
        if self.api_token and self.event_type_uri:
            try:
                r = httpx.post("https://api.calendly.com/scheduling_links", timeout=15,
                               headers={"Authorization": f"Bearer {self.api_token}"},
                               json={"max_event_count": 1, "owner": self.event_type_uri, "owner_type": "EventType"})
                if r.status_code < 300:
                    return r.json()["resource"]["booking_url"]
            except (httpx.HTTPError, KeyError, ValueError):
                pass  # fall through to static link
        base = override_url or self._static()
        if not base:
            return None
        q = {k: v for k, v in (("name", name), ("email", email)) if v}
        return f"{base}{'&' if '?' in base else '?'}{urlencode(q)}" if q else base


@dataclass
class Registry:
    elevenlabs: Any
    jobdiva: Any
    calendar: Any
    gmail: Any
    sms: Any
    calendly: CalendlyLinks

    def status(self) -> dict[str, str]:
        mode = lambda x: "live" if getattr(x, "live", False) else "mock"  # noqa: E731
        el = "simulated" if getattr(self.elevenlabs, "simulated", False) else mode(self.elevenlabs)
        return {"elevenlabs": el, "jobdiva": mode(self.jobdiva), "google_calendar": mode(self.calendar),
                "gmail": mode(self.gmail), "ringcentral_sms": mode(self.sms),
                "calendly": "live" if self.calendly.api_token else ("static_link" if get_config().calendly_booking_url else "unconfigured")}


_registry: Optional[Registry] = None


def build_registry(static_calendly_getter=None) -> Registry:
    c = get_config()
    cal, gmail = build_google()
    return Registry(
        elevenlabs=build_elevenlabs(), jobdiva=build_jobdiva(), calendar=cal, gmail=gmail, sms=build_sms(),
        calendly=CalendlyLinks(static_calendly_getter or (lambda: c.calendly_booking_url), c.calendly_api_token,
                               getattr(c, "calendly_event_type_uri", "")),
    )


def get_registry() -> Registry:
    global _registry
    if _registry is None:
        from ..db import SessionLocal
        from ..services.settings import get_setting

        def static_url():
            with SessionLocal() as db:
                return get_setting(db, "calendly_booking_url") or ""

        _registry = build_registry(static_url)
    return _registry


def set_registry(reg: Optional[Registry]) -> None:
    global _registry
    _registry = reg
