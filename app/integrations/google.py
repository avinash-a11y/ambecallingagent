"""Google Calendar + Gmail via a Workspace service account with domain-wide delegation.

The service account impersonates each recruiter (``subject``) so that
  * free/busy is read from the recruiter's real calendar,
  * meetings are created ON the recruiter's calendar (organizer = recruiter, Google Meet link),
  * confirmation e-mails are sent FROM the recruiter's address.
Scopes to authorise in Admin Console -> Security -> API controls -> Domain-wide delegation:
  https://www.googleapis.com/auth/calendar
  https://www.googleapis.com/auth/gmail.send
(No external SDK: the OAuth JWT-bearer grant is done with PyJWT + httpx.)
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional

import httpx
import jwt

from ..config import get_config
from .base import EventResult, IntegrationError

TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/gmail.send"


def _load_service_account(value: str) -> dict:
    value = value.strip()
    if value.startswith("{"):
        return json.loads(value)
    if os.path.exists(value):
        with open(value) as f:
            return json.load(f)
    # allow base64-encoded JSON in env (handy for container secrets)
    return json.loads(base64.b64decode(value).decode())


class GoogleAuth:
    def __init__(self, info: dict, http: Optional[httpx.Client] = None):
        self.info = info
        self._http = http or httpx.Client(timeout=30)
        self._cache: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def token(self, subject: str) -> str:
        with self._lock:
            tok = self._cache.get(subject)
            if tok and tok[1] > time.time() + 120:
                return tok[0]
            now = int(time.time())
            assertion = jwt.encode(
                {"iss": self.info["client_email"], "sub": subject, "scope": SCOPES, "aud": TOKEN_URI,
                 "iat": now, "exp": now + 3000},
                self.info["private_key"], algorithm="RS256",
            )
            try:
                r = self._http.post(TOKEN_URI, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
            except httpx.HTTPError as e:
                raise IntegrationError(f"Google token network error: {e}") from e
            if r.status_code != 200:
                raise IntegrationError(
                    f"Google token for {subject} failed ({r.status_code}): {r.text[:250]} "
                    "(check domain-wide delegation + scopes + that the user exists)",
                    retryable=r.status_code >= 500, status=r.status_code,
                )
            j = r.json()
            self._cache[subject] = (j["access_token"], time.time() + int(j.get("expires_in", 3600)))
            return j["access_token"]


class GoogleCalendar:
    live = True

    def __init__(self, auth: GoogleAuth, send_invites: bool = True, http: Optional[httpx.Client] = None):
        self.auth, self.send_invites = auth, send_invites
        self._http = http or httpx.Client(timeout=30)

    def _req(self, method: str, subject: str, url: str, **kw) -> httpx.Response:
        h = {"Authorization": f"Bearer {self.auth.token(subject)}"}
        try:
            r = self._http.request(method, url, headers=h, **kw)
        except httpx.HTTPError as e:
            raise IntegrationError(f"Google network error: {e}") from e
        if r.status_code >= 400 and not (method == "DELETE" and r.status_code in (404, 410)):
            raise IntegrationError(f"Google {method} {url.split('?')[0]} -> {r.status_code}: {r.text[:300]}",
                                   retryable=r.status_code >= 500 or r.status_code == 429, status=r.status_code)
        return r

    def free_busy(self, calendar_email: str, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        r = self._req("POST", calendar_email, "https://www.googleapis.com/calendar/v3/freeBusy", json={
            "timeMin": start.astimezone(timezone.utc).isoformat(), "timeMax": end.astimezone(timezone.utc).isoformat(),
            "items": [{"id": calendar_email}],
        })
        cal = r.json().get("calendars", {}).get(calendar_email, {})
        if cal.get("errors"):
            raise IntegrationError(f"Calendar {calendar_email} not readable: {cal['errors']}", retryable=False)
        out = []
        for b in cal.get("busy", []):
            out.append((datetime.fromisoformat(b["start"].replace("Z", "+00:00")), datetime.fromisoformat(b["end"].replace("Z", "+00:00"))))
        return out

    def create_event(self, organizer_email: str, *, summary: str, description: str, start: datetime, end: datetime,
                     attendees: list[str], request_id: Optional[str] = None) -> EventResult:
        body = {
            "summary": summary, "description": description,
            "start": {"dateTime": start.astimezone(timezone.utc).isoformat(), "timeZone": "UTC"},
            "end": {"dateTime": end.astimezone(timezone.utc).isoformat(), "timeZone": "UTC"},
            "attendees": [{"email": a} for a in attendees if a],
            "conferenceData": {"createRequest": {"requestId": request_id or uuid.uuid4().hex,
                                                 "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
            "reminders": {"useDefault": True},
            "guestsCanModify": False,
        }
        url = ("https://www.googleapis.com/calendar/v3/calendars/primary/events"
               f"?conferenceDataVersion=1&sendUpdates={'all' if self.send_invites else 'none'}")
        j = self._req("POST", organizer_email, url, json=body).json()
        meet = j.get("hangoutLink")
        if not meet:
            for ep in (j.get("conferenceData") or {}).get("entryPoints", []):
                if ep.get("entryPointType") == "video":
                    meet = ep.get("uri")
        return EventResult(event_id=j["id"], meet_link=meet, html_link=j.get("htmlLink"), ical_uid=j.get("iCalUID"))

    def cancel_event(self, organizer_email: str, event_id: str) -> None:
        self._req("DELETE", organizer_email,
                  f"https://www.googleapis.com/calendar/v3/calendars/primary/events/{event_id}?sendUpdates=all")


class MockCalendar:
    live = False

    def __init__(self):
        self.busy: dict[str, list[tuple[datetime, datetime]]] = {}
        self.events: dict[str, dict] = {}
        self.fail_create = False

    def free_busy(self, calendar_email: str, start: datetime, end: datetime):
        return [(s, e) for s, e in self.busy.get(calendar_email, []) if e > start and s < end]

    def create_event(self, organizer_email: str, *, summary, description, start, end, attendees, request_id=None) -> EventResult:
        if self.fail_create:
            raise IntegrationError("mock calendar down")
        eid = f"mock_evt_{uuid.uuid4().hex[:10]}"
        self.events[eid] = {"organizer": organizer_email, "summary": summary, "description": description,
                            "start": start, "end": end, "attendees": attendees}
        self.busy.setdefault(organizer_email, []).append((start, end))
        return EventResult(eid, f"https://meet.google.com/mock-{uuid.uuid4().hex[:3]}-{uuid.uuid4().hex[:4]}",
                           f"https://calendar.google.com/mock/{eid}", f"{eid}@mock.ambe")

    def cancel_event(self, organizer_email: str, event_id: str) -> None:
        ev = self.events.pop(event_id, None)
        if ev:
            self.busy[organizer_email] = [b for b in self.busy.get(organizer_email, []) if b != (ev["start"], ev["end"])]


class GmailSender:
    live = True

    def __init__(self, auth: GoogleAuth, http: Optional[httpx.Client] = None):
        self.auth = auth
        self._http = http or httpx.Client(timeout=30)

    def send(self, *, from_email: str, to: str, subject: str, body: str, attachments: Optional[list[dict]] = None,
             from_name: Optional[str] = None, reply_to: Optional[str] = None) -> str:
        msg = EmailMessage()
        msg["From"] = f"{from_name} <{from_email}>" if from_name else from_email
        msg["To"] = to
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(body)
        for a in attachments or []:
            maintype, _, subtype = a.get("mime", "application/octet-stream").partition("/")
            data = base64.b64decode(a["content_b64"])
            if a.get("mime", "").startswith("text/calendar"):
                msg.add_attachment(data, maintype="text", subtype="calendar", filename=a["filename"], params={"method": "REQUEST"})
            else:
                msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=a["filename"])
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        try:
            r = self._http.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                                headers={"Authorization": f"Bearer {self.auth.token(from_email)}"}, json={"raw": raw})
        except httpx.HTTPError as e:
            raise IntegrationError(f"Gmail network error: {e}") from e
        if r.status_code >= 400:
            raise IntegrationError(f"Gmail send as {from_email} -> {r.status_code}: {r.text[:300]}",
                                   retryable=r.status_code >= 500 or r.status_code == 429, status=r.status_code)
        return r.json().get("id", "")


class MockGmail:
    live = False

    def __init__(self):
        self.sent: list[dict] = []
        self.fail = False

    def send(self, *, from_email, to, subject, body, attachments=None, from_name=None, reply_to=None) -> str:
        if self.fail:
            raise IntegrationError("mock gmail down")
        self.sent.append({"from": from_email, "to": to, "subject": subject, "body": body, "attachments": attachments or []})
        return f"mock-mail-{len(self.sent)}"


def build_google():
    c = get_config()
    if c.google_live:
        auth = GoogleAuth(_load_service_account(c.google_service_account_json))
        return GoogleCalendar(auth, c.calendar_send_invites), GmailSender(auth)
    return MockCalendar(), MockGmail()


def ics_invite(*, uid: str, start: datetime, end: datetime, summary: str, description: str,
               organizer: str, attendee: str, location: str = "") -> bytes:
    f = lambda d: d.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: E731
    esc = lambda s: s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")  # noqa: E731
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Ambe Healthcare Staffing//ARIA//EN", "METHOD:REQUEST",
        "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{f(datetime.now(timezone.utc))}", f"DTSTART:{f(start)}", f"DTEND:{f(end)}",
        f"SUMMARY:{esc(summary)}", f"DESCRIPTION:{esc(description)}", f"LOCATION:{esc(location)}",
        f"ORGANIZER:mailto:{organizer}", f"ATTENDEE;RSVP=TRUE:mailto:{attendee}", "STATUS:CONFIRMED", "END:VEVENT", "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode()
