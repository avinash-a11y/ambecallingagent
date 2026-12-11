import os

os.environ.update({
    "ENV": "test", "DATABASE_URL": "sqlite:///:memory:", "SCHEDULER_MODE": "off", "ADMIN_BOOTSTRAP_PASSWORD": "Adm1n-Passw0rd!",
    "ADMIN_BOOTSTRAP_EMAIL": "admin@ambe.test", "ELEVENLABS_WEBHOOK_SECRET": "whsec_test", "TOOLS_SHARED_SECRET": "tool_secret_test",
    "SECRET_KEY": "test-secret-key-test-secret-key-1234", "PUBLIC_BASE_URL": "https://aria.test",
    "COMPANY_CALLBACK_NUMBER": "+12015550100",
})

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.integrations.registry import build_registry, set_registry  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Campaign, Recruiter  # noqa: E402
from app.seed import seed  # noqa: E402

TOOL_HEADERS = {"Authorization": "Bearer tool_secret_test"}


def next_weekday_utc(hour_utc: int = 15, days_ahead: int = 1) -> datetime:
    """A future weekday at hour_utc (15:00 UTC = 10:00 ET): safely inside every calling window."""
    d = datetime.now(timezone.utc).replace(hour=hour_utc, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


@pytest.fixture()
def reg():
    r = build_registry(lambda: "https://calendly.com/ambe/20min")
    set_registry(r)
    yield r
    set_registry(None)


@pytest.fixture()
def db(reg):
    dbmod.Base.metadata.drop_all(dbmod.engine)
    dbmod.init_db()
    s = dbmod.SessionLocal()
    seed(s)
    yield s
    s.close()


@pytest.fixture()
def client(db):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def admin_headers(client):
    r = client.post("/api/v1/auth/login", json={"email": "admin@ambe.test", "password": "Adm1n-Passw0rd!"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def recruiter(db):
    r = Recruiter(name="Alex Rivera", email="alex@ambe.test", calendar_email="alex@ambe.test", timezone="America/New_York")
    db.add(r)
    db.commit()
    return r


@pytest.fixture()
def campaign(db, recruiter):
    c = Campaign(name="ICU re-engagement", status="active", concurrency_limit=5, recruiter_id=recruiter.id)
    db.add(c)
    db.commit()
    return c
