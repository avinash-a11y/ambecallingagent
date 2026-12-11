# ARIA — What Ambe / the client must provide (external APIs, accounts & decisions)

The backend, the ElevenLabs agent definition and the dashboard API are built. They run end-to-end today against **built-in mocks**
(35 automated tests). Going live is a matter of supplying the items below and flipping each integration from `mock` to `live` —
which happens **automatically** the moment its credentials are present in the environment (`GET /api/v1/status` shows each mode).

Legend: 🔴 blocks go-live · 🟡 needed for that feature · 🟢 optional

---

## 0. One-page checklist

| # | Item | Who provides | Needed for | Env var(s) |
|---|------|--------------|-----------|-----------|
| 1 | 🔴 ElevenLabs workspace API key (Agents plan sized for minutes + concurrency) | Ambe / dev team | Create agent, place calls | `ELEVENLABS_API_KEY` |
| 2 | 🔴 Public HTTPS URL for the backend (ElevenLabs must reach it) | Dev/DevOps | Tools + webhook | `PUBLIC_BASE_URL` |
| 3 | 🔴 Telephony: RingCentral SIP bridge **or** Twilio number | Ambe IT + dev | Placing calls | `ELEVENLABS_AGENT_PHONE_NUMBER_ID` |
| 4 | 🔴 Prior written consent records for every candidate to be called | Ambe | Compliance gate | via `/consent/bulk` or JobDiva UDF |
| 5 | 🔴 Ambe counsel sign-off (TCPA, state hours, disclosure, recording) | Ambe legal | Go-live | – |
| 6 | 🟡 JobDiva API credentials + field/UDF mapping | Ambe JobDiva admin | Lead lists, notes, tags | `JOBDIVA_*` |
| 7 | 🟡 Google Workspace service account (Calendar + Gmail, domain-wide delegation) | Ambe Workspace admin | Slots, booking, e-mail | `GOOGLE_SERVICE_ACCOUNT_JSON` |
| 8 | 🟡 RingCentral app (SMS) + SMS-enabled, 10DLC-registered number | Ambe RingCentral admin | Confirmation texts, STOP | `RINGCENTRAL_*` |
| 9 | 🟡 Calendly event type "20-Min Recruiter Discovery Call" | Ambe | Booking-link fallback | `CALENDLY_BOOKING_URL` |
| 10 | 🟡 Recruiter roster (name, e-mail, calendar, hours, JobDiva user id, extension) | Ambe project owner | Scheduling, transfers | dashboard → Recruiters |
| 11 | 🟡 Current open-orders list + weekly owner | Ambe managers | Job matching | dashboard → Open orders |
| 12 | 🟡 Approved scripts from the Training Manual (voicemail, lead-source wording) | Ambe project owner | Prompt fidelity | see §9 |
| 13 | 🟢 ElevenLabs BAA + Zero-Retention (HIPAA-ready) | Ambe legal | Optional | ElevenLabs account |
| 14 | 🟢 Sentry DSN, CloudWatch | Dev | Monitoring | `SENTRY_DSN` |

---

## 1. ElevenLabs (agent platform) 🔴

**Needed**
- Workspace with **ElevenLabs Agents** and **SIP-trunk/phone** features enabled; an API key that can create agents/tools/webhooks/phone numbers.
- Plan sized for expected call minutes and the concurrency you set (`ARIA_CONCURRENCY`, default 3; also `global_concurrency` in dashboard settings and the number of RingCentral lines).
- Decision on voice (default premade "Jessica"; set `ARIA_VOICE_ID`) — must not imitate a real person (Manual §10.2).
- Retention: agree transcript/audio retention with Ambe → `ARIA_RETENTION_DAYS`. Recording is **off** by default (`record_voice=false`).

**What to run (once, then after any prompt change)**
```bash
export ELEVENLABS_API_KEY=...  PUBLIC_BASE_URL=https://aria.ambe.example  TOOLS_SHARED_SECRET=$(openssl rand -hex 32)
python elevenlabs/provision_agent.py --dry-run     # inspect payloads (no key needed)
python elevenlabs/provision_agent.py               # creates 8 tools + post-call webhook + ARIA agent (idempotent)
```
It prints `ELEVENLABS_AGENT_ID` and (once only) `ELEVENLABS_WEBHOOK_SECRET` — put both in the backend environment.
The payloads were validated offline against ElevenLabs' published OpenAPI schema; the script itself has not been run against a live workspace (no key was available when this was built) — run `--dry-run` first, then the real run, then test in **ElevenLabs dashboard → Agents → ARIA → Test** before dialling anyone.

**Phone number:** after the SIP bridge is up (§3) run `python elevenlabs/provision_agent.py --register-sip` (needs `SIP_BRIDGE_ADDRESS`, `SIP_USERNAME`, `SIP_PASSWORD`, `ARIA_CALLER_ID`) and copy the printed `phone_number_id` to `ELEVENLABS_AGENT_PHONE_NUMBER_ID`.

## 2. Hosting 🔴

- Public **HTTPS** URL → `PUBLIC_BASE_URL` (ElevenLabs calls `/api/v1/tools/*` and `/api/v1/webhooks/elevenlabs`).
- PostgreSQL 14+, Redis 6+, container runtime (`docker-compose.yml` provided; SOW target: AWS ECS/EC2 + RDS + ElastiCache + Secrets Manager).
- Secrets: `SECRET_KEY`, `TOOLS_SHARED_SECRET`, `ELEVENLABS_WEBHOOK_SECRET` are **mandatory in production** (the app refuses to start without them).
- Set `CORS_ORIGINS` to the dashboard origin. First admin: `ADMIN_BOOTSTRAP_EMAIL/PASSWORD`, then create real users via `POST /api/v1/users` and remove the bootstrap password.

## 3. Telephony — RingCentral SIP bridge (or Twilio) 🔴

RingCentral does not offer a direct SIP trunk, so a small **Asterisk/FreeSWITCH bridge** on a static-IP server registers to RingCentral as a generic SIP phone and relays calls from ElevenLabs (template + checklist: `docs/SIP_BRIDGE.md`).

**From Ambe's RingCentral admin**
1. One **"Existing Phone / Other Phone"** device (or user licence) **per simultaneous call line** → gives *SIP domain, outbound proxy, Authorization ID, username, password* for each.
2. Confirm the **line/concurrency limit** with RingCentral (this caps ARIA's concurrent calls).
3. Outbound **caller ID** = an Ambe RingCentral number that people can call back (also `COMPANY_CALLBACK_NUMBER`).
4. (Optional live transfer) recruiter **extensions/DIDs** → dashboard → Recruiters → `transfer_number`.

**From dev/DevOps:** a VPS with **static IP**, TLS certificate, firewall allowing ElevenLabs SIP signalling/media, G.711 codecs, hosted near the ElevenLabs region (latency).

**Fallback (SOW §9):** a dedicated **Twilio** number imported natively in ElevenLabs — no bridge; calls then show a different caller ID. The backend only needs the resulting `phone_number_id` (the dial call differs only by the ElevenLabs endpoint; ask dev to switch `outbound_call` to `/v1/convai/twilio/outbound-call` if chosen).

## 4. JobDiva (ATS) 🟡

Uses JobDiva **REST API v2** (public Swagger: `https://api.jobdiva.com/swagger?group=Version 2`).

**Needed from Ambe's JobDiva admin**
- **API access enabled** and an API user: `JOBDIVA_CLIENT_ID`, `JOBDIVA_USERNAME`, `JOBDIVA_PASSWORD`. The user needs read on candidates/jobs/hotlists and write on candidate notes (+ UDFs/hotlists if used).
- **Call lists = JobDiva *Candidate Hotlists*** (v2 has no "saved search" endpoint). Create hotlists such as *ARIA – Inactive travellers*, *ARIA – New applicants*; give the hotlist IDs to whoever creates campaigns (`source_type=jobdiva_hotlist`, `source_params={"hotlist_id": 123}`). Alternative sources: `jobdiva_search` (state/city/UDF search) and `jobdiva_new_applicants`.
- **Consent fields (UDFs):** names of the user-defined fields holding *TCPA consent (yes/no)* and *consent date* → `JOBDIVA_UDF_NAMES={"consent":"...","consent_date":"...","specialty":"..."}`. Without these, candidates import fine but are **blocked as "no consent"** until consent is recorded (§8).
- **Write-back UDFs (optional):** create UDFs *ARIA Qualification Tag*, *ARIA Last Outcome*, *ARIA Scenario Flags*, *ARIA Last Call* and give their numeric IDs → `JOBDIVA_UDF_IDS={"aria_qualification_tag":123,"aria_last_outcome":124,"aria_scenario_flags":125,"aria_last_call":126}`. If omitted, tag/outcome/flags are still written into the **note text**.
- **Optional hotlist "ARIA Hot Leads"** → `JOBDIVA_HOT_LEADS_HOTLIST_ID` (Hot-Lead candidates are added automatically).
- **Recruiter JobDiva user IDs** (so notes are attributed to the right recruiter) → dashboard → Recruiters → `jobdiva_user_id`.
- Agree the **status/tag vocabulary** (Hot Lead / Qualified / Needs Review / Disqualified).

**Known API limitation:** JobDiva API v2 has **no "create task" endpoint**. ARIA therefore (a) creates every task in its own dashboard *Tasks* list (`GET /api/v1/tasks`), and (b) writes each task as a candidate **note** with action type *ARIA Task* so recruiters see it in JobDiva. If Ambe has a JobDiva workflow/automation on notes of that type, tasks can be materialised there.

**Verify the field mapping in 1 minute** (field names vary per tenant — please run this and send us the output if anything looks off):
```bash
JOBDIVA_CLIENT_ID=.. JOBDIVA_USERNAME=.. JOBDIVA_PASSWORD=.. python scripts/jobdiva_probe.py --hotlist <id> --candidate <id>
```
Open orders: dashboard editor first (recommended); later `POST /api/v1/open-orders/sync-jobdiva` mirrors open job orders (job status wording and state/city fields to be confirmed).

## 5. Google Workspace — Calendar + Gmail (this is the "Gmail API" item) 🟡

ARIA reads each recruiter's free/busy, creates the meeting **on the recruiter's own calendar** (Google Meet link, candidate invited) and sends the confirmation e-mail **from the recruiter's address**. This is done with **one service account + domain-wide delegation**, so no per-recruiter OAuth pop-ups.

**Steps for the Workspace super-admin / GCP owner**
1. In Google Cloud: create a project → enable **Google Calendar API** and **Gmail API**.
2. Create a **service account**, download its JSON key → `GOOGLE_SERVICE_ACCOUNT_JSON` (path, raw JSON, or base64). Store in Secrets Manager.
3. Admin Console → *Security → Access and data control → API controls → Domain-wide delegation* → add the service account **Client ID** with scopes:
   - `https://www.googleapis.com/auth/calendar`
   - `https://www.googleapis.com/auth/gmail.send`
4. Make sure each recruiter has a real Workspace mailbox with Calendar + Meet enabled (use that address as the recruiter's `calendar_email`).
5. A system mailbox for internal mail (daily summary, hot-lead alerts) → `SYSTEM_EMAIL_SENDER`.
6. Verify per recruiter: `python scripts/google_probe.py recruiter@ambe.com --send-to you@ambe.com`.

> Using Calendly/ICS only (no Google) is possible but loses live free/busy — not recommended; the SOW (F9) requires real-time slots.

## 6. Calendly (fallback booking link) 🟡

- Event type **"20-Min Recruiter Discovery Call"** → public scheduling URL → `CALENDLY_BOOKING_URL` (or Dashboard → Settings → `calendly_booking_url`; per-recruiter override in Recruiters → `calendly_url`).
- 🟢 Single-use links (needs a paid Calendly plan with API): `CALENDLY_API_TOKEN` + `CALENDLY_EVENT_TYPE_URI`. Without them the static link is sent with name/e-mail pre-filled.

## 7. RingCentral SMS 🟡

- Create an app in the **RingCentral Developer Console** (server-only, **JWT auth**) with permissions *SMS* and *ReadAccounts*; generate a **JWT credential** for the sending user → `RINGCENTRAL_CLIENT_ID`, `RINGCENTRAL_CLIENT_SECRET`, `RINGCENTRAL_JWT`.
- `RINGCENTRAL_SMS_FROM` = an **SMS-enabled** Ambe number. US carriers require **A2P 10DLC brand + campaign registration** for application-to-person texting — start this early (can take days/weeks).
- **Inbound STOP handling:** create a RingCentral webhook subscription (event: inbound SMS / message-store instant message) to `POST {PUBLIC_BASE_URL}/api/v1/webhooks/ringcentral/sms`, with verification token = `RINGCENTRAL_WEBHOOK_TOKEN`. A candidate texting STOP is added to DNC immediately. (RingCentral also applies carrier-level STOP automatically.)
- Every outbound SMS automatically includes "Ambe Healthcare Staffing" and "Reply STOP to opt out" (templates editable in the dashboard).

## 8. Compliance inputs (Ambe + counsel) 🔴

- **Consent**: for each number ARIA may call, Ambe needs *evidence of prior express written consent* (date, source, wording). Load it with `POST /api/v1/consent/bulk` (`[{phone, obtained_at, source, evidence}]`), per-candidate `POST /api/v1/consent`, the campaign import (`consent`, `consent_date` columns), or the JobDiva UDF. **No consent = no call** (enforced in code).
- **Existing DNC list** → `POST /api/v1/dnc/import`.
- **Counsel sign-off** on: consent wording; 8am–9pm window and state overrides (defaults in `state_call_windows` are *conservative placeholders* for FL, OK, MD, WA, LA, MS — counsel must confirm/extend); the AI-disclosure wording (some states require it); recording policy (recording is off; transcripts always on); retention.
- Decisions from SOW §13.3 (defaults already coded in brackets): 1 Telephony bridge vs Twilio *(bridge)*, 2 Live transfer in phase 1? *(callback only; toggle `live_transfer_enabled`)*, 3 Open orders *(dashboard editor)*, 4 Recording *(off)*, 5 Opt-out line in opening *(yes — included)*, 6 Scenario 05 rate-market remark *(removed)*, 7 "she" → recruiter name *(done)*.

## 9. Business content (Ambe project owner) 🟡

I only had the SOW — **not the Training Manual** — so scripts quoted in the SOW (Steps 1–8, scenario behaviours, qualifying/preference questions) are used verbatim; everything else is written to the SOW's intent. Please review `elevenlabs/prompt.md` and supply/confirm:
- The Manual's **exact voicemail script** (Scenario 07) → `VOICEMAIL_MESSAGE` in `elevenlabs/agent_config.py` (current text: ~20 s, AI disclosure, callback number, opt-out line).
- The **Manual §7 open-orders card** details (credentials, shifts) and the **lead-source wording** for Scenario 09 (`lead_source_note` per lead, or default "you previously applied or registered…").
- The **question bank** and any extra company facts ARIA may state; the **compact-licence** explanation wording (Scenario 12); benefits wording (Scenario 13).
- **Callback number** spoken in voicemail/SMS → `COMPANY_CALLBACK_NUMBER`.

## 10. Recruiters & managers (dashboard data entry) 🟡

Create via API/dashboard: each **recruiter** (name, e-mail, `calendar_email`, time zone, working hours JSON, meeting length (20), buffer, `jobdiva_user_id`, optional `transfer_number`), **dashboard users** with roles *admin / manager / recruiter*, **open orders** (initial 11 seeded from SOW F7), **message templates**, **test numbers** (internal phones allowed for test calls) and who owns the **Monday open-orders update** (reminder e-mail sent Mondays 7am ET if stale).

## 11. Dashboard team — what they need from us

- Base URL (`PUBLIC_BASE_URL`), `docs/openapi.json` (import into Postman/Insomnia), `docs/API_REFERENCE.md`, `docs/API_ENDPOINTS.md`, live Swagger at `/docs`.
- Auth: `POST /api/v1/auth/login` → `Authorization: Bearer <jwt>`. CORS origin must be listed in `CORS_ORIGINS`.
- No frontend is included, per scope.

## 12. Go-live test plan (maps to SOW §11)

| SOW test area | How to run it |
|---|---|
| Call flow, 15 scenarios, disclosure, rates | ElevenLabs dashboard → ARIA → Test (browser); then `POST /api/v1/calls/test` to an allow-listed phone; review transcript + the 8 auto-evaluation criteria on each conversation |
| Compliance gate | `pytest tests/test_compliance.py` + queue DNC/out-of-hours/over-limit numbers; blocked calls appear in `GET /api/v1/calls` with `block_code` |
| Opt-out in seconds | say "stop calling me" mid-call → `GET /api/v1/dnc` (entry appears immediately) |
| Scheduling (50 bookings, no double book) | `pytest tests/test_e2e.py::test_no_double_booking_across_calls` + live: `GET /api/v1/recruiters/{id}/availability` |
| JobDiva sync | `GET /api/v1/calls/{id}` → `jobdiva_sync_status`; compare with the JobDiva note; `POST /calls/{id}/resync-jobdiva` to retry |
| Telephony quality | calls on mobile networks at target concurrency |
| Security checklist | secrets in Secrets Manager, TLS everywhere, role review, retention settings |

## 13. Environment variables

See `.env.example` (every variable commented). Modes: each integration is `live` when its credentials exist, else `mock`; force with `ELEVENLABS_MODE|JOBDIVA_MODE|GOOGLE_MODE|RINGCENTRAL_MODE = live|mock|auto`.

## 14. Honest status — what is and isn't proven

| Area | Status |
|---|---|
| Backend logic (dialer, compliance, scheduling, tools, webhook, JobDiva handoff, notifications, dashboard API) | ✅ 39 automated tests passing against mocks, plus a live-server smoke test |
| ElevenLabs agent + 8 tools payloads | ✅ validated offline against ElevenLabs' official OpenAPI schema · ⏳ not yet created in a live workspace (needs the API key) |
| JobDiva adapter | ✅ endpoints/params taken from JobDiva's public Swagger · ⏳ live field names/UDFs need the probe script run on Ambe's tenant |
| Google Calendar/Gmail, RingCentral SMS, Calendly | ✅ implemented to the vendors' documented REST flows · ⏳ need real credentials to exercise |
| SIP bridge | 📄 config template + checklist only (infrastructure, validated in SOW week 2) |
