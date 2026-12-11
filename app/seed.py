"""First-boot seed: message templates, initial open orders (SOW F7), optional bootstrap admin, system campaign."""
from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_config
from .models import OpenOrder, User
from .security import hash_password
from .services import dialer, notifications

log = logging.getLogger("aria.seed")

# SOW F7 initial list. Rate is ALWAYS "Recruiter to advise".
INITIAL_ORDERS = [
    ("ICU RN", "ICU", "CA"), ("ER/ED RN", "ER", "NY"), ("OR/Surgical Tech", "OR", "GA"), ("Oncology RN", "Oncology", "OR"),
    ("Pediatrics RN", "Pediatrics", "CA"), ("Med-Surg RN", "Med-Surg", "CA"), ("Med-Surg RN", "Med-Surg", "NY"),
    ("Med-Surg RN", "Med-Surg", "GA"), ("Med-Surg RN", "Med-Surg", "OR"), ("NICU RN", "NICU", "NY"), ("Telemetry RN", "Telemetry", "GA"),
]


def seed(db: Session) -> None:
    cfg = get_config()
    notifications.seed_templates(db)
    dialer.get_system_campaign(db)
    if (db.scalar(select(func.count()).select_from(OpenOrder)) or 0) == 0:
        for title, spec, st in INITIAL_ORDERS:
            db.add(OpenOrder(title=title, specialty=spec, state=st, start_date="ASAP", contract_weeks=13,
                             credentials="Active RN/state licence; see recruiter", updated_by="seed"))
    if cfg.admin_bootstrap_password and not db.scalar(select(User).where(User.email == cfg.admin_bootstrap_email.lower())):
        db.add(User(email=cfg.admin_bootstrap_email.lower(), name="Administrator", role="admin",
                    password_hash=hash_password(cfg.admin_bootstrap_password)))
        log.info("Bootstrap admin %s created", cfg.admin_bootstrap_email)
    db.commit()
