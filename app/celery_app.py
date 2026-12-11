"""Celery app: ``celery -A app.celery_app worker -l info`` and ``celery -A app.celery_app beat -l info``."""
from __future__ import annotations

from celery import Celery

from .config import get_config
from .jobs import SCHEDULE

cfg = get_config()
celery = Celery("aria", broker=cfg.redis_url, backend=cfg.redis_url)
celery.conf.timezone = "UTC"
celery.conf.task_acks_late = True
celery.conf.worker_prefetch_multiplier = 1

for _name, (_fn, _every) in SCHEDULE.items():
    celery.task(name=f"aria.{_name}")(_fn)

celery.conf.beat_schedule = {
    name: {"task": f"aria.{name}", "schedule": float(every), "options": {"expires": max(every * 2, 30)}}
    for name, (_fn, every) in SCHEDULE.items()
}
