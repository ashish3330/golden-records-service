from datetime import datetime, timezone

from app.priority import build_worklist

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def g(mbr_id, **over):
    base = {"mbr_id": mbr_id, "first_name": "A", "last_name": "B", "phone": "(585) 555-0123", "risk_tier": 2,
            "open_gaps": ["CBP"], "consent_status": "contactable", "deceased_date": None,
            "last_contact_at": "2026-11-30T00:00:00Z", "dq_flags": []}
    base.update(over)
    return base


def ids(wl):
    return [i["mbr_id"] for i in wl["items"]]


def test_higher_risk_tier_first():
    wl = build_worklist([g("lo", risk_tier=1), g("hi", risk_tier=4)], NOW)
    assert ids(wl) == ["hi", "lo"]


def test_more_open_gaps_breaks_tie_within_tier():
    wl = build_worklist([g("one"), g("two", open_gaps=["CBP", "EED"])], NOW)
    assert ids(wl) == ["two", "one"]


def test_staler_contact_and_never_contacted_rank_higher():
    wl = build_worklist([g("recent", last_contact_at="2026-12-25T00:00:00Z"),
                         g("stale", last_contact_at="2026-09-01T00:00:00Z"),
                         g("never", last_contact_at=None)], NOW)
    assert ids(wl)[-1] == "recent"
    assert set(ids(wl)[:2]) == {"stale", "never"}


def test_exclusions():
    wl = build_worklist([
        g("ok"),
        g("optout", consent_status="opted_out"),
        g("unknown", consent_status="unknown"),
        g("dead", deceased_date="2026-12-01"),
        g("nogaps", open_gaps=[]),
        g("justcalled", last_contact_at="2026-12-30T12:00:00Z"),
    ], NOW)
    assert ids(wl) == ["ok"]
    assert wl["excluded"] == {"opted_out": 1, "consent_unknown": 1, "deceased": 1, "no_open_gaps": 1,
                              "recently_contacted": 1}


def test_no_phone_sorts_last_even_if_high_priority():
    wl = build_worklist([g("nophone", phone=None, risk_tier=4, open_gaps=["CBP", "EED"]), g("phone", risk_tier=1)], NOW)
    assert ids(wl) == ["phone", "nophone"]
    assert "no_valid_phone" in wl["items"][1]["reasons"]


def test_deterministic_tiebreak_by_member_id():
    wl = build_worklist([g("SYN-M-000002"), g("SYN-M-000001")], NOW)
    assert ids(wl) == ["SYN-M-000001", "SYN-M-000002"]
    assert [i["rank"] for i in wl["items"]] == [1, 2]
