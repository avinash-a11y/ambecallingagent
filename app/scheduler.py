"""In-process scheduler (SCHEDULER_MODE=inprocess) + Celery wiring (SCHEDULER_MODE=celery).

Production recommendation: run ``celery -A app.celery_app worker`` + ``celery -A app.celery_app beat`` and set
SCHEDULER_MODE=celery on the API so only Celery runs jobs. The in-process loop is for dev and single-box
deploys; with several API workers it takes a PostgreSQL advisory lock so only ONE worker runs the jobs.
"""
from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import text

from . import db as dbmod
from .jobs import SCHEDULE

log = logging.getLogger("aria.scheduler")
_stop = threading.Event()
_thread: threading.Thread | None = None
LOCK_ID = 7_272_001


def _loop() -> None:
    next_run = {name: 0.0 for name in SCHEDULE}
    conn = None
    if dbmod.engine.dialect.name == "postgresql":
        conn = dbmod.engine.connect()
    while not _stop.is_set():
        if conn is not None:  # leader election across API workers
            have = conn.execute(text("SELECT pg_try_advisory_lock(:i)"), {"i": LOCK_ID}).scalar()
            conn.commit()
            if not have:
                _stop.wait(10)
                continue
        now = time.time()
        for name, (fn, every) in SCHEDULE.items():
            if now >= next_run[name]:
                next_run[name] = now + every
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    log.exception("job %s failed", name)
        _stop.wait(1)
    if conn is not None:
        conn.close()


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="aria-scheduler", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
