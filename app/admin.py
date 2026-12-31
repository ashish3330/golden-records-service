"""Admin / status view: aggregate counts only (no member names, phones or IDs)."""
from __future__ import annotations

import html
import json
from urllib.parse import quote
import sqlite3
from collections import Counter
from datetime import datetime

from .priority import build_worklist

DQ_LABELS = {
    "unknown_opt_out_value": "Opt-out value blank or unrecognised (treated as do-not-contact)",
    "invalid_phone_in_latest_snapshot": "Latest snapshot had an unusable phone",
    "no_valid_phone": "No usable phone on file at all",
    "last_contact_after_snapshot": "Contact dated after the snapshot (quarantined)",
    "last_outcome_wrong_number": "Last outcome was wrong_number",
    "conflicting_records_same_snapshot": "Conflicting records for the same snapshot date",
    "invalid_risk_tier": "Risk tier missing or outside 1–4",
    "missing_care_manager": "No care manager assigned",
    "invalid_gap_codes_dropped": "Junk gap codes dropped",
    "unparseable_last_contact_at": "Unparseable last_contact_at",
    "unparseable_deceased_date": "Unparseable deceased_date",
    "name_changed_across_sources": "Name differs between source records (identity check)",
}
CONSENT_LABELS = {"contactable": "Contactable", "unknown": "Unknown (excluded)", "opted_out": "Opted out"}


def collect(conn: sqlite3.Connection, now: datetime) -> dict:
    def per_tenant(sql: str) -> dict:
        return {r[0]: r[1] for r in conn.execute(sql)}

    members = per_tenant("SELECT tenant_id, COUNT(*) FROM members GROUP BY tenant_id")
    obs = per_tenant("SELECT tenant_id, COUNT(*) FROM member_observations GROUP BY tenant_id")
    claims = per_tenant("SELECT tenant_id, COUNT(*) FROM claims GROUP BY tenant_id")
    orphan = per_tenant(
        "SELECT c.tenant_id, COUNT(DISTINCT c.mbr_id) FROM claims c LEFT JOIN members m"
        " ON m.tenant_id=c.tenant_id AND m.mbr_id=c.mbr_id WHERE m.mbr_id IS NULL GROUP BY c.tenant_id")
    outcomes = per_tenant("SELECT tenant_id, COUNT(*) FROM outcomes GROUP BY tenant_id")
    dead = per_tenant("SELECT tenant_id, COUNT(*) FROM dead_letters GROUP BY tenant_id")
    audits = per_tenant("SELECT tenant_id, COUNT(*) FROM merge_audit GROUP BY tenant_id")
    files = per_tenant("SELECT tenant_id, COUNT(*) FROM ingest_files GROUP BY tenant_id")

    tenants = {}
    for t in sorted(set(members) | set(claims) | set(outcomes) | set(dead) | set(files)):
        consent, dq, open_gaps, closed_by_claim = Counter(), Counter(), Counter(), Counter()
        contactable = 0
        by_cm: dict[str, list[dict]] = {}
        for row in conn.execute("SELECT golden_json FROM members WHERE tenant_id=?", (t,)):
            g = json.loads(row["golden_json"])
            consent[g["consent_status"]] += 1
            contactable += g["contactable"]
            dq.update(g["dq_flags"])
            open_gaps.update(g["open_gaps"])
            for m, gap in g.get("gaps", {}).items():
                if gap["status"] == "closed" and gap["source"].startswith("claim:"):
                    closed_by_claim[m] += 1
            by_cm.setdefault(g.get("care_manager") or "(unassigned)", []).append(g)

        cm_outcomes = {r[0]: r[1] for r in conn.execute(
            "SELECT COALESCE(m.care_manager, '(unassigned)'), COUNT(*) FROM outcomes o JOIN members m"
            " ON m.tenant_id=o.tenant_id AND m.mbr_id=o.mbr_id WHERE o.tenant_id=? GROUP BY 1", (t,))}
        care_managers = []
        for cm, gs in sorted(by_cm.items()):
            wl = build_worklist(gs, now)
            care_managers.append({
                "care_manager": cm, "members": len(gs), "on_worklist": wl["count"],
                "open_gaps": sum(len(g["open_gaps"]) for g in gs),
                "high_risk_on_worklist": sum(1 for i in wl["items"] if (i["risk_tier"] or 0) >= 4),
                "outcomes_logged": cm_outcomes.get(cm, 0),
            })

        history = [dict(r) for r in conn.execute(
            "SELECT filename, kind, records_total, records_new, records_rejected, members_changed, ingested_at,"
            " replays, last_replayed_at, substr(sha256, 1, 12) AS sha256 FROM ingest_files WHERE tenant_id=?"
            " ORDER BY ingested_at DESC, rowid DESC LIMIT 25", (t,))]
        tenants[t] = {
            "members": members.get(t, 0), "member_observations": obs.get(t, 0), "claims": claims.get(t, 0),
            "claims_for_unknown_members": orphan.get(t, 0), "outcomes": outcomes.get(t, 0),
            "dead_letters": dead.get(t, 0), "merge_audit_entries": audits.get(t, 0),
            "files_ingested": files.get(t, 0), "contactable_members": contactable,
            "replays_ignored": conn.execute(
                "SELECT COALESCE(SUM(replays), 0) FROM ingest_files WHERE tenant_id=?", (t,)).fetchone()[0],
            "on_any_worklist": sum(c["on_worklist"] for c in care_managers),
            "consent": dict(consent), "open_gaps": dict(sorted(open_gaps.items())),
            "gaps_closed_by_claims": dict(sorted(closed_by_claim.items())),
            "dq_flags": dict(dq.most_common()),
            "outcomes_by_type": {r[0]: r[1] for r in conn.execute(
                "SELECT outcome, COUNT(*) FROM outcomes WHERE tenant_id=? GROUP BY outcome ORDER BY 2 DESC", (t,))},
            "dead_letters_by_reason": {r[0]: r[1] for r in conn.execute(
                "SELECT kind || ': ' || reason, COUNT(*) FROM dead_letters WHERE tenant_id=? GROUP BY 1 ORDER BY 2 DESC",
                (t,))},
            "care_managers": care_managers,
            "last_ingest": history[0] if history else None,
            "ingest_history": history,
        }
    return tenants


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#16181d;--muted:#5f6673;--line:#e3e6eb;--accent:#2457d6;--ok:#127a3a;
--warn:#a15c00;--bad:#b3261e;--bar:#dfe6f7}
@media (prefers-color-scheme:dark){:root{--bg:#111318;--card:#1a1d24;--ink:#e8eaee;--muted:#9aa1ad;--line:#2b2f38;
--accent:#7aa2ff;--ok:#5fd08a;--warn:#f0b35a;--bad:#ff8a80;--bar:#27324d}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);
color:var(--ink)}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;flex-wrap:wrap;align-items:center;gap:.75rem 1.5rem;padding:1rem 1.5rem;background:var(--card);
border-bottom:1px solid var(--line)}header h1{font-size:1.1rem;margin:0}.links{margin-left:auto;display:flex;flex-wrap:wrap;gap:.4rem 1rem}
.pill{display:inline-flex;align-items:center;gap:.4rem;padding:.15rem .6rem;border-radius:99px;font-weight:600;
font-size:.8rem;border:1px solid currentColor}.pill.ok{color:var(--ok)}.pill.bad{color:var(--bad)}
.dot{width:.5rem;height:.5rem;border-radius:50%;background:currentColor}
main{padding:1.25rem 1.5rem;max-width:1280px;margin:0 auto}.meta{color:var(--muted);font-size:.85rem;overflow-wrap:anywhere}
@media (max-width:600px){header,main{padding-left:1rem;padding-right:1rem}.links{margin-left:0}}
h2{font-size:1rem;margin:1.75rem 0 .75rem}h3{font-size:.8rem;margin:0 0 .6rem;color:var(--muted);
text-transform:uppercase;letter-spacing:.04em}
.kpis{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(150px,45%),1fr));gap:.75rem}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:.9rem 1rem}
.kpi .v{font-size:1.6rem;font-weight:650;font-variant-numeric:tabular-nums}.kpi .l{color:var(--muted);font-size:.8rem}
.kpi .s{font-size:.75rem;color:var(--muted)}.kpi.warn .v{color:var(--warn)}.kpi.bad .v{color:var(--bad)}
.kpi.ok .v{color:var(--ok)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:.75rem;margin-top:.75rem}
.bar-row{display:grid;grid-template-columns:1fr auto;gap:.15rem .75rem;margin:.45rem 0;font-size:.85rem}
.bar{grid-column:1/-1;height:6px;border-radius:3px;background:var(--line);overflow:hidden}
.bar>span{display:block;height:100%;background:var(--accent)}.bar.warn>span{background:var(--warn)}
.bar.bad>span{background:var(--bad)}.bar.ok>span{background:var(--ok)}
.n{font-variant-numeric:tabular-nums;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:.85rem}th,td{padding:.45rem .6rem;text-align:left;
border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--muted);font-weight:600;font-size:.75rem;
text-transform:uppercase;letter-spacing:.03em}td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
.tbl{overflow-x:auto}.empty{color:var(--muted);font-style:italic}code{font-size:.8rem;color:var(--muted)}
.tag{display:inline-block;padding:0 .45rem;border-radius:4px;font-size:.75rem;background:var(--bar)}
footer{color:var(--muted);font-size:.8rem;padding:1rem 1.5rem 2rem;max-width:1280px;margin:0 auto}
"""


def _e(v) -> str:
    return html.escape(str(v))


def _bars(d: dict, total: int, labels: dict | None = None, tone=lambda k: "") -> str:
    if not d:
        return '<p class="empty">None</p>'
    out = []
    for k, c in d.items():
        pct = 0 if not total else round(100 * c / total)
        out.append(f'<div class="bar-row"><span>{_e((labels or {}).get(k, k))}</span><span class="n">{c}'
                   f' <code>{pct}%</code></span><div class="bar {tone(k)}"><span style="width:{pct}%"></span></div></div>')
    return "".join(out)


def _kpi(label, value, sub="", tone="") -> str:
    return f'<div class="kpi {tone}"><div class="v">{_e(value)}</div><div class="l">{_e(label)}</div>' \
           f'<div class="s">{_e(sub)}</div></div>'


def render(status: dict, selected: str | None) -> str:
    tenants = status["tenants"]
    ready = status["ready"]
    tenant_links = " ".join(
        f'<a href="/admin?tenant={_e(t)}"{" style=font-weight:700" if t == selected else ""}>{_e(t)}</a>'
        for t in tenants) if len(tenants) > 1 else ""
    head = f"""<header><h1>Golden-record service</h1>
<span class="pill {'ok' if ready else 'bad'}"><span class="dot"></span>{'Ready' if ready else 'Not ready'}</span>
<span class="meta">started {_e(status['started_at'])} · page generated {_e(status['generated_at'])}<br>
storage {_e(status['storage']['engine'])} at <code>{_e(status['storage']['path'])}</code>
({round(status['storage']['size_bytes'] / 1024)} KB, persistent disk: {_e(status['storage']['persistent'])})</span>
<nav class="links">{tenant_links}<a href="/admin/status">JSON</a><a href="/metrics">Metrics</a>
<a href="/docs">API docs</a><a href="/healthz">Health</a><a href="/readyz">Ready</a></nav></header>"""

    if not tenants or selected not in tenants:
        body = '<main><p class="empty">No data ingested yet.</p></main>'
        return _page(head + body)

    v = tenants[selected]
    m = v["members"] or 1
    li = v["last_ingest"] or {}
    kpis = "".join([
        _kpi("Golden members", v["members"], f"{v['member_observations']} source records"),
        _kpi("Contactable", v["contactable_members"], f"{round(100 * v['contactable_members'] / m)}% of members"),
        _kpi("On a worklist now", v["on_any_worklist"], "eligible with an open gap"),
        *[_kpi(f"Open {k} gaps", c, f"{v['gaps_closed_by_claims'].get(k, 0)} closed by recent claims")
          for k, c in v["open_gaps"].items()],
        _kpi("Outcomes logged", v["outcomes"], "via POST /outcomes"),
        _kpi("Dead letters", v["dead_letters"], "rejected records", "bad" if v["dead_letters"] else ""),
        _kpi("Unmatched claims", v["claims_for_unknown_members"], f"of {v['claims']} claims",
             "warn" if v["claims_for_unknown_members"] else ""),
        _kpi("Files ingested", v["files_ingested"], f"{v['merge_audit_entries']} audit entries"),
        _kpi("Replays ignored", v["replays_ignored"], "duplicate files: no effect", "ok" if v["replays_ignored"] else ""),
    ])
    consent_tone = {"contactable": "ok", "unknown": "warn", "opted_out": "bad"}.get
    cm_rows = "".join(
        f"<tr><td>{_e(c['care_manager'])}</td><td class=r>{c['members']}</td><td class=r>{c['on_worklist']}</td>"
        f"<td class=r>{c['high_risk_on_worklist']}</td><td class=r>{c['open_gaps']}</td>"
        f"<td class=r>{c['outcomes_logged']}</td><td>"
        + ("" if c["care_manager"] == "(unassigned)" else
           f"<a href=\"/v1/tenants/{quote(selected, safe='')}/worklist/{quote(c['care_manager'], safe='')}\">worklist →</a>")
        + "</td></tr>" for c in v["care_managers"])
    hist_rows = "".join(
        f"<tr><td>{_e(h['ingested_at'])}</td><td>{_e(h['filename'] or '(api upload)')}</td>"
        f"<td><span class=tag>{_e(h['kind'])}</span></td><td class=r>{h['records_total']}</td>"
        f"<td class=r>{h['records_new']}</td><td class=r>{h['records_rejected']}</td>"
        f"<td class=r>{h['members_changed']}</td>"
        f"<td class=r title=\"last replay {_e(h['last_replayed_at'] or '–')}\">{h['replays'] or '–'}</td>"
        f"<td><code>{_e(h['sha256'])}</code></td></tr>"
        for h in v["ingest_history"]) or '<tr><td colspan=9 class="empty">No files yet</td></tr>'

    body = f"""<main>
<p class="meta">Tenant <b>{_e(selected)}</b> · last ingest <b>{_e(li.get('filename') or '–')}</b>
at {_e(li.get('ingested_at') or '–')} · a file seen before is counted under <i>Replays ignored</i> and changes
nothing.</p>
<div class="kpis">{kpis}</div>

<div class="grid">
 <div class="card"><h3>Consent</h3>{_bars(v['consent'], v['members'], CONSENT_LABELS, consent_tone)}</div>
 <div class="card"><h3>Data-quality flags (members affected)</h3>{_bars(v['dq_flags'], v['members'], DQ_LABELS, lambda k: 'warn')}</div>
 <div class="card"><h3>Outcomes by type</h3>{_bars(v['outcomes_by_type'], v['outcomes'])}
  <h3 style="margin-top:1rem">Dead letters by reason</h3>{_bars(v['dead_letters_by_reason'], v['dead_letters'], tone=lambda k: 'bad')}</div>
</div>

<h2>Care managers</h2>
<div class="card tbl"><table><tr><th>Care manager</th><th class=r>Members</th><th class=r>On worklist</th>
<th class=r>Risk 4 on worklist</th><th class=r>Open gaps</th><th class=r>Outcomes</th><th></th></tr>{cm_rows}</table></div>

<h2>Ingest history</h2>
<div class="card tbl"><table><tr><th>Ingested at (UTC)</th><th>File</th><th>Kind</th><th class=r>Records</th>
<th class=r>New</th><th class=r>Rejected</th><th class=r>Members changed</th><th class=r>Replays ignored</th>
<th>SHA-256</th></tr>{hist_rows}</table></div>
</main>
<footer>Aggregates only. No member-level data is shown on this page. Auto-refreshes every 30 s.</footer>"""
    return _page(head + body)


def _page(inner: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="30">
<title>Golden records · admin</title><style>{_CSS}</style></head><body>{inner}</body></html>"""
