"""Phone / state -> time-zone helpers and calling-window arithmetic."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import phonenumbers
from phonenumbers import timezone as pn_tz

# Dominant zone per state; only used when the phone number gives no answer.
STATE_TZ = {
    "CT": "America/New_York", "DE": "America/New_York", "DC": "America/New_York", "FL": "America/New_York",
    "GA": "America/New_York", "ME": "America/New_York", "MD": "America/New_York", "MA": "America/New_York",
    "NH": "America/New_York", "NJ": "America/New_York", "NY": "America/New_York", "NC": "America/New_York",
    "OH": "America/New_York", "PA": "America/New_York", "RI": "America/New_York", "SC": "America/New_York",
    "VT": "America/New_York", "VA": "America/New_York", "WV": "America/New_York", "MI": "America/New_York",
    "IN": "America/New_York", "KY": "America/New_York",
    "AL": "America/Chicago", "AR": "America/Chicago", "IL": "America/Chicago", "IA": "America/Chicago",
    "LA": "America/Chicago", "MN": "America/Chicago", "MS": "America/Chicago", "MO": "America/Chicago",
    "OK": "America/Chicago", "TN": "America/Chicago", "TX": "America/Chicago", "WI": "America/Chicago",
    "KS": "America/Chicago", "NE": "America/Chicago", "ND": "America/Chicago", "SD": "America/Chicago",
    "CO": "America/Denver", "MT": "America/Denver", "NM": "America/Denver", "UT": "America/Denver",
    "WY": "America/Denver", "ID": "America/Denver", "AZ": "America/Phoenix",
    "CA": "America/Los_Angeles", "NV": "America/Los_Angeles", "OR": "America/Los_Angeles", "WA": "America/Los_Angeles",
    "AK": "America/Anchorage", "HI": "Pacific/Honolulu",
}

# When we genuinely cannot tell, only call when the window is open in BOTH of these
# (the narrowest overlap across the continental US) -- the safe direction.
UNKNOWN_FALLBACK = ["America/New_York", "America/Los_Angeles"]


def normalize_phone(raw: str, default_region: str = "US") -> Optional[str]:
    """Return E.164 or None if not a valid number."""
    try:
        num = phonenumbers.parse(raw, default_region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def is_us_number(e164: str) -> bool:
    try:
        num = phonenumbers.parse(e164, None)
    except phonenumbers.NumberParseException:
        return False
    return phonenumbers.region_code_for_number(num) in ("US", "PR", "VI", "GU", "AS", "MP")


def candidate_timezones(phone: str, state: Optional[str] = None, explicit: Optional[str] = None) -> list[str]:
    if explicit:
        return [explicit]
    try:
        zones = [z for z in pn_tz.time_zones_for_number(phonenumbers.parse(phone, None)) if z and z != "Etc/Unknown"]
    except phonenumbers.NumberParseException:
        zones = []
    if state and state.upper() in STATE_TZ:
        # An explicit address beats a (portable) area code.
        return [STATE_TZ[state.upper()]]
    return zones or list(UNKNOWN_FALLBACK)


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def window_for(state: Optional[str], default_start: str, default_end: str, overrides: dict) -> tuple[time, time]:
    ov = (overrides or {}).get((state or "").upper())
    start = _hm(ov["start"]) if ov and ov.get("start") else _hm(default_start)
    end = _hm(ov["end"]) if ov and ov.get("end") else _hm(default_end)
    # stricter of (default, override)
    return max(start, _hm(default_start)), min(end, _hm(default_end))


def in_window(now_utc: datetime, zones: Iterable[str], start: time, end: time) -> bool:
    for z in zones:
        local = now_utc.astimezone(ZoneInfo(z)).time()
        if not (start <= local < end):
            return False
    return True


def next_window_open(now_utc: datetime, zones: list[str], start: time, end: time) -> datetime:
    """First instant >= now when the window is open in every zone (15-min resolution)."""
    t = now_utc.replace(second=0, microsecond=0)
    for _ in range(4 * 24 * 4):  # search up to 4 days
        if in_window(t, zones, start, end):
            return t
        t += timedelta(minutes=15)
    return now_utc + timedelta(days=1)


def to_local(dt: datetime, tz: str) -> datetime:
    return dt.astimezone(ZoneInfo(tz))


TZ_LABEL = {
    "America/New_York": "Eastern", "America/Chicago": "Central", "America/Denver": "Mountain",
    "America/Phoenix": "Mountain (Arizona)", "America/Los_Angeles": "Pacific",
    "America/Anchorage": "Alaska", "Pacific/Honolulu": "Hawaii",
}


def spoken_time(dt_utc: datetime, tz: str) -> str:
    """'Tuesday, December 15 at 2:30 PM Eastern' (natural for TTS)."""
    loc = to_local(dt_utc, tz)
    hour = loc.strftime("%I").lstrip("0") or "12"
    minute = loc.strftime("%M")
    t = f"{hour}:{minute} {loc.strftime('%p')}" if minute != "00" else f"{hour} {loc.strftime('%p')}"
    return f"{loc.strftime('%A, %B')} {loc.day} at {t} {TZ_LABEL.get(tz, loc.tzname() or tz)}"


def utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc)
