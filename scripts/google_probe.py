#!/usr/bin/env python3
"""Verify Google domain-wide delegation for a recruiter mailbox: reads free/busy and (optionally) sends a test e-mail.

    GOOGLE_SERVICE_ACCOUNT_JSON=/path/key.json python scripts/google_probe.py recruiter@ambe.com [--send-to you@ambe.com]
"""
import argparse, os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("ENV", "test"); os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
from app.config import get_config  # noqa: E402
from app.integrations.google import GmailSender, GoogleAuth, GoogleCalendar, _load_service_account  # noqa: E402

ap = argparse.ArgumentParser(); ap.add_argument("recruiter_email"); ap.add_argument("--send-to"); a = ap.parse_args()
auth = GoogleAuth(_load_service_account(get_config().google_service_account_json))
cal = GoogleCalendar(auth)
now = datetime.now(timezone.utc)
busy = cal.free_busy(a.recruiter_email, now, now + timedelta(days=7))
print(f"Calendar OK for {a.recruiter_email}: {len(busy)} busy block(s) in the next 7 days")
if a.send_to:
    mid = GmailSender(auth).send(from_email=a.recruiter_email, to=a.send_to, subject="ARIA test e-mail", body="Gmail delegation works.")
    print("Gmail OK, message id", mid)
