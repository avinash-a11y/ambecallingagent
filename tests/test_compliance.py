from datetime import datetime, timedelta, timezone

from app.models import Call
from app.services import compliance, leads
from app.services.dnc import add_dnc, remove_dnc
from tests.conftest import next_weekday_utc

PHONE = "+12015550142"  # NJ (Eastern)


def mk(db, phone=PHONE, consent=True, state="NJ"):
    c = leads.upsert_candidate(db, phone=phone, first_name="Jane", last_name="Doe", state=state, specialty="ICU RN",
                               consent=consent, consent_at=datetime.now(timezone.utc) - timedelta(days=30), consent_source="test")
    db.commit()
    return c


def test_allowed_in_window(db):
    assert compliance.evaluate(db, mk(db), next_weekday_utc(15)).allowed


def test_no_consent_blocks_permanently(db):
    r = compliance.evaluate(db, mk(db, consent=False), next_weekday_utc(15))
    assert not r.allowed and r.code == "no_consent" and r.permanent


def test_dnc_blocks_and_revokes_consent(db):
    c = mk(db)
    add_dnc(db, PHONE, reason="asked", source="call")
    db.commit()
    r = compliance.evaluate(db, c, next_weekday_utc(15))
    assert r.code == "dnc" and r.permanent
    assert c.consent_revoked_at is not None
    remove_dnc(db, PHONE, reason="mistake, verified by manager", actor="mgr")
    db.commit()
    # removal does NOT restore consent
    assert compliance.evaluate(db, c, next_weekday_utc(15)).code == "no_consent"


def test_outside_hours_defers_to_next_window(db):
    c = mk(db)
    now = next_weekday_utc(hour_utc=3)  # 22:00 ET previous evening
    r = compliance.evaluate(db, c, now)
    assert r.code == "outside_hours" and not r.permanent and r.retry_at > now


def test_state_override_is_stricter(db):
    c = mk(db, phone="+13055550123", state="FL")  # FL window ends 20:00 local
    now = next_weekday_utc(hour_utc=1, days_ahead=2)  # 20:00 ET
    assert compliance.evaluate(db, c, now).code == "outside_hours"


def test_frequency_limit_two_per_week(db):
    c = mk(db)
    for _ in range(2):
        db.add(Call(candidate_id=c.id, to_number=PHONE, status="completed", outcome="declined"))
    db.commit()
    r = compliance.evaluate(db, c, next_weekday_utc(15))
    assert r.code == "frequency_limit" and not r.permanent and r.retry_at


def test_callback_exempt_from_frequency(db):
    c = mk(db)
    for _ in range(2):
        db.add(Call(candidate_id=c.id, to_number=PHONE, status="completed", outcome="declined"))
    db.commit()
    assert compliance.evaluate(db, c, next_weekday_utc(15), is_callback=True).allowed


def test_voicemail_cooldown_48h(db):
    c = mk(db)
    now = next_weekday_utc(15)
    db.add(Call(candidate_id=c.id, to_number=PHONE, status="completed", outcome="voicemail", voicemail=True,
                created_at=now - timedelta(hours=5), ended_at=now - timedelta(hours=5)))
    db.commit()
    r = compliance.evaluate(db, c, now)
    assert r.code in ("voicemail_cooldown", "voicemail_same_day") and r.retry_at > now + timedelta(hours=40)


def test_invalid_number_blocked(db):
    c = mk(db)
    c.phone = "+4420794600958"  # UK
    db.commit()
    assert compliance.evaluate(db, c, next_weekday_utc(15)).code == "invalid_number"
