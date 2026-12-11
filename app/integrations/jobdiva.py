"""JobDiva REST API v2 adapter (https://api.jobdiva.com/swagger?group=Version%202).

Endpoints used (all confirmed in JobDiva's public Swagger):
  GET  /apiv2/authenticate?clientid&username&password        -> bearer token
  GET  /apiv2/bi/CandidateHotlistDetail?hotlistId            -> call lists (JobDiva "saved search" equivalent)
  POST /apiv2/jobdiva/searchCandidateProfile                 -> ad-hoc candidate search
  GET  /apiv2/bi/NewUpdatedCandidateRecords                  -> new applicants since last poll
  GET  /apiv2/bi/CandidateDetail?candidateId                 -> full candidate (incl. UDFs)
  GET  /apiv2/bi/NewUpdatedJobRecords                        -> open job orders
  POST /apiv2/jobdiva/createCandidateNote                    -> handoff note (+ tags, scenario flag, outcome)
  POST /apiv2/jobdiva/addCandidateNoteAction?typeName        -> make sure the "ARIA AI Call" note type exists
  POST /apiv2/jobdiva/updateCandidateUserfields              -> structured UDF write-back (optional)
  POST /apiv2/hotlist/addCandidatesToHotlist                 -> "ARIA Hot Leads" hotlist (optional)

JobDiva's v2 API has NO create-task endpoint, so recruiter tasks are written as notes with the
"ARIA Task" note type (and mirrored in the Ambe dashboard Tasks API). See docs/EXTERNAL_REQUIREMENTS.md.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

import httpx

from ..config import get_config
from .base import IntegrationError, RemoteCandidate, RemoteJob, log, pick

JD_DATE = "%m/%d/%Y %H:%M:%S"


def _rows(payload: Any) -> list[dict]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for k in ("data", "rows", "result", "results", "candidates", "jobs", "records"):
            v = payload.get(k)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
        return [payload]
    return []


def _udf_lookup(raw: dict, name: str) -> Optional[str]:
    if not name:
        return None
    udfs = pick(raw, "udfs", "userfields", "user fields", default=None)
    if isinstance(udfs, dict):
        v = pick(udfs, name)
        return None if v is None else str(v)
    if isinstance(udfs, list):
        for u in udfs:
            if isinstance(u, dict):
                n = pick(u, "udfName", "name", "userfieldName", "field")
                if n and str(n).strip().lower() == name.strip().lower():
                    v = pick(u, "udfValue", "value", "userfieldValue")
                    return None if v is None else str(v)
    v = pick(raw, name)
    return None if v is None else str(v)


def _truthy(v: Optional[str]) -> Optional[bool]:
    if v is None:
        return None
    return str(v).strip().lower() in ("1", "y", "yes", "true", "t", "on", "consented", "opt-in")


def parse_candidate(raw: dict, udf_names: dict) -> Optional[RemoteCandidate]:
    cid = pick(raw, "candidateId", "id", "candidate id")
    if cid is None:
        return None
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return None
    phone = pick(raw, "cell phone", "cellphone", "mobile", "phone 1", "phone1", "phone", "home phone", "phone 2", default="") or ""
    consent_date = None
    cd = _udf_lookup(raw, udf_names.get("consent_date", ""))
    if cd:
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                consent_date = datetime.strptime(cd[:19], fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
    return RemoteCandidate(
        jobdiva_id=cid,
        first_name=str(pick(raw, "first name", "firstname", "first_name", default="") or "").strip(),
        last_name=str(pick(raw, "last name", "lastname", "last_name", default="") or "").strip(),
        phone=str(phone),
        email=str(pick(raw, "email", "email address", default="") or "").strip(),
        state=str(pick(raw, "state", default="") or "").strip().upper()[:2],
        city=str(pick(raw, "city", default="") or "").strip(),
        specialty=str(_udf_lookup(raw, udf_names.get("specialty", "")) or pick(raw, "specialty", "title", "profession", default="") or "").strip(),
        consent=_truthy(_udf_lookup(raw, udf_names.get("consent", ""))),
        consent_date=consent_date,
        raw=raw,
    )


def parse_job(raw: dict) -> Optional[RemoteJob]:
    jid = pick(raw, "jobId", "id", "job id")
    if jid is None:
        return None
    try:
        jid = int(jid)
    except (TypeError, ValueError):
        return None
    weeks = pick(raw, "duration", "contract weeks", default=13)
    try:
        weeks = int(float(str(weeks).split()[0]))
    except (ValueError, IndexError):
        weeks = 13
    return RemoteJob(
        jobdiva_id=jid,
        title=str(pick(raw, "job title", "title", "position title", default="") or ""),
        specialty=str(pick(raw, "specialty", "job title", "title", default="") or ""),
        state=str(pick(raw, "state", default="") or "").upper()[:2],
        city=str(pick(raw, "city", default="") or ""),
        start_date=str(pick(raw, "start date", "startdate", default="") or ""),
        contract_weeks=weeks,
        shift=str(pick(raw, "shift", default="") or ""),
        credentials=str(pick(raw, "skills", "requirements", default="") or "")[:300],
        status=str(pick(raw, "status", "job status", default="") or ""),
        raw=raw,
    )


class JobDivaClient:
    live = True

    def __init__(self, base_url: str, client_id: str, username: str, password: str, scheme: str = "Bearer",
                 http: Optional[httpx.Client] = None):
        self.base_url = base_url.rstrip("/")
        self.client_id, self.username, self.password, self.scheme = client_id, username, password, scheme
        self._http = http or httpx.Client(timeout=45)
        self._token: Optional[str] = None
        self._token_at = 0.0
        self._lock = threading.Lock()
        cfg = get_config()
        self.udf_names: dict = json.loads(cfg.jobdiva_udf_names or "{}")
        self.udf_ids: dict = json.loads(cfg.jobdiva_udf_ids or "{}")
        self.note_action = cfg.jobdiva_note_action
        self.task_action = cfg.jobdiva_task_note_action
        self._actions_ready = False

    # ---- plumbing -----------------------------------------------------
    def _auth(self, force: bool = False) -> str:
        with self._lock:
            if self._token and not force and time.time() - self._token_at < 20 * 3600:
                return self._token
            try:
                r = self._http.get(
                    f"{self.base_url}/apiv2/authenticate",
                    params={"clientid": self.client_id, "username": self.username, "password": self.password},
                )
            except httpx.HTTPError as e:
                raise IntegrationError(f"JobDiva auth network error: {e}") from e
            if r.status_code != 200:
                raise IntegrationError(f"JobDiva auth failed ({r.status_code}): {r.text[:200]}", retryable=r.status_code >= 500, status=r.status_code)
            tok = r.text.strip().strip('"')
            if r.headers.get("content-type", "").startswith("application/json"):
                try:
                    j = r.json()
                    tok = j if isinstance(j, str) else (j.get("token") or j.get("access_token") or tok)
                except ValueError:
                    pass
            self._token, self._token_at = tok, time.time()
            return tok

    def _headers(self, force: bool = False) -> dict:
        tok = self._auth(force)
        return {"Authorization": f"{self.scheme} {tok}".strip()}

    def _request(self, method: str, path: str, *, params: Optional[dict] = None, body: Any = None) -> Any:
        for attempt in (1, 2):
            try:
                r = self._http.request(method, f"{self.base_url}{path}", params=params, json=body, headers=self._headers(force=attempt == 2))
            except httpx.HTTPError as e:
                raise IntegrationError(f"JobDiva network error: {e}") from e
            if r.status_code == 401 and attempt == 1:
                continue
            if r.status_code >= 400:
                raise IntegrationError(
                    f"JobDiva {method} {path} -> {r.status_code}: {r.text[:300]}",
                    retryable=r.status_code >= 500 or r.status_code == 429, status=r.status_code,
                )
            if not r.content:
                return None
            try:
                return r.json()
            except ValueError:
                return r.text
        raise IntegrationError("JobDiva auth rejected twice", retryable=False)

    # ---- lead sources ---------------------------------------------------
    def get_candidate(self, candidate_id: int) -> Optional[RemoteCandidate]:
        rows = _rows(self._request("GET", "/apiv2/bi/CandidateDetail", params={"candidateId": candidate_id}))
        return parse_candidate(rows[0], self.udf_names) if rows else None

    def hotlist_candidates(self, hotlist_id: int, limit: int = 500) -> list[RemoteCandidate]:
        rows = _rows(self._request("GET", "/apiv2/bi/CandidateHotlistDetail", params={"hotlistId": hotlist_id}))
        out: list[RemoteCandidate] = []
        for row in rows[:limit]:
            cand = parse_candidate(row, self.udf_names)
            if cand is None:
                continue
            if not cand.phone:  # hotlist rows may carry ids only -> hydrate
                full = self.get_candidate(cand.jobdiva_id)
                cand = full or cand
            out.append(cand)
        return out

    def search_candidates(self, *, state: str = "", city: str = "", first_name: str = "", last_name: str = "",
                          udfs: Optional[dict[str, str]] = None, limit: int = 200) -> list[RemoteCandidate]:
        body: dict[str, Any] = {"maxreturned": limit, "includeUdfs": list(self.udf_names.values())}
        if state:
            body["state"] = state
        if city:
            body["city"] = city
        if first_name:
            body["firstName"] = first_name
        if last_name:
            body["lastName"] = last_name
        if udfs:
            body["searchForUdfs"] = [{"udfName": k, "udfValue": v} for k, v in udfs.items()]
        rows = _rows(self._request("POST", "/apiv2/jobdiva/searchCandidateProfile", body=body))
        return [c for c in (parse_candidate(r, self.udf_names) for r in rows) if c]

    def new_applicants(self, since: datetime, until: Optional[datetime] = None, page_size: int = 200) -> list[RemoteCandidate]:
        until = until or datetime.now(timezone.utc)
        out: list[RemoteCandidate] = []
        for page in range(1, 20):
            rows = _rows(self._request("GET", "/apiv2/bi/NewUpdatedCandidateRecords", params={
                "fromDate": since.strftime(JD_DATE), "toDate": until.strftime(JD_DATE),
                "pageNumber": page, "pageSize": page_size,
                **({"userFieldsName": list(self.udf_names.values())} if self.udf_names else {}),
            }))
            out += [c for c in (parse_candidate(r, self.udf_names) for r in rows) if c]
            if len(rows) < page_size:
                break
        return out

    def open_jobs(self, since: Optional[datetime] = None) -> list[RemoteJob]:
        since = since or datetime(2020, 1, 1, tzinfo=timezone.utc)
        jobs: list[RemoteJob] = []
        for page in range(1, 20):
            rows = _rows(self._request("GET", "/apiv2/bi/NewUpdatedJobRecords", params={
                "fromDate": since.strftime(JD_DATE), "toDate": datetime.now(timezone.utc).strftime(JD_DATE),
                "pageNumber": page, "pageSize": 200,
            }))
            jobs += [j for j in (parse_job(r) for r in rows) if j]
            if len(rows) < 200:
                break
        return [j for j in jobs if "open" in j.status.lower() or not j.status]

    # ---- write-back -----------------------------------------------------
    def ensure_note_actions(self) -> None:
        if self._actions_ready:
            return
        for name in (self.note_action, self.task_action):
            try:
                self._request("POST", "/apiv2/jobdiva/addCandidateNoteAction", params={"typeName": name})
            except IntegrationError as e:  # already exists / no permission -> note still works
                log.info("addCandidateNoteAction(%s): %s", name, e)
        self._actions_ready = True

    def create_note(self, candidate_id: int, text: str, *, recruiter_jobdiva_id: Optional[int] = None, task: bool = False) -> str:
        self.ensure_note_actions()
        body: dict[str, Any] = {
            "candidateid": candidate_id, "note": text,
            "action": self.task_action if task else self.note_action,
        }
        if recruiter_jobdiva_id:
            body["recruiterid"] = recruiter_jobdiva_id
        res = self._request("POST", "/apiv2/jobdiva/createCandidateNote", body=body)
        if isinstance(res, dict):
            return str(pick(res, "noteId", "id", "result", default="ok"))
        return str(res or "ok")

    def update_udfs(self, candidate_id: int, values: dict[str, str]) -> None:
        """values keyed by UDF *name*; only names present in JOBDIVA_UDF_IDS are written."""
        fields = [{"userfieldId": int(self.udf_ids[k]), "userfieldValue": v} for k, v in values.items() if k in self.udf_ids]
        if not fields:
            return
        self._request("POST", "/apiv2/jobdiva/updateCandidateUserfields",
                      body={"candidateid": candidate_id, "overwrite": True, "userfields": fields})

    def add_to_hotlist(self, hotlist_id: int, candidate_ids: Iterable[int]) -> None:
        if not hotlist_id:
            return
        self._request("POST", "/apiv2/hotlist/addCandidatesToHotlist",
                      body={"hotListid": hotlist_id, "candidateIds": list(candidate_ids)})

    def ping(self) -> bool:
        self._auth(force=True)
        return True


class MockJobDiva:
    """In-memory JobDiva used when no credentials are configured and in tests."""

    live = False

    def __init__(self):
        self.candidates: dict[int, RemoteCandidate] = {}
        self.hotlists: dict[int, list[int]] = {}
        self.jobs: list[RemoteJob] = []
        self.notes: list[dict] = []
        self.udf_writes: list[dict] = []
        self.hotlist_adds: list[dict] = []
        self.fail_notes = False
        self.udf_names: dict = {}

    def get_candidate(self, candidate_id: int):
        return self.candidates.get(candidate_id)

    def hotlist_candidates(self, hotlist_id: int, limit: int = 500):
        return [self.candidates[i] for i in self.hotlists.get(hotlist_id, []) if i in self.candidates][:limit]

    def search_candidates(self, *, state="", city="", first_name="", last_name="", udfs=None, limit=200):
        return [c for c in self.candidates.values() if (not state or c.state == state)][:limit]

    def new_applicants(self, since, until=None, page_size=200):
        return list(self.candidates.values())

    def open_jobs(self, since=None):
        return list(self.jobs)

    def create_note(self, candidate_id: int, text: str, *, recruiter_jobdiva_id=None, task: bool = False) -> str:
        if self.fail_notes:
            raise IntegrationError("mock JobDiva down")
        nid = f"mock-note-{len(self.notes) + 1}"
        self.notes.append({"id": nid, "candidate_id": candidate_id, "text": text, "task": task, "recruiter": recruiter_jobdiva_id})
        return nid

    def update_udfs(self, candidate_id: int, values: dict[str, str]) -> None:
        self.udf_writes.append({"candidate_id": candidate_id, "values": values})

    def add_to_hotlist(self, hotlist_id: int, candidate_ids) -> None:
        self.hotlist_adds.append({"hotlist_id": hotlist_id, "candidate_ids": list(candidate_ids)})

    def ping(self) -> bool:
        return True


def build_jobdiva():
    c = get_config()
    if c.jobdiva_live:
        return JobDivaClient(c.jobdiva_base_url, c.jobdiva_client_id, c.jobdiva_username, c.jobdiva_password, c.jobdiva_auth_scheme)
    return MockJobDiva()
