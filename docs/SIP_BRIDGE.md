# SIP bridge: ElevenLabs ⇄ Asterisk ⇄ RingCentral  (template — validate in SOW week 2)

> ⚠️ This is a **starting template, not a tested configuration.** RingCentral registers "Other Phone" devices, not trunks, so the bridge must
> register as a phone. Validate audio quality, codecs and concurrency with RingCentral before relying on it. Twilio is the documented fallback.

## Call path
```
Backend → ElevenLabs  POST /v1/convai/sip-trunk/outbound-call
ElevenLabs ──SIP/TLS──▶ Bridge (Asterisk, static IP) ──SIP (registered device)──▶ RingCentral ──▶ candidate
```
The dial request carries `agent_phone_number_id`; ElevenLabs sends an INVITE to the **`outbound_trunk_config.address`** you registered
(`SIP_BRIDGE_ADDRESS`, transport `tls`), authenticating with `SIP_USERNAME/SIP_PASSWORD`.

## Asterisk (pjsip) skeleton
```ini
; /etc/asterisk/pjsip.conf  — one RingCentral registration per concurrent line (repeat the rc1 block as rc2, rc3 ...)
[transport-tls]
type=transport
protocol=tls
bind=0.0.0.0:5061
cert_file=/etc/asterisk/keys/bridge.crt
priv_key_file=/etc/asterisk/keys/bridge.key
method=tlsv1_2

[transport-udp]
type=transport
protocol=udp
bind=0.0.0.0:5060

; ---- ElevenLabs side (inbound to the bridge) ----
[elevenlabs]
type=endpoint
transport=transport-tls
context=from-elevenlabs
disallow=all
allow=ulaw,alaw
auth=elevenlabs-auth
aors=elevenlabs
media_encryption=sdes        ; match SIP_MEDIA_ENCRYPTION ("allowed")
direct_media=no
[elevenlabs-auth]
type=auth
auth_type=userpass
username=<SIP_USERNAME>
password=<SIP_PASSWORD>
[elevenlabs]
type=aor
max_contacts=1

; ---- RingCentral side (bridge registers as a phone) ----
[rc1-reg]
type=registration
transport=transport-udp
outbound_auth=rc1-auth
server_uri=sip:<RC_SIP_DOMAIN>              ; e.g. sip.ringcentral.com
client_uri=sip:<RC_USERNAME>@<RC_SIP_DOMAIN>
outbound_proxy=sip:<RC_OUTBOUND_PROXY>\;lr  ; e.g. sip10.ringcentral.com:5090
retry_interval=60
expiration=300
contact_user=rc1
[rc1-auth]
type=auth
auth_type=userpass
username=<RC_AUTHORIZATION_ID>
password=<RC_SIP_PASSWORD>
realm=<RC_SIP_DOMAIN>
[rc1]
type=endpoint
transport=transport-udp
context=from-ringcentral
disallow=all
allow=ulaw,alaw
outbound_auth=rc1-auth
aors=rc1
from_user=<RC_USERNAME>
from_domain=<RC_SIP_DOMAIN>
outbound_proxy=sip:<RC_OUTBOUND_PROXY>\;lr
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
[rc1]
type=aor
contact=sip:<RC_SIP_DOMAIN>
[rc1-identify]
type=identify
endpoint=rc1
match=<RC_SIP_IP_RANGE>
```
```ini
; /etc/asterisk/extensions.conf
[from-elevenlabs]
exten => _X.,1,NoOp(ARIA outbound to ${EXTEN})
 same => n,Set(CALLERID(num)=<ARIA_CALLER_ID>)       ; the Ambe RingCentral number shown to candidates
 same => n,Dial(PJSIP/${EXTEN}@rc1,45)                ; use a hunt-group/Local channel to spread across rc1..rcN lines
 same => n,Hangup()
```

## Checklist
- [ ] Static IP, DNS name + valid TLS certificate; firewall: TLS 5061 (ElevenLabs → bridge), SIP 5060/5090 + RTP range (bridge ↔ RingCentral), NTP.
- [ ] One RingCentral device per concurrent line; set `ARIA_CONCURRENCY` / `global_concurrency` ≤ number of registered lines.
- [ ] Caller ID shows the Ambe number (verify on a mobile phone; RingCentral may require the number to be assigned to the device's extension).
- [ ] Codecs G.711 (ulaw/alaw) both legs; no transcoding. Host in the same region as ElevenLabs to minimise latency.
- [ ] Answering-machine detection: ARIA's `voicemail_detection` tool handles it in the agent; no AMD needed at the bridge.
- [ ] Live transfer (optional): a transfer destination (`transfer_number`) must be reachable via the bridge dialplan; test blind vs conference (`ARIA_TRANSFER_TYPE`).
- [ ] Fail2ban / ACL: accept INVITEs only from ElevenLabs IPs and RingCentral ranges.
- [ ] Monitoring: registration status per line (`pjsip show registrations`), alert if any line is unregistered.
