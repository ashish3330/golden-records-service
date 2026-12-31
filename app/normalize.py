"""Pure normalisation helpers for the Northstar CareOS export.

Every function here is deterministic and side-effect free, so the merge stays
replay-safe and is easy to unit test.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Any

MBR_ID_RE = re.compile(r"^SYN-M-\d{6}$")
MEASURE_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}$")

# outreach_opt_out arrives in at least seven spellings. Anything not listed
# (including blank / null) is "unknown" and is treated as *not* contactable.
_OPT_OUT_TRUE = {"y", "yes", "true", "1", "t"}
_OPT_OUT_FALSE = {"n", "no", "false", "0", "f"}

CONSENT_OPTED_OUT = "opted_out"
CONSENT_OK = "contactable"
CONSENT_UNKNOWN = "unknown"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_of(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def normalize_opt_out(raw: Any) -> str:
    if isinstance(raw, bool):
        return CONSENT_OPTED_OUT if raw else CONSENT_OK
    if raw is None:
        return CONSENT_UNKNOWN
    val = str(raw).strip().lower()
    if val in _OPT_OUT_TRUE:
        return CONSENT_OPTED_OUT
    if val in _OPT_OUT_FALSE:
        return CONSENT_OK
    return CONSENT_UNKNOWN


def normalize_phone(raw: Any) -> str | None:
    """Return '(NPA) NXX-XXXX' for a plausible NANP number, else None."""
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    if digits[0] in "01" or digits[3] in "01" or len(set(digits)) == 1:
        return None
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def parse_ts(raw: Any) -> datetime | None:
    """Parse an ISO timestamp to an aware UTC datetime. Naive values are assumed UTC."""
    if raw in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_date(raw: Any) -> date | None:
    if raw in (None, ""):
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def local_date(raw: Any) -> date | None:
    """Calendar date of a timestamp in its *own* offset ("2026-12-13T20:00-06:00" -> 2026-12-13)."""
    if raw in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(raw).strip()).date()
    except ValueError:
        return None


def iso_utc(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def normalize_gaps(raw: Any) -> list[str] | None:
    """Sorted, de-duplicated, upper-cased measure codes. None if not a list.

    Anything that is not a plausible measure code (numbers, nulls, blanks) is dropped;
    see invalid_gap_entries() for flagging.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    return sorted({g.strip().upper() for g in raw if isinstance(g, str) and MEASURE_RE.match(g.strip().upper())})


def invalid_gap_entries(raw: Any) -> bool:
    return isinstance(raw, list) and any(
        not (isinstance(g, str) and MEASURE_RE.match(g.strip().upper())) for g in raw)


def text(raw: Any) -> str | None:
    """Coerce a free-text field to a trimmed string (or None if blank/missing)."""
    if raw is None or isinstance(raw, (dict, list)):
        return None
    s = str(raw).strip()
    return s or None


def normalize_note(raw: Any) -> str | None:
    return text(raw).lower() if text(raw) else None


def normalize_risk_tier(raw: Any) -> int | None:
    try:
        tier = int(raw)
    except (TypeError, ValueError):
        return None
    return tier if 1 <= tier <= 4 else None
