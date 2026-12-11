
def test_cron_requires_secret(client, monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    assert client.get("/api/v1/internal/cron/tick").status_code == 503
    monkeypatch.setenv("CRON_SECRET", "s3cret")
    assert client.get("/api/v1/internal/cron/tick").status_code == 401
    assert client.get("/api/v1/internal/cron/tick", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_run_cycle_real():
    from app.routers.cron import run_cycle
    out = run_cycle(window=0)
    assert out["errors"] == {} and out["ran"].get("dialer_tick") == 1
