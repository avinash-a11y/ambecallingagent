#!/usr/bin/env python3
"""Verify JobDiva credentials and SEE the real field names, so the candidate/job mapping can be confirmed in 1 minute.

    JOBDIVA_CLIENT_ID=... JOBDIVA_USERNAME=... JOBDIVA_PASSWORD=... python scripts/jobdiva_probe.py [--hotlist 123] [--candidate 456]
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("ENV", "test"); os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
from app.config import get_config  # noqa: E402
from app.integrations.jobdiva import JobDivaClient, _rows  # noqa: E402

ap = argparse.ArgumentParser(); ap.add_argument("--hotlist", type=int); ap.add_argument("--candidate", type=int); a = ap.parse_args()
c = get_config()
jd = JobDivaClient(c.jobdiva_base_url, c.jobdiva_client_id, c.jobdiva_username, c.jobdiva_password, c.jobdiva_auth_scheme)
print("auth ok:", jd.ping())
lists = _rows(jd._request("GET", "/apiv2/bi/CandidateHotlistList"))
print(f"candidate hotlists ({len(lists)}):", json.dumps(lists[:10], indent=1)[:1500])
if a.hotlist:
    rows = _rows(jd._request("GET", "/apiv2/bi/CandidateHotlistDetail", params={"hotlistId": a.hotlist}))
    print(f"hotlist {a.hotlist}: {len(rows)} rows; first row keys:", sorted(rows[0].keys()) if rows else None)
    cands = jd.hotlist_candidates(a.hotlist, limit=3)
    for x in cands: print("  parsed ->", {k: v for k, v in x.__dict__.items() if k != "raw"})
if a.candidate:
    rows = _rows(jd._request("GET", "/apiv2/bi/CandidateDetail", params={"candidateId": a.candidate}))
    print("CandidateDetail keys:", sorted(rows[0].keys()) if rows else None)
    print("parsed ->", {k: v for k, v in jd.get_candidate(a.candidate).__dict__.items() if k != "raw"})
print("note actions:", jd.note_action, "/", jd.task_action, "(created on first write if missing)")
