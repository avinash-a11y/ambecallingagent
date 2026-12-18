"""Runtime-tunable business settings (stored in the ``settings`` table)."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ..config import get_config
from ..models import AppSetting

# NOTE on state windows: values below are deliberately CONSERVATIVE (narrower than the
# federal 8am-9pm rule) for states commonly cited as stricter. They are configuration,
# not legal advice -- Ambe counsel must confirm (SOW sec. 13 / Manual sec. 10).
DEFAULTS: dict[str, Any] = {
    "calling_window_start": "08:00",
    "calling_window_end": "21:00",
    "state_call_windows": {
        "FL": {"start": "08:00", "end": "20:00"},
        "OK": {"start": "08:00", "end": "20:00"},
        "MD": {"start": "08:00", "end": "20:00"},
        "WA": {"start": "08:00", "end": "20:00"},
        "LA": {"start": "08:00", "end": "20:00"},
        "MS": {"start": "08:00", "end": "20:00"},
    },
    "max_calls_per_7d": 2,
    "max_voicemails_per_48h": 1,
    "max_voicemails_per_7d": 2,
    "voicemail_retry_hours": 48,
    "no_answer_retry_hours": 24,
    "technical_retry_minutes": 10,
    "max_technical_failures": 3,
    "global_concurrency": 3,
    "recording_enabled": False,
    "live_transfer_enabled": False,
    "transfer_business_hours": {"start": "09:00", "end": "17:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
    "test_numbers": [],  # allow-listed internal numbers that may be dialled without stored consent
    "calendly_booking_url": "",
    "callback_promise_business_days": 1,
    "slot_hold_minutes": 5,
    "daily_summary_recipients": [],
    "daily_summary_hour_et": 8,
    "open_orders_stale_days": 7,
    # Call simulation (used until a phone number is attached to ARIA): which scripted outcome to play.
    # booked | callback | voicemail | not_interested | human_now | no_answer | mix (rotates through them)
    "simulated_outcome": "booked",
    "simulation_respects_calling_window": False,
    "company_facts": {
        "certifications": "Joint Commission Certified; Women-Owned Minority Certified",
        "hq": "Secaucus, New Jersey",
        "coverage": "all 50 states",
        "since": 2019,
    },
}


def get_setting(db: Session, key: str) -> Any:
    row = db.get(AppSetting, key)
    if row is not None:
        return row.value
    if key == "calendly_booking_url" and get_config().calendly_booking_url:
        return get_config().calendly_booking_url
    return DEFAULTS.get(key)


def all_settings(db: Session) -> dict[str, Any]:
    out = {k: get_setting(db, k) for k in DEFAULTS}
    return out


def set_setting(db: Session, key: str, value: Any, actor: str = "system") -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value, updated_by=actor))
    else:
        row.value = value
        row.updated_by = actor
    db.flush()
