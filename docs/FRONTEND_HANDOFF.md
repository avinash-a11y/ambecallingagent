# ARIA backend: frontend developer handoff

For: the dashboard developer. Read this first, then use `API_REFERENCE.md` (screen-to-endpoint map and payloads), `API_ENDPOINTS.md` (every endpoint and its role) and `openapi.json` (full schemas).

## 1. Where things are

| What | Value |
|---|---|
| Base URL (production) | `https://ambe-aria-backend.vercel.app` |
| API prefix | `/api/v1` |
| Interactive docs (Swagger, try requests live) | `https://ambe-aria-backend.vercel.app/docs` |
| OpenAPI spec (generate a typed client from it) | `https://ambe-aria-backend.vercel.app/openapi.json`, also saved as `docs/openapi.json` |
| Health | `GET /healthz`, `GET /readyz` (readyz also lists integration modes) |
| CORS | Open to all origins for now (`CORS_ORIGINS=*`). Before launch, set it to the dashboard's real origin(s) in the Vercel env. |

Generate a client, for example: `npx openapi-typescript https://ambe-aria-backend.vercel.app/openapi.json -o aria.d.ts`

## 2. Login and roles

```
POST /api/v1/auth/login   {"email": "...", "password": "..."}
-> {"access_token": "...", "token_type": "bearer", "user": {id, email, name, role, recruiter_id}}
GET  /api/v1/auth/me
Authorization: Bearer <access_token>      (valid 12 hours; send the user to login again on 401)
```

- Roles: `admin` (everything, including settings, users, audit log), `manager` (campaigns, DNC removal, open orders, templates, recruiters, recording playback, notifications), `recruiter` (read-only and only their own calls, tasks and meetings).
- 401 means not logged in or token expired. 403 means the role is too low. Hide or disable controls by role, but treat the server as the authority.
- A bootstrap admin account exists. Its email and password are shared separately by the backend owner (they live in the backend's `.deploy-secrets.env`). Do not commit credentials to the frontend repo. Create real users with `POST /api/v1/users` (admin) and rotate the bootstrap password.

## 3. Conventions

- JSON everywhere. Lists take `?page=1&page_size=25` and return `{items, total, page, page_size}`.
- Timestamps are ISO-8601 UTC (`2026-12-15T19:30:00Z`). Convert to the viewer's timezone in the UI.
- Date ranges use `start` and `end` query params (ISO).
- Errors come as `{"detail": "..."}`. 422 is validation, 409 is conflict, 502 means an upstream system (ElevenLabs, JobDiva) is down. Show `detail` to the user.
- Enum values (outcome, qualification tag, call status, scenario flags, task types, JobDiva sync status) are listed in `API_REFERENCE.md`. Use them as constants, not free text.

## 4. Build order I suggest

1. Login and a role-aware shell (`/auth/login`, `/auth/me`).
2. Home: `GET /overview`. Poll every 10 to 15 seconds. It has today's KPIs, live calls, queue depth, open tasks, the open-orders stale banner and integration modes.
3. Call log and call detail: `GET /calls` with filters, then `GET /calls/{id}` for transcript, summary, captured data, JobDiva handoff, meeting, notifications and tasks.
4. Campaigns and leads, DNC, open orders, meetings, tasks.
5. KPIs and reports: `GET /kpis`.
6. Admin screens: settings, templates, recruiters, users, audit log, webhook events.

## 5. Recordings and transcripts

```
GET  /api/v1/calls/{id}/recording                 any login
     -> {call_id, conversation_id, available, reason, recording_consent, audio_url, duration_secs}
GET  /api/v1/calls/{id}/audio[?download=true]     manager or admin only
GET  /api/v1/calls/{id}/transcript?format=json    any login (turns[] + summary)
GET  /api/v1/calls/{id}/transcript?format=text    any login (plain text download)
POST /api/v1/calls/{id}/sync-elevenlabs           manager or admin (re-pull a call from ElevenLabs)
```

How to build the player:
1. Call `/recording` first. If `available` is false, show `reason` (for example "candidate did not consent" or "recording is disabled") and no player.
2. If true, fetch `audio_url` with the `Authorization` header and `fetch()`, turn the response into a Blob, and set it as the `<audio>` source with `URL.createObjectURL`. A plain `<audio src>` cannot send the bearer header, so this step is required.
3. For a download button, call the same URL with `?download=true`. The server sets an attachment filename.
4. Audio is manager-only and every play or download is written to the audit log. A recruiter-role user should see the transcript but no player.

Playback needs all of these, or `reason` explains which is missing: the `RECORDING_ENABLED` env var, the `recording_enabled` business setting (off by default, turn on with `PUT /api/v1/settings`, admin), consent recorded for that candidate on that call, and a working ElevenLabs key (set).

If a finished call has no transcript or summary yet, a manager can press a "Sync from ElevenLabs" button wired to `POST /calls/{id}/sync-elevenlabs`, then reload the call.

## 6. Behaviours the UI must reflect

- Opt-out is instant: a call ending `outcome="dnc"` already has an active DNC entry, and that number can't be dialed again.
- Removing a number from DNC needs a `reason` (mandatory) and does not restore consent. Prompt the user to record consent with `POST /consent` afterwards.
- A booked meeting shows up in `/meetings` within seconds. The JobDiva note usually lands under a minute after hang-up (`jobdiva_sync_status`: pending, synced, failed, skipped). Give failed rows a "Retry" button (`POST /calls/{id}/resync-jobdiva`).
- Open-order edits apply to the very next call. If `/overview.open_orders.stale` is true, show the "update open orders" banner.
- Leads imported without consent are queued but blocked and logged by the compliance gate. Show `block_code` and `block_detail` in the call log and queue views.
- Campaigns start as `draft`. Call `/start` to begin dialing, and use `/pause`, `/resume`, `/stop` as needed.
- Show an integration-status badge from `GET /status` or `/readyz`. Anything shown as `mock` means no real e-mail, SMS, calendar or JobDiva writes are happening for that integration.

## 7. What is live and what is still mock

| Piece | State today |
|---|---|
| Backend API and dashboard auth | Live on Vercel |
| ElevenLabs agent "ARIA" (`agent_0501m9jpgj7re9s8d2efrrjxrqx8`) and its 8 tools | Live |
| ElevenLabs API key and post-call webhook | Live (`/readyz` shows `elevenlabs: live`) |
| JobDiva, Google Calendar, Gmail, RingCentral SMS | Mock until the client supplies credentials (see `EXTERNAL_REQUIREMENTS.md`) |
| Phone number for outbound calls | Not yet attached in ElevenLabs. Real dialing and `POST /calls/test` won't connect until it is. |
| Database | SQLite in `/tmp`, so data resets on cold starts. Don't treat current data as permanent. A hosted Postgres (`DATABASE_URL`) is still to be set up. |
| Scheduler | Vercel free plan allows one cron a day. Per-minute dialing needs an external pinger on `GET /api/v1/internal/cron/tick` (README has the details). |

Build and test against the live URL now. Expect the data to be empty or test data, and expect a reset until Postgres is in place.

## 8. Testing the flow without real phone calls

- ElevenLabs dashboard, open the ARIA agent, click "Test AI agent" and talk to it. The tools work against an isolated test call, so bookings, DNC and tasks can appear in the API. These sessions don't send the post-call webhook, so they won't get a full summary.
- For a realistic call record without dialing, an admin can use `POST /api/v1/dev/simulate-post-call` on a non-production server only (it is disabled in production).
- Use `GET /api/v1/webhooks/events` and `POST /api/v1/webhooks/events/{id}/replay` (admin) to inspect and re-run stored ElevenLabs events.

## 9. Do not call these from the browser

These are for ElevenLabs and schedulers and use secrets that must never be in frontend code:
- `/api/v1/tools/*` (Bearer tool secret, called by ElevenLabs during calls)
- `/api/v1/webhooks/elevenlabs` and `/api/v1/webhooks/ringcentral/sms` (signature-verified)
- `/api/v1/internal/cron/tick` (Bearer cron secret)
- Anything using the `X-API-Key` header (server-to-server only)

## 10. Questions to send back to the backend owner

- The real dashboard origin(s), to lock down CORS.
- Whether recruiters should see audio or only transcripts (currently manager and above).
- Any field a screen needs that the API doesn't return. The backend is easy to extend, so ask before working around it.
