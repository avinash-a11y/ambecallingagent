"""Write docs/openapi.json (the machine-readable API contract for the dashboard team)."""
import json, os, sys
os.environ.setdefault("ENV", "test"); os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:"); os.environ.setdefault("SCHEDULER_MODE", "off")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.main import app  # noqa: E402
spec = app.openapi()
spec["servers"] = [{"url": "https://aria.ambe.example", "description": "Replace with PUBLIC_BASE_URL"}]
out = os.path.join(os.path.dirname(__file__), "..", "docs", "openapi.json")
json.dump(spec, open(out, "w"), indent=2)
print(f"{len(spec['paths'])} paths -> {out}")
