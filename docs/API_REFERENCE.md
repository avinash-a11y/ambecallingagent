# ARIA Dashboard API — integration guide for the dashboard team

Base URL = the backend's `PUBLIC_BASE_URL`. Everything is JSON. Interactive docs: `GET /docs` (Swagger) · machine-readable: `docs/openapi.json` ·
full endpoint list with required role: `docs/API_ENDPOINTS.md`.

## Auth & roles
```
POST /api/v1/auth/login   {"email","password"}  →  {"access_token","token_type":"bearer","user":{id,email,name,role,recruiter_id}}
GET  /api/v1/auth/me
Authorization: Bearer <access_token>            (12 h by default)
```
Roles: **admin** (everything, settings, users, audit log) · **manager** (campaigns, DNC removal, open orders, templates, recruiters, recording playback, notifications) ·
**recruiter** (read; sees only *their own* calls/tasks/meetings when the user is linked to a recruiter via `recruiter_id`).
Server-to-server alternative: header `X-API-Key: <ADMIN_API_KEY>` (acts as admin). 401 = not logged in, 403 = role too low.

## Conventions
- Lists: `?page=1&page_size=25` → `{"items":[…],"total":n,"page":1,"page_size":25}`.
- Times are ISO-8601 UTC (`2026-12-15T19:30:00Z`); convert in the UI. Date-range params: `start`, `end` (ISO).
- Errors: `{"detail": "..."}` (422 = validation, 409 = conflict, 502 = upstream system down).
- Enums — `outcome`: `booked, callback, voicemail, declined, dnc, no_answer, wrong_number, escalated, incomplete, blocked, failed` ·
  `qualification_tag`: `Hot Lead, Qualified, Needs Review, Disqualified` · call `status`: `blocked, dialing, in_progress, completed, failed` ·
  `scenario_flags`: `hot_lead, enthusiastic, future_pipeline_hot, on_assignment, taking_a_break, not_interested, rate_concern, bad_time, human_now, who_is_ambe, comparison_shopper, specialty_not_in_orders, licensing_question, benefits_question, no_slot_fit, past_bad_experience, wrong_number, future_contact_ok` ·
  task `type`: `callback, urgent_callback, follow_up_60d, contract_end, new_order_alert, booking_link_followup, future_contact, perm_local_pipeline` ·
  `jobdiva_sync_status`: `pending, synced, failed, skipped`.

## Screens → endpoints
| Dashboard screen | Calls |
|---|---|
| **Home** | `GET /overview` (today's KPIs, live calls, queue depth, open/overdue tasks, open-orders staleness banner, integration modes) — poll every 10–15 s |
| **KPIs / reports** | `GET /kpis?start&end&campaign_id&recruiter_id` → `calls_placed, connected, connect_rate, avg_call_length_secs, meetings_booked, booking_rate (=booked ÷ connected, the primary KPI), voicemails, no_answer, callbacks_requested, escalations, opt_outs, blocked_by_compliance (+blocked_reasons), technical_failures, jobdiva_sync_failures, calls_over_4_min, by_outcome, by_qualification_tag, by_scenario_flag, by_day[]` |
| **Call log** | `GET /calls?start&end&campaign_id&recruiter_id&outcome&scenario&tag&status&q&include_blocked&include_tests&sort` |
| **Call detail** | `GET /calls/{id}` → row + `transcript[]`, `summary`, `analysis` (ElevenLabs evaluation criteria + data collection), `captured`, `handoff` (the JobDiva package), `meetings[]`, `notifications[]`, `tasks[]`, JobDiva sync status/error. `GET /calls/{id}/audio` streams the recording (only if enabled and the candidate consented). `POST /calls/{id}/resync-jobdiva` |
| **Campaigns** | `GET/POST /campaigns`, `PATCH /campaigns/{id}`, `POST /campaigns/{id}/start\|pause\|resume\|stop`, `POST /campaigns/{id}/refresh` (pull from JobDiva), `GET/POST /campaigns/{id}/leads` (POST = import rows), `DELETE /campaigns/{id}/leads/{lead_id}` |
| **Queue / why was a lead skipped** | `GET /queue?campaign_id&status` (priority, `next_attempt_at`, `last_block_code/detail`); blocked attempts also appear in the call log with `block_code` |
| **Candidates & consent** | `GET /candidates?q&tag&consent`, `GET /candidates/{id}` (+consent history), `POST /consent`, `POST /consent/bulk` |
| **DNC** | `GET /dnc?q&active`, `POST /dnc`, `POST /dnc/import`, `DELETE /dnc/{phone}` body `{"reason"}` (mandatory), `GET /dnc/audit` (who/when/why) |
| **Open orders** | `GET/POST /open-orders`, `PATCH/DELETE /open-orders/{id}`, `PUT /open-orders` (Monday bulk replace), `POST /open-orders/sync-jobdiva`. `GET` returns `stale: true` when not updated for 7 days |
| **Templates** | `GET /templates`, `PUT /templates/{key}` `{subject?, body}`, `POST /templates/{key}/preview` — variables `{{first_name}} {{recruiter_name}} {{when}} {{meet_link}} {{booking_link}} {{specialty}} {{states}} {{when_phrase}} {{callback_number}}` |
| **Recruiters** | `GET/POST /recruiters`, `PATCH /recruiters/{id}`, `GET /recruiters/{id}/availability?tz=` (preview what ARIA would offer) |
| **Meetings** | `GET /meetings?start&end&recruiter_id&status`, `POST /meetings/{id}/cancel` |
| **Tasks** | `GET /tasks?status&type&recruiter_id&due_before`, `POST /tasks/{id}/complete` |
| **Notifications log** | `GET /notifications?status&call_id` |
| **Settings** | `GET /settings`, `PUT /settings` (admin): `calling_window_start/end`, `state_call_windows`, `max_calls_per_7d`, `max_voicemails_per_48h/7d`, `voicemail_retry_hours`, `no_answer_retry_hours`, `global_concurrency`, `live_transfer_enabled`, `transfer_business_hours`, `recording_enabled`, `test_numbers`, `calendly_booking_url`, `daily_summary_recipients`, `daily_summary_hour_et`, `open_orders_stale_days` |
| **Users / audit** | `GET/POST /users`, `PATCH /users/{id}` · `GET /audit-log?action=` (admin) |
| **System status** | `GET /status` (integration modes live/mock, ElevenLabs agent reachable?, JobDiva auth ok?) · `GET /healthz`, `GET /readyz` |
| **Admin tools** | `POST /calls/test` (live test call to an allow-listed number), `POST /dialer/tick`, `GET /webhooks/events` + `POST /webhooks/events/{id}/replay`, `POST /reports/daily-summary/send` |

## Key payloads
**Create campaign**
```json
POST /api/v1/campaigns
{"name":"ICU travellers – CA/OR","source_type":"jobdiva_hotlist","source_params":{"hotlist_id":4821,"lead_source":"reengagement"},
 "filters":{"specialties":["ICU"],"states":["CA","OR"]},"recruiter_id":"<id>","concurrency_limit":2,"auto_refresh":true}
```
`source_type`: `manual | jobdiva_hotlist | jobdiva_search | jobdiva_new_applicants`. A campaign starts as `draft` → call `/start`.
Priority inside the dialer: scheduled callbacks → hot leads → new applicants → re-engagement.

**Import leads (CSV rows parsed by the UI)**
```json
POST /api/v1/campaigns/{id}/leads
[{"phone":"(201) 555-0142","first_name":"Jane","last_name":"Doe","specialty":"ICU RN","state":"NJ","email":"jane@x.com",
  "jobdiva_candidate_id":501,"recruiter_email":"alex@ambe.com","source":"reengagement",
  "lead_source_note":"you registered on our website in March","consent":true,"consent_date":"2026-03-02T10:00:00Z","consent_source":"web form"}]
→ {"added":1,"invalid_phone":0,"filtered_out":0,"already_queued":0,"no_consent":0,"dnc":0}
```
Rows with `no_consent` are queued but **blocked & logged** by the compliance gate until consent is recorded.

**Call row (list)** — `id, conversation_id, status, outcome, qualification_tag, scenario_flags[], candidate{id,name,phone,specialty,state,jobdiva_candidate_id}, campaign{id,name}, recruiter{id,name}, created_at, started_at, ended_at, duration_secs, connected, voicemail, escalated, dnc, block_code, block_detail, is_test, meeting{id,start_utc,end_utc,meet_link,…}|null, summary, jobdiva_sync_status, jobdiva_synced_at, has_recording`

**Handoff package (`call.handoff`, mirrors SOW §8)** — `candidate{name,phone,email,jobdiva_candidate_id}, specialty, years_experience, assignment_status, contract_end_date, top_states[], target_start_date, weekly_rate_expectation (candidate's own words), shift, certifications, concerns, licensed, open_to_travel, scenario_flags[], qualification_tag, call_outcome, meeting{recruiter,start_utc,start_local,meet_link}|null, callback_at, summary, duration_secs, transcript_url, call_id`

## Behaviours the UI should reflect
- **Opt-out is instant**: a call that ends `outcome="dnc"` already has an active `/dnc` entry; the number cannot be dialled again.
- **Removing from DNC does not restore consent** — the UI should then prompt for `POST /consent`.
- A booked meeting appears in `/meetings` within seconds of the booking (the call row's `meeting` field fills in); the post-call JobDiva note typically lands < 1 min after hang-up (`jobdiva_sync_status` pending → synced; `failed` rows can be retried).
- Open-order edits apply to the **very next call** (ARIA queries the list live each time).
- `GET /overview.open_orders.stale` = true → show the Monday-update banner.
- Integrations in `mock` mode (see `/status`) mean no real calls/e-mails/SMS/JobDiva writes are happening yet.

## In-call tools & webhooks (for reference only — not called by the dashboard)
`POST /api/v1/tools/{record_call_data|get_open_orders|check_slots|book_meeting|send_booking_link|mark_dnc|request_callback|schedule_follow_up}`
(Bearer `TOOLS_SHARED_SECRET`, called by ElevenLabs) · `POST /api/v1/webhooks/elevenlabs` (HMAC `ElevenLabs-Signature`) ·
`POST /api/v1/webhooks/ringcentral/sms` (inbound STOP).
