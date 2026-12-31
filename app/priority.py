"""Care-manager worklist prioritisation (pure functions).

Eligibility (all must hold):
  * consent_status == "contactable" (opted-out AND unknown/blank are excluded)
  * no deceased_date
  * at least one open CBP/EED gap
  * not contacted within COOLDOWN_DAYS (avoid re-dialling someone today)

Score (higher = call first):
  risk_tier * 100        risk dominates; tier 4 is assumed to be highest risk
  + open_gaps * 40       a member with both CBP and EED closes two measures in one call
  + staleness (0..60)    days since last contact, capped at 60; never contacted = 60

Members with no valid phone stay on the list (the CM may have another channel)
but sort after every dialable member and carry a reason flag.
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import normalize as n

COOLDOWN_DAYS = 2
STALENESS_CAP = 60


def eligibility(golden: dict, now: datetime) -> tuple[bool, str | None]:
    if golden.get("deceased_date"):
        return False, "deceased"
    status = golden.get("consent_status")
    if status == n.CONSENT_OPTED_OUT:
        return False, "opted_out"
    if status != n.CONSENT_OK:
        return False, "consent_unknown"
    if not golden.get("open_gaps"):
        return False, "no_open_gaps"
    last = n.parse_ts(golden.get("last_contact_at"))
    if last and (now - last).total_seconds() < COOLDOWN_DAYS * 86400:
        return False, "recently_contacted"
    return True, None


def score(golden: dict, now: datetime) -> dict:
    tier = golden.get("risk_tier") or 1
    gaps = len(golden.get("open_gaps") or [])
    last = n.parse_ts(golden.get("last_contact_at"))
    days = STALENESS_CAP if last is None else max(0, min(STALENESS_CAP, (now - last).days))
    reasons = [f"risk_tier_{tier}", f"{gaps}_open_gap{'s' if gaps != 1 else ''}"]
    reasons.append("never_contacted" if last is None else f"{max(0, (now - last).days)}_days_since_contact")
    if not golden.get("phone"):
        reasons.append("no_valid_phone")
    if golden.get("risk_tier") is None:
        reasons.append("risk_tier_missing_defaulted_to_1")
    return {"score": tier * 100 + gaps * 40 + days, "reasons": reasons}


def build_worklist(members: list[dict], now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    items, excluded = [], {}
    for g in members:
        ok, why = eligibility(g, now)
        if not ok:
            excluded[why] = excluded.get(why, 0) + 1
            continue
        s = score(g, now)
        items.append({
            "mbr_id": g["mbr_id"],
            "name": f"{g.get('first_name') or ''} {g.get('last_name') or ''}".strip(),
            "phone": g.get("phone"),
            "preferred_language": g.get("preferred_language"),
            "risk_tier": g.get("risk_tier"),
            "open_gaps": g["open_gaps"],
            "last_contact_at": g.get("last_contact_at"),
            "last_contact_outcome": g.get("last_contact_outcome"),
            "priority_score": s["score"],
            "reasons": s["reasons"],
            "dq_flags": g.get("dq_flags", []),
        })
    items.sort(key=lambda i: (i["phone"] is None, -i["priority_score"], i["mbr_id"]))
    for rank, item in enumerate(items, 1):
        item["rank"] = rank
    return {"as_of": n.iso_utc(now), "count": len(items), "items": items, "excluded": excluded}
