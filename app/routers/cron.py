"""Serverless scheduler: Vercel Cron (or any external pinger) calls this once a minute.

On Vercel there is no long-running process, so SCHEDULER_MODE=off and this endpoint runs the same jobs the
in-process scheduler would (dialer tick, notifications, hold release, JobDiva retries, stuck-call
reconciliation, campaign refresh, daily summary).  Auth: ``Authorization: Bearer <CRON_SECRET>`` — Vercel sends
this automatically when the CRON_SECRET env var is set on the project.
"""
from __future__ import annotations

import hmac
import logging
import os
import time

from fastapi import APIRouter, Header, HTTPException

from ..jobs import SCHEDULE

log = logging.getLogger("aria.cron")
router = APIRouter(prefix="/api/v1/internal", tags=["Internal"])

WINDOW_SECS = float(os.environ.get("CRON_WINDOW_SECS", "50"))  # keep inside the function's max duration


def _check(authorization: str | None) -> None:
    secret = os.environ.get("CRON_SECRET", "")
    if not secret:
        raise HTTPException(503, "CRON_SECRET is not configured")
    got = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(got.encode(), secret.encode()):
        raise HTTPException(401, "invalid cron secret")


def run_cycle(window: float = WINDOW_SECS) -> dict:
    start = time.time()
    deadline = start + window
    ran: dict[str, int] = {}
    errors: dict[str, str] = {}
    next_run = {}
    for name in SCHEDULE:
        # Every job runs at the start of each invocation (all are idempotent sweeps), so it works whether the
        # pinger fires every minute (Pro / external pinger) or every 15 minutes (Vercel Hobby schedules).
        # Fast jobs (<= 20 s) then repeat inside the window; slow jobs run once.
        next_run[name] = start
    while True:
        now = time.time()
        for name, (fn, every) in SCHEDULE.items():
            if now >= next_run[name]:
                next_run[name] = now + every if every <= 20 else float("inf")
                try:
                    fn()
                    ran[name] = ran.get(name, 0) + 1
                except Exception as exc:  # noqa: BLE001
                    log.exception("job %s failed", name)
                    errors[name] = str(exc)[:200]
        nxt = min(next_run.values())
        if nxt == float("inf") or nxt >= deadline:
            break
        time.sleep(max(0.0, min(nxt - time.time(), deadline - time.time())))
    return {"ran": ran, "errors": errors, "seconds": round(time.time() - start, 1)}


@router.get("/cron/tick", summary="Run due background jobs (Vercel Cron, every minute)")
def cron_tick(authorization: str | None = Header(default=None)) -> dict:
    _check(authorization)
    return run_cycle()
