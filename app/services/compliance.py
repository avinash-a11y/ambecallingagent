"""Compliance gate (F3). Every dial attempt passes through ``evaluate`` first.

Rules (SOW sec. 4.1 / F3 / F8, Manual sec. 9, 10.1):
  * valid US number
  * recorded prior written consent (TCPA)          -> permanent block until consent recorded
  * not on the internal DNC list                   -> permanent block
  * 8am-9pm in the candidate's local time (state rules may be stricter)  -> defer
  * <= 2 calls / 7 days / number (candidate-requested callbacks are exempt) -> defer
  * <= 1 voicemail / 48h, <= 2 voicemails / 7d, no 2nd same-day call after a voicemail -> defer
  * no concurrent call to the same number          -> defer
Blocked calls are logged by the dialer with ``code`` + ``detail`` for managers.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import Call, Candidate
from . import tz as tzs
from .dnc import is_dnc
from .settings import get_setting


@dataclass
class GateResult:
    allowed: bool
    code: str = "ok"
    detail: str = ""
    permanent: bool = False  # True -> do not retry automatically
    retry_at: Optional[datetime] = None


def _dialled(db: Session, phone: str, since: datetime):
    return select(Call).where(
        Call.to_number == phone, Call.counts_toward_limit.is_(True),
        Call.status.in_(("dialing", "in_progress", "completed", "failed")), Call.created_at >= since,
        Call.block_code.is_(None),
    )


def evaluate(
    db: Session, candidate: Candidate, now: datetime, *,
    is_callback: bool = False, allow_test_consent: bool = False, ignore_window: bool = False,
) -> GateResult:
    phone = candidate.phone

    # 1. number sanity
    if not phone or not tzs.is_us_number(phone):
        return GateResult(False, "invalid_number", f"{phone!r} is not a valid US number", permanent=True)

    # 2. DNC
    if is_dnc(db, phone):
        return GateResult(False, "dnc", "Number is on the Do-Not-Call list", permanent=True)

    # 3. consent
    if not candidate.has_valid_consent:
        test_numbers = get_setting(db, "test_numbers") or []
        if not (allow_test_consent and phone in test_numbers):
            return GateResult(False, "no_consent", "No prior written consent on file", permanent=True)

    if candidate.status != "active":
        return GateResult(False, "candidate_inactive", "Candidate archived", permanent=True)

    # 4. calling window in candidate's local time
    zones = tzs.candidate_timezones(phone, candidate.state, candidate.timezone)
    start, end = tzs.window_for(
        candidate.state, get_setting(db, "calling_window_start"), get_setting(db, "calling_window_end"),
        get_setting(db, "state_call_windows"),
    )
    if not ignore_window and not tzs.in_window(now, zones, start, end):
        return GateResult(
            False, "outside_hours",
            f"Outside {start:%H:%M}-{end:%H:%M} local ({', '.join(zones)})",
            retry_at=tzs.next_window_open(now, zones, start, end),
        )

    # 5. concurrent call to same number
    active = db.scalar(
        select(func.count()).select_from(Call).where(
            Call.to_number == phone, Call.status.in_(("dialing", "in_progress")), Call.block_code.is_(None)
        )
    )
    if active:
        return GateResult(False, "active_call", "A call to this number is already in progress", retry_at=now + timedelta(minutes=10))

    # 6. frequency (calls)
    week_ago = now - timedelta(days=7)
    calls_7d = db.scalars(_dialled(db, phone, week_ago).order_by(Call.created_at)).all()
    max_calls = int(get_setting(db, "max_calls_per_7d"))
    if not is_callback and len(calls_7d) >= max_calls:
        oldest = calls_7d[-max_calls].created_at
        return GateResult(
            False, "frequency_limit",
            f"{len(calls_7d)} calls in the last 7 days (max {max_calls})",
            retry_at=oldest + timedelta(days=7, minutes=1),
        )

    # 7. voicemail rules
    vms = [c for c in calls_7d if c.voicemail]
    if vms:
        last_vm = max((c.ended_at or c.created_at) for c in vms)
        vm_48h = [c for c in vms if (c.ended_at or c.created_at) >= now - timedelta(hours=48)]
        if len(vm_48h) >= int(get_setting(db, "max_voicemails_per_48h")) and not is_callback:
            return GateResult(
                False, "voicemail_cooldown", "Voicemail left in the last 48 hours",
                retry_at=last_vm + timedelta(hours=int(get_setting(db, "voicemail_retry_hours")), minutes=1),
            )
        if len(vms) >= int(get_setting(db, "max_voicemails_per_7d")) and not is_callback:
            first = min((c.ended_at or c.created_at) for c in vms)
            return GateResult(False, "voicemail_limit", f"{len(vms)} voicemails in 7 days", retry_at=first + timedelta(days=7, minutes=1))
        # same-day rule (candidate-local date)
        z = ZoneInfo(zones[0])
        if not is_callback and any((c.ended_at or c.created_at).astimezone(z).date() == now.astimezone(z).date() for c in vms):
            tomorrow = (now.astimezone(z) + timedelta(days=1)).replace(hour=start.hour, minute=start.minute, second=0, microsecond=0)
            return GateResult(False, "voicemail_same_day", "Voicemail already left today", retry_at=tomorrow.astimezone(tzs.timezone.utc))

    return GateResult(True)
