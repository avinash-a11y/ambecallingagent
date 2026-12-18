"""Environment-driven configuration.

Every external system has a MODE of ``live`` | ``mock`` | ``auto``.
``auto`` (default) = live when credentials are present, otherwise mock, so the
whole stack runs end-to-end on a laptop with zero external accounts.
Business rules that managers may tune at runtime (calling window, frequency
limits, ...) live in the ``settings`` DB table (see services/settings.py);
the values below are only first-boot defaults.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # ---- core -------------------------------------------------------------
    env: str = "development"  # development | production | test
    database_url: str = "sqlite:///./aria.db"
    redis_url: str = "redis://localhost:6379/0"
    public_base_url: str = "http://localhost:8000"  # URL ElevenLabs can reach (tools + webhooks)
    secret_key: str = "change-me-in-production"  # JWT signing
    jwt_ttl_minutes: int = 60 * 12
    cors_origins: str = "*"  # comma separated list of dashboard origins
    admin_bootstrap_email: str = "admin@ambe.local"
    admin_bootstrap_password: str = ""  # if empty, no bootstrap admin is created
    admin_api_key: str = ""  # optional static key for server-to-server dashboard calls
    scheduler_mode: str = "inprocess"  # inprocess | celery | off
    company_name: str = "Ambe Healthcare Staffing"
    company_callback_number: str = ""  # number spoken in voicemail / SMS (Ambe RingCentral number)
    default_timezone: str = "America/New_York"

    # ---- ElevenLabs -------------------------------------------------------
    elevenlabs_mode: str = "auto"
    elevenlabs_api_key: str = ""
    elevenlabs_base_url: str = "https://api.elevenlabs.io"
    elevenlabs_agent_id: str = ""
    elevenlabs_agent_phone_number_id: str = ""  # ElevenLabs phone number id (Twilio number or SIP trunk to RingCentral)
    elevenlabs_phone_provider: str = "auto"  # auto | twilio | sip_trunk (auto asks ElevenLabs once)
    # auto: when ElevenLabs is configured but no phone number is attached yet, calls are SIMULATED end to end
    # (scripted conversation through the real tools + post-call pipeline, nothing is dialled). on | off force it.
    call_simulation: str = "auto"
    elevenlabs_webhook_secret: str = ""  # HMAC secret for post-call webhooks
    tools_shared_secret: str = ""  # bearer secret ElevenLabs sends on tool calls
    elevenlabs_webhook_tolerance_secs: int = 30 * 60

    # ---- JobDiva ----------------------------------------------------------
    jobdiva_mode: str = "auto"
    jobdiva_base_url: str = "https://api.jobdiva.com"
    jobdiva_client_id: str = ""
    jobdiva_username: str = ""
    jobdiva_password: str = ""
    jobdiva_auth_scheme: str = "Bearer"  # header scheme for the token ("" = raw token)
    jobdiva_note_action: str = "ARIA AI Call"
    jobdiva_task_note_action: str = "ARIA Task"
    jobdiva_hot_leads_hotlist_id: int = 0
    # JSON maps, e.g. {"consent":"TCPA Consent","consent_date":"TCPA Consent Date"}  (UDF *names*)
    jobdiva_udf_names: str = "{}"
    # JSON map UDF name -> numeric userfieldId, used when writing UDFs back
    jobdiva_udf_ids: str = "{}"

    # ---- Google (Calendar + Gmail via domain-wide delegation) -------------
    google_mode: str = "auto"
    google_service_account_json: str = ""  # path to key file OR the raw JSON
    google_workspace_domain: str = ""
    system_email_sender: str = ""  # mailbox used for system mails (daily summary, alerts)
    calendar_send_invites: bool = True

    # ---- Calendly ---------------------------------------------------------
    calendly_booking_url: str = ""  # "20-Min Recruiter Discovery Call" event type link
    calendly_api_token: str = ""  # optional: enables single-use scheduling links
    calendly_event_type_uri: str = ""  # https://api.calendly.com/event_types/XXXX (for single-use links)

    # ---- RingCentral SMS --------------------------------------------------
    ringcentral_mode: str = "auto"
    ringcentral_server: str = "https://platform.ringcentral.com"
    ringcentral_client_id: str = ""
    ringcentral_client_secret: str = ""
    ringcentral_jwt: str = ""
    ringcentral_sms_from: str = ""  # SMS-enabled Ambe number (10DLC-registered)
    ringcentral_webhook_token: str = ""  # verification token for inbound-SMS webhook (STOP)

    # ---- misc -------------------------------------------------------------
    recording_enabled: bool = False
    sentry_dsn: str = ""

    @property
    def is_prod(self) -> bool:
        return self.env == "production"

    def mode(self, name: str, has_creds: bool) -> str:
        configured = getattr(self, f"{name}_mode")
        if configured in ("live", "mock"):
            return configured
        return "live" if has_creds else "mock"

    # resolved modes -------------------------------------------------------
    @property
    def elevenlabs_live(self) -> bool:
        return self.mode("elevenlabs", bool(self.elevenlabs_api_key and self.elevenlabs_agent_id)) == "live"

    @property
    def call_simulation_active(self) -> bool:
        if self.call_simulation == "on":
            return True
        if self.call_simulation == "off":
            return False
        return self.elevenlabs_live and not self.elevenlabs_agent_phone_number_id

    @property
    def jobdiva_live(self) -> bool:
        return self.mode("jobdiva", bool(self.jobdiva_client_id and self.jobdiva_username and self.jobdiva_password)) == "live"

    @property
    def google_live(self) -> bool:
        return self.mode("google", bool(self.google_service_account_json)) == "live"

    @property
    def ringcentral_live(self) -> bool:
        return self.mode("ringcentral", bool(self.ringcentral_client_id and self.ringcentral_jwt and self.ringcentral_sms_from)) == "live"


@lru_cache
def get_config() -> Config:
    return Config()


def reset_config_cache() -> None:  # used by tests
    get_config.cache_clear()
