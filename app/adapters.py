"""Versioned source adapters.

Every source schema is mapped onto ONE internal record shape (the v1 field names), so the merge, the golden
record and the public API never see vendor schema changes. Adding a v3 means adding an adapter here.

v1  page: {"snapshot_date": "YYYY-MM-DD", "data": [ {mbr_id, first_name, ...} ]}
    event time = page snapshot_date (end of day)
v2  page: {"schema_version": "2", "data": [ {member_id, name{given,family}, ...} ]}
    event time = per-record source_updated_at (ISO-8601 UTC)
"""
from __future__ import annotations

import os
from typing import Any

from . import normalize as n

SCHEMA_V2 = "2"

# v2 renamed some outcome values; map them onto the v1 / API vocabulary.
V2_OUTCOME_ALIASES = {"left_voicemail": "voicemail", "no_response": "no_answer", "contacted": "reached"}
V2_CONSENT = {"granted": "N", "revoked": "Y"}  # onto v1 outreach_opt_out semantics; anything else -> unknown


def v2_enabled() -> bool:
    """Feature flag: INGEST_V2_ENABLED=false rejects v2 files (rollback lever). Read per call so it can flip live."""
    return os.getenv("INGEST_V2_ENABLED", "true").lower() != "false"


def is_v2_page(payload: Any) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return False
    if str(payload.get("schema_version")) == SCHEMA_V2:
        return True
    rows = [r for r in payload["data"] if isinstance(r, dict)]
    return bool(rows) and "snapshot_date" not in payload and all("member_id" in r for r in rows)


def _obj(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def validate_v2(rec: Any) -> str | None:
    if not isinstance(rec, dict):
        return "record_not_object"
    if not isinstance(rec.get("member_id"), str) or not n.MBR_ID_RE.match(rec["member_id"].strip()):
        return "invalid_member_id"
    if n.parse_ts(rec.get("source_updated_at")) is None:
        return "missing_or_invalid_source_updated_at"  # without an event time we cannot order it safely
    gaps = rec.get("gaps")
    if gaps is not None and (not isinstance(gaps, list) or not all(isinstance(g, dict) for g in gaps)):
        return "gaps_not_list_of_objects"
    return None


def v2_to_internal(rec: dict) -> tuple[str, dict]:
    """Map one validated v2 record -> (event_time ISO UTC, internal v1-shaped record)."""
    name, contact, risk = _obj(rec.get("name")), _obj(rec.get("contact")), _obj(rec.get("risk"))
    touch, consent = _obj(rec.get("last_touch")), _obj(rec.get("consent"))
    gaps = rec.get("gaps") or []
    status = {}
    for g in gaps:
        m = n.text(g.get("measure"))
        if m:
            status[m.upper()] = (n.text(g.get("status")) or "").lower()
    outcome = n.text(touch.get("outcome"))
    outcome = V2_OUTCOME_ALIASES.get(outcome.lower(), outcome.lower()) if outcome else None
    internal = {
        "mbr_id": rec["member_id"].strip(),
        "first_name": name.get("given"),
        "last_name": name.get("family"),
        "sex": rec.get("gender"),
        "birth_year": rec.get("birth_year"),
        "preferred_language": rec.get("language"),
        "phone": contact.get("phone"),
        "care_manager": rec.get("assigned_cm"),
        "risk_tier": risk.get("tier"),
        # Only status "open" counts as open (schema_v2_changes.md).
        "open_gaps": sorted(m for m, s in status.items() if s == "open"),
        "last_contact_at": touch.get("at"),
        "last_contact_outcome": outcome,
        "outreach_opt_out": V2_CONSENT.get((n.text(consent.get("outreach")) or "").lower()),
        "deceased_date": rec.get("deceased_on"),
        # Internal-only metadata (underscore prefix): provenance + explicit closures.
        "_schema": SCHEMA_V2,
        "_closed_gaps": sorted(m for m, s in status.items() if s == "closed"),
    }
    return n.iso_utc(n.parse_ts(rec["source_updated_at"])), internal
