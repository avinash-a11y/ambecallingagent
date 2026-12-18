"""Load the internal ARIA trial: a recruiter, a draft "Indeed applicants" campaign and the tester phone numbers.

Reads a CSV (default trial/trial_leads.csv, git-ignored) with columns:
    include,first_name,last_name,phone,email,note
Only rows with include=yes are loaded. The campaign is left in DRAFT: nobody is called until someone presses Start
(POST /api/v1/campaigns/{id}/start) or runs this script with --start.

Usage:
    ADMIN_EMAIL=... ADMIN_PASSWORD=... python scripts/load_trial_campaign.py \
        --base https://ambe-aria-backend.vercel.app --recruiter-name "Recruiter Name" --recruiter-email recruiter@example.com
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone


def call(base: str, method: str, path: str, token: str | None = None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base.rstrip("/") + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path} -> {e.code}: {e.read().decode()[:400]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.getenv("PUBLIC_BASE_URL", "https://ambe-aria-backend.vercel.app"))
    ap.add_argument("--csv", default="trial/trial_leads.csv")
    ap.add_argument("--recruiter-name", required=True)
    ap.add_argument("--recruiter-email", required=True)
    ap.add_argument("--campaign-name", default="Indeed applicants - internal trial")
    ap.add_argument("--specialty", default="Registered Nurse")
    ap.add_argument("--start", action="store_true", help="Start the campaign right away (places real calls)")
    a = ap.parse_args()

    email, password = os.getenv("ADMIN_EMAIL") or os.getenv("ADMIN_BOOTSTRAP_EMAIL"), \
        os.getenv("ADMIN_PASSWORD") or os.getenv("ADMIN_BOOTSTRAP_PASSWORD")
    if not (email and password):
        sys.exit("Set ADMIN_EMAIL and ADMIN_PASSWORD (or the ADMIN_BOOTSTRAP_* pair).")
    token = call(a.base, "POST", "/api/v1/auth/login", body={"email": email, "password": password})["access_token"]

    with open(a.csv, newline="") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("include") or "").strip().lower() == "yes"]
    if not rows:
        sys.exit("No rows with include=yes.")

    recs = call(a.base, "GET", "/api/v1/recruiters", token)
    recs = recs["items"] if isinstance(recs, dict) else recs
    rec = next((r for r in recs if (r.get("email") or "").lower() == a.recruiter_email.lower()), None)
    if not rec:
        rec = call(a.base, "POST", "/api/v1/recruiters", token,
                   {"name": a.recruiter_name, "email": a.recruiter_email, "calendar_email": a.recruiter_email})
    print(f"Recruiter: {rec['name']} ({rec['id']})")

    camp = call(a.base, "POST", "/api/v1/campaigns", token, {
        "name": a.campaign_name, "description": "Internal trial: Ambe staff play Indeed applicants and give feedback.",
        "source_type": "manual", "source_params": {"application_source": "Indeed", "lead_source": "new_applicant"},
        "recruiter_id": rec["id"], "concurrency_limit": 2})
    print(f"Campaign: {camp['name']} ({camp['id']}) status={camp.get('status')}")

    now = datetime.now(timezone.utc).isoformat()
    leads = [{"phone": r["phone"], "first_name": r["first_name"], "last_name": r["last_name"], "email": r["email"],
              "specialty": a.specialty, "recruiter_email": a.recruiter_email, "source": "new_applicant",
              "lead_source_note": "you applied to Ambe Healthcare Staffing through Indeed",
              "consent": True, "consent_date": now, "consent_source": "internal trial tester (Ambe staff)"} for r in rows]
    print("Leads:", call(a.base, "POST", f"/api/v1/campaigns/{camp['id']}/leads", token, leads))

    settings = call(a.base, "GET", "/api/v1/settings", token)
    current = set(settings.get("test_numbers") or [])
    digits = lambda p: "".join(ch for ch in p if ch.isdigit())  # noqa: E731
    new = sorted(current | {"+1" + digits(r["phone"])[-10:] for r in rows})
    call(a.base, "PUT", "/api/v1/settings", token, {"test_numbers": new})
    print(f"Test numbers allow-listed: {len(new)}")

    if a.start:
        print("Started:", call(a.base, "POST", f"/api/v1/campaigns/{camp['id']}/start", token))
    else:
        print("Campaign left in DRAFT. Start it from the dashboard or POST /api/v1/campaigns/{id}/start when ready.")


if __name__ == "__main__":
    main()
