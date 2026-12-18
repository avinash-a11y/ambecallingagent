"""End-to-end check of a running ARIA backend over HTTP: every admin-panel API writes and reads back, then a campaign
runs through the dialer (simulated calls while no phone line is attached) and every result is checked in the dashboard
APIs.  Creates clearly-labelled "E2E" records with fictional 555 numbers; settings and templates it touches are restored.

    ADMIN_EMAIL=... ADMIN_PASSWORD=... python scripts/e2e_check.py --base https://ambe-aria-backend.vercel.app
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time

import httpx

ok_count = 0
failures: list[str] = []


def check(cond: bool, label: str, detail: object = "") -> None:
    global ok_count
    if cond:
        ok_count += 1
        print(f"  ok   {label}")
    else:
        failures.append(label)
        print(f"  FAIL {label}  {str(detail)[:300]}")


def items(x):
    """List endpoints return either a list or a page {items, total}."""
    return x.get("items", []) if isinstance(x, dict) else x


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    api = args.base.rstrip("/") + "/api/v1"
    email = os.environ.get("ADMIN_EMAIL") or os.environ["ADMIN_BOOTSTRAP_EMAIL"]
    password = os.environ.get("ADMIN_PASSWORD") or os.environ["ADMIN_BOOTSTRAP_PASSWORD"]
    run = f"{int(time.time()) % 100000:05d}"
    nums = [f"+1201555{random.randint(1000, 9999)}" for _ in range(8)]
    h = httpx.Client(timeout=120)

    print("auth")
    r = h.post(f"{api}/auth/login", json={"email": email, "password": password})
    check(r.status_code == 200, "admin login", r.text)
    h.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
    check(h.get(f"{api}/auth/me").json().get("role") == "admin", "auth/me is admin")
    status = h.get(f"{api}/status").json()
    print("  integrations:", status.get("integrations", status))

    print("settings")
    before = h.get(f"{api}/settings").json()
    check("simulated_outcome" in before, "settings readable (incl. simulation settings)", list(before)[:5])
    r = h.put(f"{api}/settings", json={"simulated_outcome": "booked", "global_concurrency": max(5, int(before.get("global_concurrency", 3)))})
    check(r.status_code == 200 and r.json()["simulated_outcome"] == "booked", "settings saved", r.text)
    check(h.get(f"{api}/settings").json()["simulated_outcome"] == "booked", "settings read back")

    print("recruiters")
    r = h.post(f"{api}/recruiters", json={"name": f"E2E Recruiter {run}", "email": f"e2e.recruiter.{run}@ambe.test"})
    check(r.status_code == 201, "recruiter created", r.text)
    rec = r.json()
    r = h.patch(f"{api}/recruiters/{rec['id']}", json={"meeting_minutes": 20, "phone": "+12015550199"})
    check(r.status_code == 200 and r.json()["phone"] == "+12015550199", "recruiter updated")
    check(any(x["id"] == rec["id"] for x in items(h.get(f"{api}/recruiters").json())), "recruiter listed")
    r = h.get(f"{api}/recruiters/{rec['id']}/availability")
    check(r.status_code == 200, "recruiter availability preview", r.text)

    print("users")
    r = h.post(f"{api}/users", json={"email": f"e2e.user.{run}@ambe.test", "name": "E2E User", "password": "E2e-Passw0rd-123",
                                      "role": "recruiter", "recruiter_id": rec["id"]})
    check(r.status_code == 201, "dashboard user created", r.text)
    uid = r.json().get("id")
    r = h.patch(f"{api}/users/{uid}", json={"name": "E2E User (renamed)"})
    check(r.status_code == 200 and r.json()["name"] == "E2E User (renamed)", "user updated")
    r = httpx.post(f"{api}/auth/login", json={"email": f"e2e.user.{run}@ambe.test", "password": "E2e-Passw0rd-123"}, timeout=60)
    check(r.status_code == 200 and r.json()["user"]["role"] == "recruiter", "new user can log in")
    h.patch(f"{api}/users/{uid}", json={"active": False})

    print("open orders")
    r = h.post(f"{api}/open-orders", json={"title": "E2E Cath Lab RN", "specialty": "Cath Lab", "state": "TX"})
    check(r.status_code == 201, "open order created", r.text)
    oid = r.json()["id"]
    r = h.patch(f"{api}/open-orders/{oid}", json={"shift": "Days"})
    check(r.status_code == 200 and r.json()["shift"] == "Days", "open order updated")
    check(any(o["id"] == oid for o in items(h.get(f"{api}/open-orders").json())), "open order listed")
    check(h.delete(f"{api}/open-orders/{oid}").status_code in (200, 204), "open order closed")

    print("templates")
    tpls = items(h.get(f"{api}/templates").json())
    check(len(tpls) > 0, "templates listed", tpls)
    t = tpls[0]
    r = h.put(f"{api}/templates/{t['key']}", json={"subject": t.get("subject"), "body": t["body"] + " "})
    check(r.status_code == 200, "template saved", r.text)
    check(h.post(f"{api}/templates/{t['key']}/preview").status_code == 200, "template preview")
    h.put(f"{api}/templates/{t['key']}", json={"subject": t.get("subject"), "body": t["body"]})  # restore

    print("DNC")
    dnc_num = nums[7]
    r = h.post(f"{api}/dnc", json={"phone": dnc_num, "reason": "E2E check"})
    check(r.status_code == 201, "DNC added", r.text)
    check(any(e["phone"] == dnc_num for e in h.get(f"{api}/dnc", params={"q": dnc_num[-4:]}).json()["items"]), "DNC listed")
    r = h.request("DELETE", f"{api}/dnc/{dnc_num}", json={"reason": "E2E check cleanup"})
    check(r.status_code == 200, "DNC removed with reason", r.text)
    check(h.get(f"{api}/dnc/audit").status_code == 200, "DNC audit trail")

    print("campaign + leads")
    r = h.post(f"{api}/campaigns", json={"name": f"E2E Indeed applicants {run}", "recruiter_id": rec["id"], "concurrency_limit": 5,
                                          "source_params": {"application_source": "Indeed", "lead_source": "new_applicant"}})
    check(r.status_code == 201, "campaign created", r.text)
    camp = r.json()
    leads = [{"phone": nums[i], "first_name": f"E2E{i}", "last_name": "Applicant", "email": f"e2e{i}.{run}@example.com",
              "state": "NJ", "specialty": "ICU RN", "source": "new_applicant", "consent": True} for i in range(3)]
    r = h.post(f"{api}/campaigns/{camp['id']}/leads", json=leads)
    check(r.status_code == 200 and r.json().get("added", 0) == 3, "3 leads imported", r.text)
    r = h.patch(f"{api}/campaigns/{camp['id']}", json={"description": "E2E run"})
    check(r.status_code == 200 and r.json()["description"] == "E2E run", "campaign updated")
    check(h.post(f"{api}/campaigns/{camp['id']}/start").json()["status"] == "active", "campaign started")
    r = h.post(f"{api}/dialer/tick")
    check(r.status_code == 200 and r.json().get("dialed", 0) >= 3, "dialer placed the campaign calls", r.text)
    time.sleep(2)

    print("results in the dashboard APIs")
    calls = h.get(f"{api}/calls", params={"campaign_id": camp["id"], "include_blocked": "false"}).json()
    check(calls["total"] == 3, "3 campaign calls in call log", calls)
    for c in calls["items"]:
        check(c["outcome"] == "booked" and c["status"] == "completed", f"call {c['id'][:8]} completed + booked", c)
    if calls["items"]:
        cid = calls["items"][0]["id"]
        d = h.get(f"{api}/calls/{cid}").json()
        check(bool(d.get("transcript")) and bool(d.get("handoff")), "call detail has transcript + JobDiva handoff", list(d))
        check((d.get("handoff") or {}).get("meeting") is not None, "handoff includes the meeting")
        tr = h.get(f"{api}/calls/{cid}/transcript", params={"format": "text"})
        check(tr.status_code == 200 and "ARIA" in tr.text, "transcript as text")
    meetings = h.get(f"{api}/meetings").json()
    mitems = meetings.get("items", meetings) if isinstance(meetings, dict) else meetings
    check(sum(1 for m in mitems if (m.get("recruiter_id") == rec["id"] or m.get("recruiter") == rec["name"])) >= 3,
          "3 meetings booked with the E2E recruiter", mitems[:2])
    notes = h.get(f"{api}/notifications").json()
    check((notes.get("total") if isinstance(notes, dict) else len(notes)) > 0, "notifications logged")
    leadq = h.get(f"{api}/campaigns/{camp['id']}/leads").json()
    litems = leadq.get("items", leadq) if isinstance(leadq, dict) else leadq
    check(all(l["status"] == "done" for l in litems), "campaign queue entries done", litems)
    cands = h.get(f"{api}/candidates", params={"q": "E2E0"}).json()
    citems = cands.get("items", cands) if isinstance(cands, dict) else cands
    check(len(citems) >= 1, "candidate searchable", cands)
    if citems:
        cd = h.get(f"{api}/candidates/{citems[0]['id']}").json()
        prof = cd.get("profile") or (cd.get("candidate") or {}).get("profile") or {}
        check(prof.get("years_experience") == 5 and prof.get("looking_for_role") is True, "candidate profile saved from the call", prof)

    print("each outcome through a test call")
    for i, (scenario, outcome) in enumerate([("callback", "callback"), ("voicemail", "voicemail"),
                                             ("not_interested", "declined"), ("human_now", "escalated")]):
        r = h.post(f"{api}/calls/test", json={"phone": nums[3 + i], "first_name": f"E2E{scenario}", "last_name": "Tester",
                                              "email": f"e2e.{scenario}.{run}@example.com", "state": "NJ",
                                              "recruiter_id": rec["id"], "scenario": scenario})
        check(r.status_code == 200 and r.json().get("outcome") == outcome, f"test call '{scenario}' -> {outcome}", r.text)
    tasks = h.get(f"{api}/tasks").json()
    check((tasks.get("total") if isinstance(tasks, dict) else len(tasks)) > 0, "follow-up tasks created")

    print("reporting")
    check(h.get(f"{api}/kpis").status_code == 200, "KPIs")
    ov = h.get(f"{api}/overview")
    check(ov.status_code == 200, "overview", ov.text)
    check(h.get(f"{api}/queue").status_code == 200, "queue")
    check(h.get(f"{api}/audit-log").status_code == 200, "audit log")
    ev = items(h.get(f"{api}/webhooks/events").json())
    check(any(e["source"] == "simulator" and e["status"] == "processed" for e in ev), "post-call events stored + processed")

    print("cleanup")
    check(h.post(f"{api}/campaigns/{camp['id']}/stop").json()["status"] == "completed", "campaign stopped")
    h.patch(f"{api}/recruiters/{rec['id']}", json={"active": False, "accepts_bookings": False})
    h.put(f"{api}/settings", json={k: before[k] for k in ("simulated_outcome", "global_concurrency")})

    print(f"\n{ok_count} checks passed, {len(failures)} failed")
    for f in failures:
        print("  -", f)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
