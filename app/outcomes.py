"""POST /outcomes persistence with idempotency keys."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from . import normalize as n
from .merge import rebuild_member

log = logging.getLogger("golden.outcomes")

ALLOWED_OUTCOMES = {"reached", "voicemail", "no_answer", "wrong_number", "declined", "scheduled", "opted_out"}


class OutcomeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def record_outcome(db, tenant: str, idem_key: str, body: dict) -> tuple[int, dict]:
    """Returns (http_status, response). Same key + same body replays the first response."""
    if not idem_key or len(idem_key) > 200:
        raise OutcomeError(400, "Idempotency-Key header is required (max 200 chars)")
    raw_id = body.get("mbr_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise OutcomeError(422, "mbr_id is required (string)")
    mbr_id = raw_id.strip()
    outcome = str(body.get("outcome") or "").strip().lower()
    if outcome not in ALLOWED_OUTCOMES:
        raise OutcomeError(422, f"outcome must be one of {sorted(ALLOWED_OUTCOMES)}")
    for field, max_len in (("care_manager", 200), ("notes", 2000)):
        v = body.get(field)
        if v is not None and (not isinstance(v, str) or len(v) > max_len):
            raise OutcomeError(422, f"{field} must be a string of at most {max_len} characters")
    now = datetime.now(timezone.utc)
    raw_ts = body.get("contacted_at")
    if raw_ts is not None and not isinstance(raw_ts, str):
        raise OutcomeError(422, "contacted_at must be an ISO-8601 timestamp")
    contacted = n.parse_ts(raw_ts) if raw_ts else now
    if contacted is None:
        raise OutcomeError(422, "contacted_at must be an ISO-8601 timestamp")
    if (contacted - now).total_seconds() > 300:
        raise OutcomeError(422, "contacted_at is in the future")
    canonical = {"mbr_id": mbr_id, "outcome": outcome, "contacted_at": n.iso_utc(contacted),
                 "care_manager": body.get("care_manager"), "notes": body.get("notes")}
    # If the client omitted contacted_at, a retry would get a different "now";
    # hash the request *as sent* so that retry still matches.
    req_hash = n.sha256_of({k: body.get(k) for k in ("mbr_id", "outcome", "contacted_at", "care_manager", "notes")})

    with db.transaction() as conn:
        prior = conn.execute(
            "SELECT * FROM outcomes WHERE tenant_id=? AND idempotency_key=?", (tenant, idem_key)).fetchone()
        if prior:
            if prior["request_hash"] != req_hash:
                raise OutcomeError(409, "Idempotency-Key was already used with a different request body")
            return 200, {**_row_to_response(prior), "idempotent_replay": True}
        if not conn.execute("SELECT 1 FROM members WHERE tenant_id=? AND mbr_id=?", (tenant, mbr_id)).fetchone():
            raise OutcomeError(404, f"member {mbr_id!r} not found")
        outcome_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO outcomes (tenant_id, outcome_id, idempotency_key, request_hash, mbr_id, outcome,"
            " contacted_at, care_manager, notes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tenant, outcome_id, idem_key, req_hash, mbr_id, outcome, canonical["contacted_at"],
             canonical["care_manager"], canonical["notes"], n.iso_utc(now)),
        )
        rebuild_member(conn, tenant, mbr_id, f"outcome:{outcome_id}")
        row = conn.execute("SELECT * FROM outcomes WHERE tenant_id=? AND outcome_id=?", (tenant, outcome_id)).fetchone()
    log.info("outcome_recorded", extra={"tenant": tenant, "mbr_id": mbr_id, "outcome": outcome, "outcome_id": outcome_id})
    return 201, {**_row_to_response(row), "idempotent_replay": False}


def _row_to_response(row) -> dict:
    return {k: row[k] for k in ("outcome_id", "mbr_id", "outcome", "contacted_at", "care_manager", "notes", "created_at")}

