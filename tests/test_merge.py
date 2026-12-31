import itertools
import json

import pytest

from app import normalize as n
from app.merge import ingest_payload
from conftest import claims, load, member, page

T = "t1"
FILES = ["members_page_1.json", "members_page_2.json", "members_page_3.json", "recent_claims.json"]


def golden_snapshot(db, tenant=T):
    rows = db.connect().execute("SELECT mbr_id, golden_json FROM members WHERE tenant_id=? ORDER BY mbr_id", (tenant,))
    return {r["mbr_id"]: json.loads(r["golden_json"]) for r in rows}


def golden(db, mbr_id, tenant=T):
    return golden_snapshot(db, tenant)[mbr_id]


# --------------------------------------------------------------------------- #
# Idempotency
# --------------------------------------------------------------------------- #
def test_replaying_every_file_changes_nothing(db):
    for f in FILES:
        ingest_payload(db, T, load(f), f)
    before = golden_snapshot(db)
    audit_before = db.connect().execute("SELECT COUNT(*) FROM merge_audit").fetchone()[0]
    for f in FILES:
        r = ingest_payload(db, T, load(f), f)
        assert r["status"] == "duplicate" and r["members_changed"] == 0
    assert golden_snapshot(db) == before
    assert db.connect().execute("SELECT COUNT(*) FROM merge_audit").fetchone()[0] == audit_before
    assert len(before) == 112


def test_reformatted_or_overlapping_file_is_deduped_per_record(db):
    p1 = load("members_page_1.json")
    ingest_payload(db, T, p1, "p1")
    before = golden_snapshot(db)
    # Same records, different envelope (e.g. re-pulled page with new metadata) and shuffled order.
    p1b = {**p1, "next_page": None, "data": list(reversed(p1["data"]))}
    r = ingest_payload(db, T, p1b, "p1-again")
    assert r["status"] == "ingested" and r["records_new"] == 0 and r["members_changed"] == 0
    assert golden_snapshot(db) == before


def test_replaying_claims_does_not_double_count(db):
    ingest_payload(db, T, load("recent_claims.json"))
    ingest_payload(db, T, {"data": load("recent_claims.json")["data"] + []}, "dup-envelope")
    assert db.connect().execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 8


# --------------------------------------------------------------------------- #
# Order independence / event time
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("order", list(itertools.permutations(FILES))[::5])
def test_arrival_order_does_not_change_result(tmp_path, order):
    from app.db import Database
    ref = Database(str(tmp_path / "ref.db"))
    for f in FILES:
        ingest_payload(ref, T, load(f), f)
    other = Database(str(tmp_path / "other.db"))
    for f in order:
        ingest_payload(other, T, load(f), f)
    assert golden_snapshot(other) == golden_snapshot(ref)


def test_older_snapshot_arriving_late_does_not_overwrite_newer(db):
    new = page("2026-12-13", member(care_manager="Dube N.", risk_tier=4, open_gaps=["CBP"]))
    old = page("2026-11-01", member(care_manager="Alvarez R.", risk_tier=1, open_gaps=["CBP", "EED"]))
    ingest_payload(db, T, new)
    ingest_payload(db, T, old)
    g = golden(db, "SYN-M-000001")
    assert g["care_manager"] == "Dube N." and g["risk_tier"] == 4
    assert g["open_gaps"] == ["CBP"] and g["closed_gaps"] == ["EED"]
    assert g["snapshot_as_of"] == "2026-12-13"


def test_claim_after_snapshot_closes_gap_regardless_of_arrival(db):
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": "CBP", "service_date": "2026-12-14",
                                  "note": "closes_gap"}))
    ingest_payload(db, T, page("2026-12-13", member()))
    g = golden(db, "SYN-M-000001")
    assert g["open_gaps"] == ["EED"]
    assert g["gaps"]["CBP"]["source"].startswith("claim:")


def test_claim_older_than_snapshot_does_not_reclose_reopened_gap(db):
    ingest_payload(db, T, page("2026-12-13", member(open_gaps=["CBP"])))
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": "CBP", "service_date": "2026-12-01",
                                  "note": "closes_gap"}))
    assert golden(db, "SYN-M-000001")["open_gaps"] == ["CBP"]


def test_same_day_claim_beats_snapshot(db):
    ingest_payload(db, T, page("2026-12-13", member(open_gaps=["EED"])))
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": "EED", "service_date": "2026-12-13",
                                  "note": "closes_gap"}))
    assert golden(db, "SYN-M-000001")["open_gaps"] == []


def test_informational_claims_do_not_touch_gaps(db):
    ingest_payload(db, T, page("2026-12-13", member()))
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": "CBP", "service_date": "2026-12-20",
                                  "note": "informational"}))
    assert golden(db, "SYN-M-000001")["open_gaps"] == ["CBP", "EED"]


def test_real_feed_closes_the_four_gap_claims(db):
    for f in FILES:
        ingest_payload(db, T, load(f), f)
    assert "CBP" not in golden(db, "SYN-M-355615")["open_gaps"]
    assert "CBP" not in golden(db, "SYN-M-041721")["open_gaps"]
    assert "EED" not in golden(db, "SYN-M-230312")["open_gaps"]
    assert "EED" not in golden(db, "SYN-M-799295")["open_gaps"]


def test_gap_order_in_source_is_irrelevant(db):
    ingest_payload(db, T, page("2026-12-13", member(open_gaps=["EED", "CBP"])))
    r = ingest_payload(db, T, page("2026-12-13", member(open_gaps=["CBP", "EED"]), page_no=2))
    g = golden(db, "SYN-M-000001")
    assert g["open_gaps"] == ["CBP", "EED"]
    assert r["records_new"] == 0 and r["members_changed"] == 0
    assert "conflicting_records_same_snapshot" not in g["dq_flags"]


# --------------------------------------------------------------------------- #
# Consent / deceased / data quality
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,expected", [
    ("Y", "opted_out"), ("TRUE", "opted_out"), ("1", "opted_out"), (True, "opted_out"),
    ("N", "contactable"), ("no", "contactable"), ("0", "contactable"), (False, "contactable"),
    ("", "unknown"), (None, "unknown"), ("maybe", "unknown"),
])
def test_opt_out_spellings(raw, expected):
    assert n.normalize_opt_out(raw) == expected


def test_blank_opt_out_never_overrides_a_known_opt_out(db):
    ingest_payload(db, T, page("2026-11-01", member(outreach_opt_out="Y")))
    ingest_payload(db, T, page("2026-12-13", member(outreach_opt_out="")))
    g = golden(db, "SYN-M-000001")
    assert g["consent_status"] == "opted_out" and g["contactable"] is False
    assert "unknown_opt_out_value" in g["dq_flags"]


def test_newer_explicit_opt_in_wins(db):
    ingest_payload(db, T, page("2026-11-01", member(outreach_opt_out="Y")))
    ingest_payload(db, T, page("2026-12-13", member(outreach_opt_out="N")))
    assert golden(db, "SYN-M-000001")["consent_status"] == "contactable"


def test_deceased_is_sticky(db):
    ingest_payload(db, T, page("2026-11-01", member(deceased_date="2026-10-30")))
    ingest_payload(db, T, page("2026-12-13", member(deceased_date=None)))
    g = golden(db, "SYN-M-000001")
    assert g["deceased_date"] == "2026-10-30" and g["contactable"] is False


@pytest.mark.parametrize("raw", ["(585) 555-01", "000-000-0000", "", "5550100", "N/A", None])
def test_bad_phones_are_nulled(raw):
    assert n.normalize_phone(raw) is None


def test_bad_phone_does_not_erase_good_phone(db):
    ingest_payload(db, T, page("2026-11-01", member(phone="(585) 555-0199")))
    ingest_payload(db, T, page("2026-12-13", member(phone="N/A")))
    g = golden(db, "SYN-M-000001")
    assert g["phone"] == "(585) 555-0199"
    assert "invalid_phone_in_latest_snapshot" in g["dq_flags"]


def test_timezones_normalised_to_utc():
    assert n.iso_utc(n.parse_ts("2026-10-15T17:58:00-06:00")) == "2026-10-15T23:58:00Z"


def test_contact_after_snapshot_is_quarantined(db):
    ingest_payload(db, T, page("2026-12-13", member(last_contact_at="2026-12-20T06:00:00Z",
                                                    last_contact_outcome="reached")))
    g = golden(db, "SYN-M-000001")
    assert g["last_contact_at"] is None
    assert g["last_contact_rejected"] == "2026-12-20T06:00:00Z"
    assert "last_contact_after_snapshot" in g["dq_flags"]


def test_invalid_records_go_to_dead_letter_idempotently(db):
    bad = page("2026-12-13", member(), member(mbr_id="BAD-1"), member(mbr_id="SYN-M-000002", open_gaps="CBP"))
    r = ingest_payload(db, T, bad, "bad.json")
    assert r["records_rejected"] == 2 and r["records_new"] == 1
    ingest_payload(db, T, {**bad, "page": 9}, "bad-again.json")
    reasons = sorted(x[0] for x in db.connect().execute("SELECT reason FROM dead_letters"))
    assert reasons == ["invalid_mbr_id", "open_gaps_not_list"]


def test_claim_for_unknown_member_is_kept_and_applied_when_member_arrives(db):
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000009", "code": "EED", "service_date": "2026-12-15",
                                  "note": "closes_gap"}))
    assert golden_snapshot(db) == {}
    ingest_payload(db, T, page("2026-12-13", member(mbr_id="SYN-M-000009")))
    assert golden(db, "SYN-M-000009")["open_gaps"] == ["CBP"]


def test_tenants_are_isolated(db):
    ingest_payload(db, "a", page("2026-12-13", member()))
    assert golden_snapshot(db, "b") == {}
    r = ingest_payload(db, "b", page("2026-12-13", member()))
    assert r["status"] == "ingested"  # same file, different tenant: not a duplicate


def test_whitespace_only_differences_are_the_same_record(db):
    ingest_payload(db, T, page("2026-12-13", member(care_manager="Dube N.")))
    r = ingest_payload(db, T, page("2026-12-13", member(care_manager="  Dube N. ", mbr_id=" SYN-M-000001"), page_no=2))
    assert r["records_new"] == 0 and r["members_changed"] == 0


def test_failed_ingest_rolls_back_and_can_be_retried(db, monkeypatch):
    import app.merge as m
    real = m.rebuild_member

    def boom(*a, **k):
        raise RuntimeError("crash mid-ingest")
    monkeypatch.setattr(m, "rebuild_member", boom)
    with pytest.raises(RuntimeError):
        ingest_payload(db, T, load("members_page_3.json"), "p3")
    c = db.connect()
    assert c.execute("SELECT COUNT(*) FROM member_observations").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM ingest_files").fetchone()[0] == 0
    monkeypatch.setattr(m, "rebuild_member", real)
    assert ingest_payload(db, T, load("members_page_3.json"), "p3")["records_new"] == 12
    assert len(golden_snapshot(db)) == 12


def test_concurrent_replays_of_same_file(db):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        statuses = list(ex.map(lambda _: ingest_payload(db, T, load("members_page_1.json"), "p1")["status"], range(8)))
    assert statuses.count("ingested") == 1 and statuses.count("duplicate") == 7
    assert db.connect().execute("SELECT COUNT(*) FROM member_observations").fetchone()[0] == 50


# --------------------------------------------------------------------------- #
# Regressions found by fuzzing
# --------------------------------------------------------------------------- #
def test_non_string_care_manager_does_not_crash_ingest(db):
    r = ingest_payload(db, T, page("2026-12-13", member(care_manager=42), member(mbr_id="SYN-M-000002")))
    assert r["records_new"] == 2
    assert golden(db, "SYN-M-000001")["care_manager"] == "42"


def test_junk_gap_codes_are_dropped_and_flagged(db):
    ingest_payload(db, T, page("2026-12-13", member(open_gaps=[1, None, "", "cbp "])))
    g = golden(db, "SYN-M-000001")
    assert g["open_gaps"] == ["CBP"] and "invalid_gap_codes_dropped" in g["dq_flags"]


def test_claim_note_casing_and_spacing_still_closes_gap(db):
    ingest_payload(db, T, page("2026-12-13", member(open_gaps=["EED"])))
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": " eed", "service_date": "2026-12-15",
                                  "note": " Closes_Gap "}))
    assert golden(db, "SYN-M-000001")["open_gaps"] == []
    # and the same claim with canonical spelling is a duplicate, not a second claim
    ingest_payload(db, T, claims({"mbr_id": "SYN-M-000001", "code": "EED", "service_date": "2026-12-15",
                                  "note": "closes_gap"}))
    assert db.connect().execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1


def test_replays_are_counted_but_change_nothing(db):
    ingest_payload(db, T, load("recent_claims.json"), "c")
    before = golden_snapshot(db)
    for _ in range(3):
        ingest_payload(db, T, load("recent_claims.json"), "c")
    row = db.connect().execute("SELECT replays, records_new FROM ingest_files").fetchone()
    assert (row["replays"], row["records_new"]) == (3, 8)
    assert golden_snapshot(db) == before


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    from app.db import Database
    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE ingest_files (tenant_id TEXT, sha256 TEXT, filename TEXT, kind TEXT, records_total INT,"
              " records_new INT, records_rejected INT, members_changed INT, ingested_at TEXT,"
              " PRIMARY KEY (tenant_id, sha256))")
    c.commit(); c.close()
    db2 = Database(p)
    cols = {r[1] for r in db2.connect().execute("PRAGMA table_info(ingest_files)")}
    assert {"replays", "last_replayed_at"} <= cols


# --------------------------------------------------------------------------- #
# QA round 2
# --------------------------------------------------------------------------- #
def test_evening_contact_on_snapshot_day_in_central_time_is_kept(db):
    ingest_payload(db, T, page("2026-12-13", member(last_contact_at="2026-12-13T20:00:00-06:00",
                                                    last_contact_outcome="reached")))
    g = golden(db, "SYN-M-000001")
    assert g["last_contact_at"] == "2026-12-14T02:00:00Z"
    assert "last_contact_after_snapshot" not in g["dq_flags"]


def test_real_future_dated_contacts_are_still_quarantined(db):
    for f in FILES:
        ingest_payload(db, T, load(f), f)
    for mid in ("SYN-M-935748", "SYN-M-889900"):
        assert "last_contact_after_snapshot" in golden(db, mid)["dq_flags"]
    flagged = [m for m, g in golden_snapshot(db).items() if "last_contact_after_snapshot" in g["dq_flags"]]
    assert len(flagged) == 2


def test_phone_opt_out_survives_a_lagging_vendor_snapshot(db):
    from app.merge import rebuild_member
    ingest_payload(db, T, page("2026-12-13", member(outreach_opt_out="N")))
    with db.transaction() as c:
        c.execute("INSERT INTO outcomes VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (T, "o1", "k1", "h", "SYN-M-000001", "opted_out", "2026-12-20T15:00:00Z", None, None, "x"))
        rebuild_member(c, T, "SYN-M-000001", "test")
    ingest_payload(db, T, page("2026-12-21", member(outreach_opt_out="N")))
    g = golden(db, "SYN-M-000001")
    assert g["consent_status"] == "opted_out" and g["contactable"] is False
    assert g["consent_source"] == "outcome:o1"
