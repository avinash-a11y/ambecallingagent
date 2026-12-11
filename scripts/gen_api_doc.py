"""Generate docs/API_ENDPOINTS.md from the live FastAPI routes (method, path, min role, summary)."""
import os, sys
os.environ.setdefault("ENV", "test"); os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:"); os.environ.setdefault("SCHEDULER_MODE", "off")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fastapi.routing import APIRoute  # noqa: E402
from app.main import app  # noqa: E402

def access(route: APIRoute) -> str:
    for d in route.dependant.dependencies:
        q = getattr(d.call, "__qualname__", "")
        if q.startswith("require.<locals>"):
            return d.call.__closure__[0].cell_contents + "+"
        if q == "current_principal":
            return "any login"
        if q == "tool_auth":
            return "tool secret"
    for d in getattr(route, "dependencies", []) or []:
        if getattr(d.dependency, "__name__", "") == "tool_auth":
            return "tool secret"
    if route.path.startswith("/api/v1/webhooks/elevenlabs") and route.methods == {"POST"}:
        return "HMAC signature"
    if route.path.startswith("/api/v1/webhooks/ringcentral"):
        return "RC token"
    if route.path in ("/api/v1/auth/login", "/healthz", "/readyz"):
        return "public"
    return "-"

groups: dict[str, list[tuple]] = {}
from app.routers import admin, dashboard, dev, tools, webhooks  # noqa: E402
all_routes = list(app.routes) + [r for m in (admin, dashboard, tools, webhooks, dev) for r in m.router.routes]
for r in all_routes:
    if isinstance(r, APIRoute) and r.path not in ("/openapi.json", "/docs", "/redoc"):
        tag = (r.tags or ["Other"])[0]
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            groups.setdefault(tag, []).append((r.path, m, access(r), (r.summary or r.name).replace("|", "/")))
order = ["Dashboard", "Admin", "ElevenLabs in-call tools", "Webhooks", "Health"]
out = ["# ARIA backend - endpoint index (generated)\n", "Access: `any login` = any dashboard role; `manager+` = manager or admin; `admin+` = admin only. "
       "Base path `/api/v1`. Full request/response schemas: `docs/openapi.json` or `/docs` (Swagger UI) on the running server.\n"]
for tag in order + [t for t in groups if t not in order]:
    if tag not in groups:
        continue
    out.append(f"\n## {tag}\n\n| Method | Path | Access | What it does |\n|---|---|---|---|")
    for path, m, acc, summ in sorted(groups[tag], key=lambda x: (x[0], x[1])):
        out.append(f"| {m} | `{path}` | {acc} | {summ} |")
open(os.path.join(os.path.dirname(__file__), "..", "docs", "API_ENDPOINTS.md"), "w").write("\n".join(out) + "\n")
print(sum(len(v) for v in groups.values()), "operations")
