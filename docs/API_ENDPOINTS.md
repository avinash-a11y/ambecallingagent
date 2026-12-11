# ARIA backend - endpoint index (generated)

Access: `any login` = any dashboard role; `manager+` = manager or admin; `admin+` = admin only. Base path `/api/v1`. Full request/response schemas: `docs/openapi.json` or `/docs` (Swagger UI) on the running server.


## Dashboard

| Method | Path | Access | What it does |
|---|---|---|---|
| GET | `/api/v1/audit-log` | admin+ | Who changed what (DNC, settings, templates, campaigns, ...) |
| GET | `/api/v1/calls` | any login | Call log with filters (date, campaign, recruiter, outcome, scenario) |
| POST | `/api/v1/calls/test` | admin+ | Place a live test call to an allow-listed number (admin) |
| GET | `/api/v1/calls/{call_id}` | any login | Call detail: transcript, captured data, JobDiva handoff, meeting, notifications, tasks |
| GET | `/api/v1/calls/{call_id}/audio` | manager+ | Recording playback / download (only if enabled and the candidate consented) |
| GET | `/api/v1/calls/{call_id}/recording` | any login | Recording availability for a call (and the URL to play it) |
| POST | `/api/v1/calls/{call_id}/resync-jobdiva` | manager+ | Retry the JobDiva handoff for one call |
| POST | `/api/v1/calls/{call_id}/sync-elevenlabs` | manager+ | Pull this call's transcript/analysis from ElevenLabs and re-run post-call processing |
| GET | `/api/v1/calls/{call_id}/transcript` | any login | Transcript as JSON turns, or plain text with ?format=text |
| POST | `/api/v1/dialer/tick` | admin+ | Run one dialer pass now (admin; normally automatic every 15 s) |
| GET | `/api/v1/kpis` | any login | KPIs for a date range (calls placed, connect rate, meetings booked, booking rate, ...) |
| GET | `/api/v1/meetings` | any login | Booked meetings |
| POST | `/api/v1/meetings/{meeting_id}/cancel` | recruiter+ | Cancel a booked meeting (also removes the calendar event) |
| GET | `/api/v1/notifications` | manager+ | SMS / e-mail delivery log |
| GET | `/api/v1/overview` | any login | Home-screen snapshot: today's KPIs, live calls, queue depth, open tasks, integration modes |
| GET | `/api/v1/queue` | manager+ | Dialer queue entries incl. why a lead is waiting/blocked |
| POST | `/api/v1/reports/daily-summary/send` | manager+ | Send the daily summary e-mail now (manager) |
| GET | `/api/v1/status` | any login | Integration modes (live/mock) + agent reachability. Safe for a status page. |
| GET | `/api/v1/tasks` | any login | Recruiter follow-up tasks (callbacks, 60-day, contract-end, new-order alerts, ...) |
| POST | `/api/v1/tasks/{task_id}/complete` | recruiter+ | Mark a task done |

## Admin

| Method | Path | Access | What it does |
|---|---|---|---|
| POST | `/api/v1/auth/login` | public | Dashboard login -> JWT (role: admin / manager / recruiter) |
| GET | `/api/v1/auth/me` | any login | me |
| GET | `/api/v1/campaigns` | recruiter+ | List campaigns with lead counts |
| POST | `/api/v1/campaigns` | manager+ | Create a campaign (per specialty / state / recruiter) |
| GET | `/api/v1/campaigns/{cid}` | recruiter+ | get_campaign |
| PATCH | `/api/v1/campaigns/{cid}` | manager+ | patch_campaign |
| GET | `/api/v1/campaigns/{cid}/leads` | recruiter+ | Queue entries for one campaign |
| POST | `/api/v1/campaigns/{cid}/leads` | manager+ | Add / import leads (manual or CSV-parsed rows) |
| DELETE | `/api/v1/campaigns/{cid}/leads/{lead_id}` | manager+ | Remove a lead from the queue |
| POST | `/api/v1/campaigns/{cid}/pause` | manager+ | Pause a campaign (dashboard control) |
| POST | `/api/v1/campaigns/{cid}/refresh` | manager+ | Pull leads from the campaign's JobDiva source now |
| POST | `/api/v1/campaigns/{cid}/resume` | manager+ | Resume a campaign (dashboard control) |
| POST | `/api/v1/campaigns/{cid}/start` | manager+ | Start a campaign (dashboard control) |
| POST | `/api/v1/campaigns/{cid}/stop` | manager+ | Stop a campaign (dashboard control) |
| GET | `/api/v1/candidates` | recruiter+ | Search candidates |
| GET | `/api/v1/candidates/{cid}` | recruiter+ | get_candidate |
| POST | `/api/v1/consent` | manager+ | Record prior written consent for a candidate (manager) |
| POST | `/api/v1/consent/bulk` | manager+ | Bulk-record consent from Ambe's consent records (manager) |
| GET | `/api/v1/dnc` | recruiter+ | DNC list |
| POST | `/api/v1/dnc` | recruiter+ | Add a number to DNC (blocks the very next dial) |
| GET | `/api/v1/dnc/audit` | manager+ | Who added/removed which number, when and why |
| POST | `/api/v1/dnc/import` | manager+ | Bulk-add numbers to DNC (manager) |
| DELETE | `/api/v1/dnc/{phone}` | manager+ | Remove from DNC - reason required, fully audited (manager). Consent is NOT restored. |
| GET | `/api/v1/open-orders` | recruiter+ | Open orders ARIA may mention (takes effect on the very next call) |
| POST | `/api/v1/open-orders` | manager+ | create_order |
| PUT | `/api/v1/open-orders` | manager+ | Monday update: replace the whole list in one call (manager) |
| POST | `/api/v1/open-orders/sync-jobdiva` | manager+ | Mirror open JobDiva job orders into ARIA's list (manager) |
| DELETE | `/api/v1/open-orders/{oid}` | manager+ | Mark filled/closed (ARIA stops mentioning it immediately) |
| PATCH | `/api/v1/open-orders/{oid}` | manager+ | patch_order |
| GET | `/api/v1/recruiters` | recruiter+ | list_recruiters |
| POST | `/api/v1/recruiters` | manager+ | create_recruiter |
| PATCH | `/api/v1/recruiters/{rid}` | manager+ | patch_recruiter |
| GET | `/api/v1/recruiters/{rid}/availability` | recruiter+ | Preview the slots ARIA would offer this recruiter's candidates |
| GET | `/api/v1/settings` | manager+ | Runtime business rules (calling window, frequency limits, concurrency, transfer, recording...) |
| PUT | `/api/v1/settings` | admin+ | Update one or more settings (admin) |
| GET | `/api/v1/templates` | manager+ | SMS / e-mail templates ({{first_name}}, {{recruiter_name}}, {{when}}, {{meet_link}}, {{booking_link}} ...) |
| PUT | `/api/v1/templates/{key}` | manager+ | put_template |
| POST | `/api/v1/templates/{key}/preview` | manager+ | Render a template with sample data |
| GET | `/api/v1/users` | admin+ | List dashboard users (admin) |
| POST | `/api/v1/users` | admin+ | Create a dashboard user (admin) |
| PATCH | `/api/v1/users/{user_id}` | admin+ | Update a dashboard user (admin) |

## ElevenLabs in-call tools

| Method | Path | Access | What it does |
|---|---|---|---|
| POST | `/api/v1/tools/book_meeting` | tool secret | Book the 20-minute recruiter call (Google Calendar + Meet) |
| POST | `/api/v1/tools/check_slots` | tool secret | Offer two real recruiter slots (held for a few minutes) |
| POST | `/api/v1/tools/get_open_orders` | tool secret | Look up current open orders for a specialty/state |
| POST | `/api/v1/tools/mark_dnc` | tool secret | Add the number to Do-Not-Call immediately (opt-out / wrong number) |
| POST | `/api/v1/tools/record_call_data` | tool secret | Save what the candidate told us + scenario flags (call as you learn things) |
| POST | `/api/v1/tools/request_callback` | tool secret | Schedule an auto-redial, or escalate to a human recruiter |
| POST | `/api/v1/tools/schedule_follow_up` | tool secret | Queue a recruiter follow-up task (60-day, contract-end, new-order alert, ...) |
| POST | `/api/v1/tools/send_booking_link` | tool secret | Text/e-mail the Calendly booking link (no slot fits) |

## Webhooks

| Method | Path | Access | What it does |
|---|---|---|---|
| POST | `/api/v1/webhooks/elevenlabs` | HMAC signature | ElevenLabs post-call webhook (HMAC-signed) |
| GET | `/api/v1/webhooks/events` | admin+ | Recent webhook deliveries (admin) |
| POST | `/api/v1/webhooks/events/{event_id}/replay` | admin+ | Re-run a stored webhook (admin) |
| POST | `/api/v1/webhooks/ringcentral/sms` | RC token | RingCentral inbound-SMS subscription webhook (STOP -> DNC) |

## Health

| Method | Path | Access | What it does |
|---|---|---|---|
| GET | `/healthz` | public | Liveness |
| GET | `/readyz` | public | Readiness (database reachable) |

## Dev only (disabled in production)

| Method | Path | Access | What it does |
|---|---|---|---|
| POST | `/api/v1/dev/simulate-post-call` | admin+ | Fake the ElevenLabs post-call webhook for a dialed call |
