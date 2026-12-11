from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

log = logging.getLogger("aria.integrations")


class IntegrationError(Exception):
    """Raised when an external system fails. ``retryable`` hints at transient errors."""

    def __init__(self, message: str, *, retryable: bool = True, status: Optional[int] = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


@dataclass
class RemoteCandidate:
    jobdiva_id: int
    first_name: str = ""
    last_name: str = ""
    phone: str = ""
    email: str = ""
    state: str = ""
    city: str = ""
    specialty: str = ""
    consent: Optional[bool] = None
    consent_date: Optional[datetime] = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class RemoteJob:
    jobdiva_id: int
    title: str = ""
    specialty: str = ""
    state: str = ""
    city: str = ""
    start_date: str = ""
    contract_weeks: int = 13
    shift: str = ""
    credentials: str = ""
    status: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class EventResult:
    event_id: str
    meet_link: Optional[str]
    html_link: Optional[str] = None
    ical_uid: Optional[str] = None


def norm_key(k: str) -> str:
    return "".join(ch for ch in str(k).lower() if ch.isalnum())


def pick(d: dict, *names: str, default: Any = None) -> Any:
    """Case/space/underscore-insensitive dict lookup (JobDiva field names vary)."""
    lookup = {norm_key(k): v for k, v in d.items()}
    for n in names:
        v = lookup.get(norm_key(n))
        if v not in (None, ""):
            return v
    return default
