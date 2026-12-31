"""Golden-record merge.

Design: we never mutate a golden record in place. Every input (member snapshot
record, claim, outcome) is stored once, keyed by its content, and the golden
record is recomputed as a pure function `fold(observations, claims, outcomes)`.

That gives us both guarantees the brief asks for, by construction:
  * Replay-safe: re-ingesting a file inserts nothing new, so the fold is unchanged.
  * Order-independent: the fold sorts by event time (with a deterministic
    tie-break), so it never depends on arrival order.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from . import adapters
from . import normalize as n

log = logging.getLogger("golden.merge")

KNOWN_MEASURES = ("CBP", "EED")
CLOSES_GAP = "closes_gap"
OPT_OUT_OUTCOMES = {"opted_out"}


# --------------------------------------------------------------------------- #
# Fold
# --------------------------------------------------------------------------- #
def event_ts(as_of: str) -> str:
    """One timeline for every schema: v1 as_of is a date (= end of that day), v2 is an exact UTC timestamp."""
    return as_of if "T" in as_of else as_of + "T23:59:59Z"


def _obs_sort_key(obs: dict) -> tuple:
    # Event time first; content hash breaks exact ties deterministically.
    return (event_ts(obs["as_of"]), obs["record_hash"])


def fold(observations: Iterable[dict], claims: Iterable[dict], outcomes: Iterable[dict]) -> dict | None:
    """Build one golden member record.

    observations: dicts with keys as_of (YYYY-MM-DD), record_hash, record (raw dict)
    claims:       dicts with code, service_date, note
    outcomes:     dicts with outcome_id, outcome, contacted_at (ISO UTC)
    """
    obs = sorted(observations, key=_obs_sort_key)
    if not obs:
        return None
    claims = list(claims)
    outcomes = list(outcomes)
    latest = obs[-1]
    rec = latest["record"]
    newest_first = list(reversed(obs))
    dq: set[str] = set()

    # Same member, different names across records/schemas: keep newest, but flag for review (identity risk).
    names = {(str(o["record"].get("first_name") or "").strip().lower(), str(o["record"].get("last_name") or "").strip().lower())
             for o in obs}
    if len(names) > 1:
        dq.add("name_changed_across_sources")

    # Same-day conflicting snapshots: deterministic winner, but flag it.
    if len(obs) > 1 and obs[-2]["as_of"] == latest["as_of"]:
        dq.add("conflicting_records_same_snapshot")

    # Plain last-writer-wins fields from the newest snapshot.
    golden: dict[str, Any] = {
        "mbr_id": rec["mbr_id"],
        "first_name": n.text(rec.get("first_name")),
        "last_name": n.text(rec.get("last_name")),
        "sex": n.text(rec.get("sex")),
        "birth_year": rec.get("birth_year") if isinstance(rec.get("birth_year"), int) else None,
        "preferred_language": n.text(rec.get("preferred_language")),
        "care_manager": n.text(rec.get("care_manager")),
        "risk_tier": n.normalize_risk_tier(rec.get("risk_tier")),
        "snapshot_as_of": latest["as_of"][:10],
    }
    if golden["risk_tier"] is None:
        dq.add("invalid_risk_tier")
    if golden["care_manager"] is None:
        dq.add("missing_care_manager")
    if rec.get("_dropped_gap_entries"):
        dq.add("invalid_gap_codes_dropped")

    # Phone: newest *valid* value wins; a garbled phone never erases a good one.
    golden["phone"] = None
    for o in newest_first:
        p = n.normalize_phone(o["record"].get("phone"))
        if p:
            golden["phone"] = p
            break
    if n.normalize_phone(rec.get("phone")) is None:
        dq.add("invalid_phone_in_latest_snapshot")
        golden["phone_raw_latest"] = rec.get("phone")
    if golden["phone"] is None:
        dq.add("no_valid_phone")

    # Consent: newest *known* signal wins (snapshots + opt-out outcomes).
    consent_events: list[tuple[str, int, str, str]] = []  # (time, rank, status, source)
    for o in obs:
        status = n.normalize_opt_out(o["record"].get("outreach_opt_out"))
        if status != n.CONSENT_UNKNOWN:
            consent_events.append((event_ts(o["as_of"]), 0, status, "snapshot:" + o["as_of"]))
    for oc in outcomes:
        if oc["outcome"] in OPT_OUT_OUTCOMES:
            consent_events.append((oc["contacted_at"], 1, n.CONSENT_OPTED_OUT, "outcome:" + oc["outcome_id"]))
    our_opt_outs = [e for e in consent_events if e[1] == 1]
    if our_opt_outs:
        # The member told *us* to stop. Vendor snapshots lag behind our calls, so a later "N" from the
        # vendor must not re-enable contact. Only an explicit re-consent process (not built) could.
        _, _, golden["consent_status"], golden["consent_source"] = max(our_opt_outs)
    elif consent_events:
        _, _, golden["consent_status"], golden["consent_source"] = max(consent_events)
    else:
        golden["consent_status"], golden["consent_source"] = n.CONSENT_UNKNOWN, None
    if n.normalize_opt_out(rec.get("outreach_opt_out")) == n.CONSENT_UNKNOWN:
        dq.add("unknown_opt_out_value")
    golden["opt_out_raw_latest"] = rec.get("outreach_opt_out")

    # Deceased: sticky. Any reported date suppresses contact forever.
    deceased = sorted(d for o in obs if (d := n.parse_date(o["record"].get("deceased_date"))))
    golden["deceased_date"] = deceased[-1].isoformat() if deceased else None
    raw_dd = [o["record"].get("deceased_date") for o in obs if o["record"].get("deceased_date")]
    if raw_dd and not deceased:
        dq.add("unparseable_deceased_date")

    # Last contact: newest trustworthy timestamp across snapshots and outcomes.
    contacts: list[tuple[str, int, str | None, str]] = []
    for o in obs:
        r = o["record"]
        ts = n.parse_ts(r.get("last_contact_at"))
        if r.get("last_contact_at") and ts is None:
            dq.add("unparseable_last_contact_at")
            continue
        if ts is None:
            continue
        after = (ts > n.parse_ts(o["as_of"])) if "T" in o["as_of"] else \
            (n.local_date(r.get("last_contact_at")) > n.parse_date(o["as_of"]))
        if after:
            # A contact dated after the export was taken cannot be real; quarantine it.
            # Compared on the contact's own local date, so 20:00 Central on the snapshot day is fine.
            dq.add("last_contact_after_snapshot")
            golden["last_contact_rejected"] = n.iso_utc(ts)
            continue
        contacts.append((n.iso_utc(ts), 0, r.get("last_contact_outcome"), "snapshot:" + o["as_of"]))
    for oc in outcomes:
        contacts.append((oc["contacted_at"], 1, oc["outcome"], "outcome:" + oc["outcome_id"]))
    if contacts:
        ts, _, outcome, source = max(contacts, key=lambda c: (c[0], c[1], c[3]))
        golden.update(last_contact_at=ts, last_contact_outcome=outcome, last_contact_source=source)
    else:
        golden.update(last_contact_at=None, last_contact_outcome=None, last_contact_source=None)
    if golden["last_contact_outcome"] == "wrong_number":
        dq.add("last_outcome_wrong_number")

    # Gaps: per-measure last-writer-wins on event date.
    # A snapshot asserts open/closed as of its snapshot_date; a closing claim
    # asserts closed as of its service_date. On the same day the claim wins
    # (rank 1), because the snapshot may have been cut before it posted.
    measures = set(KNOWN_MEASURES)
    gap_lists = []
    for o in obs:
        g = n.normalize_gaps(o["record"].get("open_gaps"))
        gap_lists.append((o, g or []))
        measures.update(g or [])
        measures.update(o["record"].get("_closed_gaps") or [])
    gaps: dict[str, dict] = {}
    for m in sorted(measures):
        # (event time, rank, status, source, display date). A claim counts at the end of its service day,
        # so on the same day it beats a v1 snapshot (rank) and any earlier-in-the-day v2 update.
        events = [(event_ts(o["as_of"]), 0,
                   "open" if m in g else ("closed" if m in (o["record"].get("_closed_gaps") or []) else "not_open"),
                   "snapshot:" + o["as_of"][:10], o["as_of"][:10]) for o, g in gap_lists]
        events += [
            (event_ts(c["service_date"]), 1, "closed", f"claim:{c['code']}:{c['service_date']}", c["service_date"])
            for c in claims
            if c["code"] == m and n.normalize_note(c.get("note")) == CLOSES_GAP
        ]
        _, _, status, source, as_of = max(events)
        if status != "not_open" or any(e[2] == "open" for e in events):
            gaps[m] = {"status": "closed" if status == "not_open" else status, "as_of": as_of, "source": source}
    golden["gaps"] = gaps
    golden["open_gaps"] = sorted(m for m, g in gaps.items() if g["status"] == "open")
    golden["closed_gaps"] = sorted(m for m, g in gaps.items() if g["status"] == "closed")

    golden["contactable"] = golden["consent_status"] == n.CONSENT_OK and golden["deceased_date"] is None
    golden["dq_flags"] = sorted(dq)
    golden["source_counts"] = {"snapshots": len(obs), "claims": len(claims), "outcomes": len(outcomes)}
    return golden


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_member(rec: Any) -> str | None:
    if not isinstance(rec, dict):
        return "record_not_object"
    if not isinstance(rec.get("mbr_id"), str) or not n.MBR_ID_RE.match(rec["mbr_id"].strip()):
        return "invalid_mbr_id"
    if n.normalize_gaps(rec.get("open_gaps")) is None:
        return "open_gaps_not_list"
    return None


def validate_claim(rec: Any) -> str | None:
    if not isinstance(rec, dict):
        return "record_not_object"
    if not isinstance(rec.get("mbr_id"), str) or not n.MBR_ID_RE.match(rec["mbr_id"].strip()):
        return "invalid_mbr_id"
    if not rec.get("code"):
        return "missing_code"
    if n.parse_date(rec.get("service_date")) is None:
        return "invalid_service_date"
    return None


def detect_kind(payload: Any) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return None
    if "snapshot_date" in payload:
        return "members"
    rows = [r for r in payload["data"] if isinstance(r, dict)]
    if rows and all("service_date" in r for r in rows):
        return "claims"
    if not rows and "page" not in payload:
        return "claims"
    return None


# --------------------------------------------------------------------------- #
# Persistence-side merge
# --------------------------------------------------------------------------- #
def _now() -> str:
    return n.iso_utc(datetime.now(timezone.utc))


def load_inputs(conn: sqlite3.Connection, tenant: str, mbr_id: str) -> tuple[list, list, list]:
    obs = [
        {"as_of": r["as_of"], "record_hash": r["record_hash"], "record": json.loads(r["record_json"])}
        for r in conn.execute(
            "SELECT as_of, record_hash, record_json FROM member_observations WHERE tenant_id=? AND mbr_id=?",
            (tenant, mbr_id),
        )
    ]
    claims = [dict(r) for r in conn.execute(
        "SELECT code, service_date, note FROM claims WHERE tenant_id=? AND mbr_id=?", (tenant, mbr_id))]
    outcomes = [dict(r) for r in conn.execute(
        "SELECT outcome_id, outcome, contacted_at FROM outcomes WHERE tenant_id=? AND mbr_id=?", (tenant, mbr_id))]
    return obs, claims, outcomes


_AUDITED_FIELDS = (
    "care_manager", "risk_tier", "phone", "consent_status", "deceased_date",
    "last_contact_at", "last_contact_outcome", "open_gaps", "closed_gaps", "dq_flags",
)


def rebuild_member(conn: sqlite3.Connection, tenant: str, mbr_id: str, cause: str) -> bool:
    """Recompute and store one golden record. Returns True if it changed."""
    golden = fold(*load_inputs(conn, tenant, mbr_id))
    if golden is None:
        return False  # e.g. claims for a member we have not seen yet
    row = conn.execute("SELECT golden_json FROM members WHERE tenant_id=? AND mbr_id=?", (tenant, mbr_id)).fetchone()
    old = json.loads(row["golden_json"]) if row else {}
    if old == golden:
        return False
    now = _now()
    for field in _AUDITED_FIELDS:
        if old.get(field) != golden.get(field):
            conn.execute(
                "INSERT INTO merge_audit (tenant_id, mbr_id, field, old_value, new_value, cause, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (tenant, mbr_id, field, json.dumps(old.get(field)) if row else None,
                 json.dumps(golden.get(field)), cause, now),
            )
    conn.execute(
        "INSERT INTO members (tenant_id, mbr_id, care_manager, golden_json, updated_at) VALUES (?,?,?,?,?)"
        " ON CONFLICT (tenant_id, mbr_id) DO UPDATE SET care_manager=excluded.care_manager,"
        " golden_json=excluded.golden_json, updated_at=excluded.updated_at",
        (tenant, mbr_id, golden["care_manager"], n.canonical_json(golden), now),
    )
    return True


def _dead_letter(conn, tenant, kind, reason, record, source_file) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO dead_letters (tenant_id, record_hash, kind, reason, record_json, source_file, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (tenant, n.sha256_of(record), kind, reason, n.canonical_json(record), source_file, _now()),
    )


def _store_member(conn, tenant: str, as_of: str, rec: dict, filename, now: str) -> bool:
    """Store one internal-shape member record once (keyed by content + event time). True if it was new.

    Shared by every schema adapter, so v1 hashing is unchanged and replays of either version are no-ops.
    """
    # Canonicalise before hashing so ["EED","CBP"] == ["CBP","EED"] on replay.
    # Strings are trimmed too, so "Dube N. " == "Dube N.".
    rec = {k: (v.strip() if isinstance(v, str) else v) for k, v in rec.items()}
    raw_gaps = rec.get("open_gaps")
    rec["open_gaps"] = n.normalize_gaps(raw_gaps)
    if n.invalid_gap_entries(raw_gaps):
        rec["_dropped_gap_entries"] = sorted(repr(g) for g in raw_gaps if n.normalize_gaps([g]) == [])
    cur = conn.execute(
        "INSERT OR IGNORE INTO member_observations"
        " (tenant_id, mbr_id, record_hash, as_of, record_json, source_file, first_seen_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (tenant, rec["mbr_id"], n.sha256_of({"as_of": as_of, **rec}), as_of, n.canonical_json(rec), filename, now),
    )
    return bool(cur.rowcount)


class IngestError(ValueError):
    pass


def ingest_payload(db, tenant: str, payload: Any, filename: str | None = None) -> dict:
    """Ingest one export file. Safe to call any number of times with the same file."""
    if adapters.is_v2_page(payload):
        if not adapters.v2_enabled():
            raise IngestError("member export v2 ingestion is disabled (INGEST_V2_ENABLED=false)")
        kind = "members_v2"
    else:
        kind = detect_kind(payload)
    if kind is None:
        raise IngestError("unrecognised export: expected a members page (v1 or v2) or a claims feed")
    file_hash = n.sha256_of(payload)
    rows = payload["data"]

    with db.transaction() as conn:
        seen = conn.execute(
            "SELECT * FROM ingest_files WHERE tenant_id=? AND sha256=?", (tenant, file_hash)).fetchone()
        if seen:
            # Bookkeeping only: golden records, claims and audit are untouched.
            conn.execute("UPDATE ingest_files SET replays = replays + 1, last_replayed_at = ? WHERE tenant_id=? AND sha256=?",
                         (_now(), tenant, file_hash))
            log.info("ingest_duplicate_file", extra={"tenant": tenant, "file": filename, "sha256": file_hash})
            return {"status": "duplicate", "kind": kind, "sha256": file_hash, "records_total": len(rows),
                    "records_new": 0, "records_rejected": 0, "members_changed": 0}

        touched: set[str] = set()
        new = rejected = 0
        now = _now()
        if kind == "members_v2":
            for rec in rows:
                reason = adapters.validate_v2(rec)
                if reason:
                    rejected += 1
                    _dead_letter(conn, tenant, kind, reason, rec, filename)
                    continue
                as_of, internal = adapters.v2_to_internal(rec)
                if _store_member(conn, tenant, as_of, internal, filename, now):
                    new += 1
                    touched.add(internal["mbr_id"])
        elif kind == "members":
            snap = n.parse_date(payload.get("snapshot_date"))
            if snap is None:
                raise IngestError("members page has no valid snapshot_date")
            for rec in rows:
                reason = validate_member(rec)
                if reason:
                    rejected += 1
                    _dead_letter(conn, tenant, kind, reason, rec, filename)
                    continue
                if _store_member(conn, tenant, snap.isoformat(), rec, filename, now):
                    new += 1
                    touched.add(rec["mbr_id"].strip())
        else:
            for rec in rows:
                reason = validate_claim(rec)
                if reason:
                    rejected += 1
                    _dead_letter(conn, tenant, kind, reason, rec, filename)
                    continue
                mbr = rec["mbr_id"].strip()
                code = str(rec["code"]).strip().upper()
                sd = n.parse_date(rec["service_date"]).isoformat()
                note = n.normalize_note(rec.get("note"))
                key = n.sha256_of([mbr, code, sd, note])
                cur = conn.execute(
                    "INSERT OR IGNORE INTO claims (tenant_id, claim_key, mbr_id, code, service_date, received_date,"
                    " note, source_file, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (tenant, key, mbr, code, sd, n.text(rec.get("received_date")), note, filename, now),
                )
                if cur.rowcount:
                    new += 1
                    touched.add(mbr)

        changed = sum(rebuild_member(conn, tenant, m, f"ingest:{kind}:{filename or file_hash[:12]}")
                      for m in sorted(touched))
        conn.execute(
            "INSERT INTO ingest_files (tenant_id, sha256, filename, kind, records_total, records_new,"
            " records_rejected, members_changed, ingested_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (tenant, file_hash, filename, kind, len(rows), new, rejected, changed, now),
        )
    result = {"status": "ingested", "kind": kind, "sha256": file_hash, "records_total": len(rows),
              "records_new": new, "records_rejected": rejected, "members_changed": changed}
    log.info("ingest_file", extra={"tenant": tenant, "file": filename, **result})
    return result
