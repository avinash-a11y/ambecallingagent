# Ambe ARIA — AI Outbound Voice Agent: backend + ElevenLabs agent

Implements the **ARIA SOW & Workflow v1.0** (ElevenLabs Agents · RingCentral · JobDiva · Google Calendar). No frontend — the dashboard already exists and consumes this API.

| Folder | What |
|---|---|
| `app/` | FastAPI backend: dialer + compliance gate, in-call tools API, ElevenLabs webhook, scheduling, notifications, JobDiva handoff, dashboard API |
| `elevenlabs/` | The ARIA agent as code: `prompt.md` (master prompt, 15 scenarios), `agent_config.py` (tools, voicemail, data collection, evaluations), `provision_agent.py` (creates/updates it in ElevenLabs) |
| `docs/` | **`EXTERNAL_REQUIREMENTS.md`** (what the client must supply) · `API_REFERENCE.md` + `API_ENDPOINTS.md` + `openapi.json` (for the dashboard team) · `SIP_BRIDGE.md` |
| `tests/` | 39 tests: compliance, full call flows, double-booking, API, agent↔backend contract |
| `scripts/` | `jobdiva_probe.py`, `google_probe.py`, `export_openapi.py`, `gen_api_doc.py` |

## How a call flows (SOW §4)
```
JobDiva hotlist / new applicants / callback due ─▶ campaign queue (priority: callback > hot > new > re-engage)
  ─▶ COMPLIANCE GATE (consent · DNC · 8am–9pm local · ≤2 calls/7d · voicemail 48h rules)   → blocked? logged with reason
  ─▶ ElevenLabs outbound SIP-trunk call (dynamic variables: name, specialty, recruiter, call_id …) ─▶ SIP bridge ─▶ RingCentral ─▶ candidate
  ─▶ ARIA conversation  ⇄  in-call tools (this backend): open orders · live free/busy slots · book (Google Calendar+Meet) · DNC · callback · follow-ups
  ─▶ post-call webhook (HMAC) ─▶ outcome · qualification tag · tasks · 48h voicemail retry · JobDiva note/UDFs/hotlist · SMS+e-mail
```

## Run locally (no accounts needed — all integrations auto-mock)
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
ENV=development ADMIN_BOOTSTRAP_PASSWORD='ChangeMe-12345' .venv/bin/uvicorn app.main:app --reload   # http://localhost:8000/docs
.venv/bin/python -m pytest -q                                                                        # 39 tests
```
`POST /api/v1/dev/simulate-post-call` (dev only) fakes an ElevenLabs conversation so the dashboard team can see every outcome without a phone.

## Deploy
`cp .env.example .env` → fill values → `docker compose up -d` (API + Celery worker/beat + Postgres + Redis). Tables are created on first start.
Then create the agent: `python elevenlabs/provision_agent.py` (see `docs/EXTERNAL_REQUIREMENTS.md` §1).

## Design decisions worth knowing
- **Compliance first:** every dial passes `services/compliance.py`; consent is mandatory; opt-outs (tool *or* a transcript safety-net regex) hit DNC instantly and cancel queued leads; removing from DNC does **not** restore consent.
- **No double booking:** recruiter row lock + overlap check (with buffer) + live Google free/busy re-check + partial unique index; offered slots are held for 5 min.
- **ARIA never sees pay:** open orders return `"Recruiter to advise"`; candidate-stated rates are stored verbatim for the recruiter.
- **Reliability:** webhook idempotency + replay, stuck-call reconciliation against ElevenLabs, JobDiva sync retries (8×), notification retries, dial-before-persist ordering (no silent double dials).
- **JobDiva has no task API** → tasks live in this system's Tasks API and are mirrored as "ARIA Task" notes.
- First message follows Manual §4.1 ("may I please speak with …"); the **AI disclosure is the very next utterance**, with the opt-out line (SOW decision 5).

## Status / caveats
Verified: 39 automated tests, live-server smoke test, ElevenLabs payloads validated against their official OpenAPI schema, JobDiva calls taken from their public Swagger.
Not yet exercised live (needs credentials — see `docs/EXTERNAL_REQUIREMENTS.md` §14): ElevenLabs workspace, JobDiva tenant, Google Workspace, RingCentral, SIP bridge. Prompt text beyond the SOW's quoted wording should be reviewed against the Training Manual.

## Deployed on Vercel (current deployment)

- URL: https://ambe-aria-backend.vercel.app  (docs at `/docs`, OpenAPI at `/openapi.json`)
- `vercel.json` has a daily cron; for the **every-minute dialer/notification tick** point any free pinger
  (cron-job.org, GitHub Actions) at `GET /api/v1/internal/cron/tick` with `Authorization: Bearer $CRON_SECRET`
  (Vercel Hobby only allows daily crons; Vercel Pro can use `* * * * *` in `vercel.json`).
- `DATABASE_URL` is `sqlite:////tmp/aria.db` until a hosted Postgres is attached — **data resets on cold starts**.
  Set `DATABASE_URL=postgresql://...` (Neon/Supabase) for anything beyond demos.
- Secrets live in `.deploy-secrets.env` (git-ignored) and in the Vercel project's environment variables.
- Recording / transcript APIs: `GET /api/v1/calls/{id}/recording` (availability), `/audio?download=true`,
  `/transcript?format=json|text`, `POST /api/v1/calls/{id}/sync-elevenlabs` (pull from ElevenLabs on demand).
  Audio needs `ELEVENLABS_API_KEY`, `RECORDING_ENABLED=true`, the `recording_enabled` business setting, and candidate consent on the call.
- ElevenLabs dashboard "Test AI agent" sessions (`call_id=test-call`) get an isolated test call automatically.

### ElevenLabs post-call webhook (configured)
Workspace post-call webhook `5442fb4131524ec2a6f8cdf3f6edd087` ("ARIA backend post-call") posts `transcript` and `call_initiation_failure` events to
`https://ambe-aria-backend.vercel.app/api/v1/webhooks/elevenlabs` (HMAC-signed; secret is `ELEVENLABS_WEBHOOK_SECRET` in Vercel and `.deploy-secrets.env`).
ElevenLabs allows one post-call webhook per workspace, so conversations from other agents in the workspace also arrive here; the backend acknowledges events for unknown conversations without acting on them.
