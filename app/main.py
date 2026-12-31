"""HTTP API for tenant-scoped golden member records."""
from __future__ import annotations

import html
import json
import logging
import os
import re
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import logging_setup
from . import normalize as n
from .db import Database
from .merge import IngestError, ingest_payload
from .outcomes import OutcomeError, record_outcome
from .priority import build_worklist
from .ratelimit import TokenBucketLimiter

log = logging.getLogger("golden.api")
TENANT_RE = r"^[a-z0-9][a-z0-9_-]{0,62}$"
SEED_ORDER = ("recent_claims.json", "members_page_1.json", "members_page_2.json", "members_page_3.json")


def _parse_keys(raw: str | None) -> dict[str, str]:
    """API_KEYS="key1:tenantA,key2:tenantB". Empty -> auth disabled (local dev)."""
    keys = {}
    for part in (raw or "").split(","):
        if ":" in part:
            k, t = part.strip().split(":", 1)
            keys[k] = t
    return keys


def create_app(db_path: str | None = None, seed_dir: str | None = None, seed_tenant: str | None = None,
               api_keys: str | None = None, rate_limit: tuple[float, int] | None = None,
               rate_limit_clock=None) -> FastAPI:
    logging_setup.configure(os.getenv("LOG_LEVEL", "INFO"))
    db_path = db_path or os.getenv("DB_PATH", "var/golden.db")
    seed_dir = seed_dir if seed_dir is not None else os.getenv("SEED_DIR", "data")
    seed_tenant = seed_tenant or os.getenv("SEED_TENANT", "lcpa")
    keys = _parse_keys(api_keys if api_keys is not None else os.getenv("API_KEYS"))
    if rate_limit is None and os.getenv("RATE_LIMIT_ENABLED", "true").lower() != "false":
        rate_limit = (float(os.getenv("RATE_LIMIT_RPS", "10")), int(os.getenv("RATE_LIMIT_BURST", "20")))
    limiter = (TokenBucketLimiter(*rate_limit, **({"clock": rate_limit_clock} if rate_limit_clock else {}))
               if rate_limit and rate_limit[0] > 0 else None)
    trust_proxy = os.getenv("TRUST_PROXY", "false").lower() == "true"
    state: dict[str, Any] = {"ready": False, "started_at": n.iso_utc(datetime.now(timezone.utc)),
                             "requests": Counter(), "seed": None}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state["db"] = Database(db_path)
        if seed_dir and Path(seed_dir).is_dir():
            results = {}
            for name in SEED_ORDER:
                p = Path(seed_dir) / name
                if p.exists():
                    try:
                        results[name] = ingest_payload(state["db"], seed_tenant, json.loads(p.read_text()), name)["status"]
                    except (IngestError, json.JSONDecodeError) as e:
                        results[name] = f"error: {e}"
                        log.error("seed_ingest_failed", extra={"file": name, "error": str(e)})
            state["seed"] = {"tenant": seed_tenant, "files": results}
        state["ready"] = True
        log.info("startup_complete", extra={"db_path": db_path, "seed": state["seed"], "auth": bool(keys)})
        yield

    app = FastAPI(title="Gravity golden-record service", version="1.0.0", lifespan=lifespan)

    def db() -> Database:
        return state["db"]

    # ------------------------------------------------------------------ #
    # Registered first => runs inside request_log, so 429s are still logged and counted.
    @app.middleware("http")
    async def rate_limit_mw(request: Request, call_next):
        parts = request.url.path.split("/")
        if limiter is None or len(parts) < 4 or parts[1:3] != ["v1", "tenants"]:
            return await call_next(request)  # ops endpoints (/healthz, /readyz, /admin, /metrics) are exempt
        tenant = parts[3]
        auth = request.headers.get("authorization") or ""
        cred = request.headers.get("x-api-key") or (auth[7:] if auth.lower().startswith("bearer ") else None)
        if cred:
            client = "key:" + n.sha256_of(cred)[:16]  # never keep raw keys in memory maps / logs
        else:
            fwd = request.headers.get("x-forwarded-for") if trust_proxy else None
            client = "ip:" + (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown"))
        d = limiter.check(f"{tenant}|{client}")
        headers = {"X-RateLimit-Limit": str(d.limit), "X-RateLimit-Remaining": str(d.remaining)}
        if not d.allowed:
            headers["Retry-After"] = limiter.retry_after_header(d)
            log.warning("rate_limited", extra={"tenant": tenant, "client": client, "retry_after_s": round(d.retry_after, 3)})
            return JSONResponse({"detail": "rate limit exceeded", "retry_after_seconds": round(d.retry_after, 3)},
                                status_code=429, headers=headers)
        response = await call_next(request)
        response.headers.update(headers)
        return response

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled_error", extra={"request_id": rid, "path": request.url.path})
            response = JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
        route = request.scope.get("route")
        template = getattr(route, "path", "rate_limited" if response.status_code == 429 else "unmatched")
        state["requests"][(request.method, template, response.status_code)] += 1
        response.headers["x-request-id"] = rid
        log.info("request", extra={
            "request_id": rid, "method": request.method, "route": template, "status": response.status_code,
            "duration_ms": round((time.perf_counter() - start) * 1000, 2),
        })
        return response

    def tenant_auth(tenant: str, authorization: str | None = Header(None), x_api_key: str | None = Header(None)) -> str:
        if not re.match(TENANT_RE, tenant):
            raise HTTPException(400, "invalid tenant id")
        if keys:
            token = x_api_key or (authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None)
            if not token or token not in keys:
                raise HTTPException(401, "missing or invalid API key")
            if keys[token] != tenant:
                raise HTTPException(403, "API key is not valid for this tenant")
        return tenant

    def _golden(row) -> dict:
        return json.loads(row["golden_json"])

    # ------------------------------------------------------------------ #
    # Ops
    @app.get("/healthz", tags=["ops"])
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz():
        ok = state["ready"] and "db" in state and state["db"].ping()
        return JSONResponse({"status": "ready" if ok else "not_ready"}, status_code=200 if ok else 503)

    def _status() -> dict:
        conn = db().connect()
        tenants = {}
        q = lambda sql: {r[0]: r[1] for r in conn.execute(sql)}  # noqa: E731
        members = q("SELECT tenant_id, COUNT(*) FROM members GROUP BY tenant_id")
        obs = q("SELECT tenant_id, COUNT(*) FROM member_observations GROUP BY tenant_id")
        claims = q("SELECT tenant_id, COUNT(*) FROM claims GROUP BY tenant_id")
        orphan = q("SELECT c.tenant_id, COUNT(DISTINCT c.mbr_id) FROM claims c LEFT JOIN members m"
                   " ON m.tenant_id=c.tenant_id AND m.mbr_id=c.mbr_id WHERE m.mbr_id IS NULL GROUP BY c.tenant_id")
        outcomes = q("SELECT tenant_id, COUNT(*) FROM outcomes GROUP BY tenant_id")
        dead = q("SELECT tenant_id, COUNT(*) FROM dead_letters GROUP BY tenant_id")
        audits = q("SELECT tenant_id, COUNT(*) FROM merge_audit GROUP BY tenant_id")
        files = q("SELECT tenant_id, COUNT(*) FROM ingest_files GROUP BY tenant_id")
        for t in sorted(set(members) | set(claims) | set(outcomes) | set(dead) | set(files)):
            consent, dq, contactable, open_gaps = Counter(), Counter(), 0, Counter()
            for row in conn.execute("SELECT golden_json FROM members WHERE tenant_id=?", (t,)):
                g = _golden(row)
                consent[g["consent_status"]] += 1
                contactable += g["contactable"]
                dq.update(g["dq_flags"])
                open_gaps.update(g["open_gaps"])
            last = conn.execute("SELECT filename, kind, ingested_at, records_new, records_rejected FROM ingest_files"
                                " WHERE tenant_id=? ORDER BY ingested_at DESC, rowid DESC LIMIT 1", (t,)).fetchone()
            tenants[t] = {
                "members": members.get(t, 0), "member_observations": obs.get(t, 0), "claims": claims.get(t, 0),
                "claims_for_unknown_members": orphan.get(t, 0), "outcomes": outcomes.get(t, 0),
                "dead_letters": dead.get(t, 0), "merge_audit_entries": audits.get(t, 0),
                "files_ingested": files.get(t, 0), "contactable_members": contactable,
                "consent": dict(consent), "open_gaps": dict(open_gaps), "dq_flags": dict(dq.most_common()),
                "last_ingest": dict(last) if last else None,
            }
        return {"service": "golden-records", "ready": state["ready"], "started_at": state["started_at"],
                "seed": state["seed"], "tenants": tenants}

    @app.get("/admin/status", tags=["ops"])
    def admin_status():
        return _status()

    @app.get("/admin", response_class=HTMLResponse, tags=["ops"])
    def admin_view():
        s = _status()
        e = html.escape
        rows = []
        for t, v in s["tenants"].items():
            li = v["last_ingest"] or {}
            kv = lambda d: "<br>".join(f"{e(str(k))}: {e(str(c))}" for k, c in d.items()) or "–"  # noqa: E731
            rows.append(
                f"<tr><td>{e(t)}</td><td>{v['members']}</td><td>{v['contactable_members']}</td><td>{v['claims']}"
                f" ({v['claims_for_unknown_members']} unmatched)</td><td>{v['outcomes']}</td><td>{v['dead_letters']}</td>"
                f"<td>{v['files_ingested']}</td><td>{e(str(li.get('filename')))}<br><small>{e(str(li.get('ingested_at')))}"
                f"</small></td><td>{kv(v['consent'])}</td><td>{kv(v['open_gaps'])}</td><td>{kv(v['dq_flags'])}</td></tr>")
        body = "".join(rows) or "<tr><td colspan=11>No data ingested yet</td></tr>"
        return f"""<!doctype html><html><head><meta charset=utf-8><title>Golden records · status</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>body{{font:14px/1.45 system-ui,sans-serif;margin:2rem;color:#1a1a1a}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #ddd;padding:.45rem .6rem;text-align:left;vertical-align:top}}th{{background:#f4f4f4}}
.ok{{color:#0a7d32}}.bad{{color:#b00020}}small{{color:#666}}</style></head><body>
<h1>Golden-record service</h1>
<p>Status: <b class="{'ok' if s['ready'] else 'bad'}">{'ready' if s['ready'] else 'not ready'}</b> ·
started {e(s['started_at'])} · <a href="/admin/status">JSON</a> · <a href="/metrics">metrics</a> · <a href="/docs">API docs</a></p>
<table><tr><th>Tenant</th><th>Members</th><th>Contactable</th><th>Claims</th><th>Outcomes</th><th>Dead letters</th>
<th>Files</th><th>Last ingest</th><th>Consent</th><th>Open gaps</th><th>Data-quality flags</th></tr>{body}</table>
</body></html>"""

    @app.get("/metrics", response_class=PlainTextResponse, tags=["ops"])
    def metrics():
        lines = ["# TYPE http_requests_total counter"]
        for (method, route, status), c in sorted(state["requests"].items()):
            lines.append(f'http_requests_total{{method="{method}",route="{route}",status="{status}"}} {c}')
        for name, table in (("golden_members", "members"), ("golden_claims", "claims"),
                            ("golden_outcomes", "outcomes"), ("golden_dead_letters", "dead_letters"),
                            ("golden_ingest_files", "ingest_files")):
            lines.append(f"# TYPE {name} gauge")
            for t, c in db().connect().execute(f"SELECT tenant_id, COUNT(*) FROM {table} GROUP BY tenant_id"):
                lines.append(f'{name}{{tenant="{t}"}} {c}')
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------ #
    # Tenant API
    @app.post("/v1/tenants/{tenant}/ingest", tags=["ingest"])
    def ingest(payload: Any = Body(...), filename: str | None = Query(None), tenant: str = Depends(tenant_auth)):
        """Ingest one raw export (members page or claims feed). Replays are no-ops."""
        try:
            return ingest_payload(db(), tenant, payload, filename)
        except IngestError as e:
            raise HTTPException(422, str(e))

    @app.get("/v1/tenants/{tenant}/members/{mbr_id}", tags=["members"])
    def get_member(mbr_id: str, tenant: str = Depends(tenant_auth)):
        row = db().connect().execute(
            "SELECT golden_json, updated_at FROM members WHERE tenant_id=? AND mbr_id=?", (tenant, mbr_id.strip())
        ).fetchone()
        if not row:
            raise HTTPException(404, "member not found")
        return {**_golden(row), "updated_at": row["updated_at"]}

    @app.get("/v1/tenants/{tenant}/members", tags=["members"])
    def search_members(
        tenant: str = Depends(tenant_auth),
        care_manager: str | None = None,
        open_gap: str | None = Query(None, description="CBP or EED"),
        contactable: bool | None = None,
        name: str | None = Query(None, description="case-insensitive substring of first or last name"),
        limit: int = Query(50, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ):
        sql, args = "SELECT golden_json FROM members WHERE tenant_id=?", [tenant]
        if care_manager:
            sql += " AND care_manager = ? COLLATE NOCASE"
            args.append(care_manager.strip())
        sql += " ORDER BY mbr_id"
        out = []
        for row in db().connect().execute(sql, args):
            g = _golden(row)
            if open_gap and open_gap.upper() not in g["open_gaps"]:
                continue
            if contactable is not None and g["contactable"] != contactable:
                continue
            if name and name.lower() not in f"{g.get('first_name')} {g.get('last_name')}".lower():
                continue
            out.append(g)
        return {"total": len(out), "limit": limit, "offset": offset, "items": out[offset:offset + limit]}

    @app.get("/v1/tenants/{tenant}/care-managers", tags=["members"])
    def care_managers(tenant: str = Depends(tenant_auth)):
        rows = db().connect().execute(
            "SELECT care_manager, COUNT(*) c FROM members WHERE tenant_id=? GROUP BY care_manager ORDER BY care_manager",
            (tenant,))
        return [{"care_manager": r["care_manager"], "members": r["c"]} for r in rows]

    @app.get("/v1/tenants/{tenant}/worklist/{care_manager}", tags=["worklist"])
    def worklist(care_manager: str, tenant: str = Depends(tenant_auth),
                 as_of: str | None = Query(None, description="ISO timestamp to score against (default now)"),
                 limit: int = Query(100, ge=1, le=1000)):
        # A literal "+" in a query string decodes to a space ("…T00:00:00 00:00"); undo that.
        now = n.parse_ts(as_of.replace(" ", "+")) if as_of else datetime.now(timezone.utc)
        if now is None:
            raise HTTPException(422, "as_of must be ISO-8601")
        rows = db().connect().execute(
            "SELECT golden_json FROM members WHERE tenant_id=? AND care_manager = ? COLLATE NOCASE",
            (tenant, care_manager.strip()))
        result = build_worklist([_golden(r) for r in rows], now)
        result["items"] = result["items"][:limit]
        return {"care_manager": care_manager, **result}

    @app.post("/v1/tenants/{tenant}/outcomes", status_code=201, tags=["outcomes"])
    def post_outcome(body: dict = Body(..., examples=[{"mbr_id": "SYN-M-017182", "outcome": "reached",
                                                      "contacted_at": "2026-12-20T15:00:00Z", "care_manager": "Jackson D."}]),
                     idempotency_key: str | None = Header(None), tenant: str = Depends(tenant_auth)):
        try:
            status, resp = record_outcome(db(), tenant, idempotency_key or "", body)
        except OutcomeError as e:
            raise HTTPException(e.status, e.detail)
        return JSONResponse(resp, status_code=status)

    @app.get("/v1/tenants/{tenant}/members/{mbr_id}/audit", tags=["members"])
    def member_audit(mbr_id: str, tenant: str = Depends(tenant_auth)):
        rows = db().connect().execute(
            "SELECT field, old_value, new_value, cause, created_at FROM merge_audit WHERE tenant_id=? AND mbr_id=?"
            " ORDER BY id", (tenant, mbr_id))
        return [{**dict(r), "old_value": json.loads(r["old_value"]) if r["old_value"] else None,
                 "new_value": json.loads(r["new_value"])} for r in rows]

    @app.get("/v1/tenants/{tenant}/dead-letters", tags=["ingest"])
    def dead_letters(tenant: str = Depends(tenant_auth)):
        rows = db().connect().execute(
            "SELECT kind, reason, record_json, source_file, created_at FROM dead_letters WHERE tenant_id=?"
            " ORDER BY created_at", (tenant,))
        return [{**dict(r), "record_json": json.loads(r["record_json"])} for r in rows]

    @app.get("/", include_in_schema=False)
    def root():
        return {"service": "golden-records", "docs": "/docs", "admin": "/admin", "health": "/healthz", "ready": "/readyz"}

    return app


app = create_app()
