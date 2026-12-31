"""Member export v2 alongside v1 (schema_v2_changes.md)."""
import copy
import itertools
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters import v2_to_internal
from app.db import Database
from app.main import create_app
from app.merge import ingest_payload
from app.rollback_v2 import rollback_v2
from conftest import DATA, load

T = "lcpa"
V1 = ["recent_claims.json", "members_page_1.json", "members_page_2.json", "members_page_3.json"]
V2 = "members_v2_delta.json"
BASELINE = json.loads((Path(__file__).parent / "fixtures" / "golden_v1_baseline.json").read_text())


def golden_all(db):
    return {r[0]: json.loads(r[1]) for r in db.connect().execute(
        "SELECT mbr_id, golden_json FROM members WHERE tenant_id=? ORDER BY mbr_id", (T,))}


def build(db, files):
    for f in files:
        ingest_payload(db, T, load(f), f)
    return golden_all(db)


def v2_record(**over):
    r = copy.deepcopy(load(V2)["data"][0])
    r.update(over)
    return r


def v2_page(*rows):
    return {"page": 1, "page_size": 50, "total": len(rows), "schema_version": "2", "data": list(rows)}


# --------------------------------------------------------------------------- #
# Existing v1 golden records stay correct
# --------------------------------------------------------------------------- #
def test_v1_golden_records_are_byte_identical_to_pre_change_baseline(db):
    assert build(db, V1) == BASELINE


def test_v2_only_touches_the_members_it_contains(db):
    after = build(db, V1 + [V2])
    v2_ids = {r["member_id"] for r in load(V2)["data"]}
    for mid, g in BASELINE.items():
        if mid not in v2_ids:
            assert after[mid] == g, mid
    assert len(after) == 112 + 2            # two new members, no duplicates


def test_replaying_v2_and_v1_after_upgrade_is_a_no_op(db):
    build(db, V1 + [V2])
    before = golden_all(db)
    for f in V1 + [V2]:
        assert ingest_payload(db, T, load(f), f)["status"] == "duplicate"
    shuffled = {**load(V2), "data": list(reversed(load(V2)["data"]))}
    r = ingest_payload(db, T, shuffled, "v2-repull")
    assert r["records_new"] == 0 and r["members_changed"] == 0
    assert golden_all(db) == before
    n_obs = db.connect().execute("SELECT COUNT(*) FROM member_observations").fetchone()[0]
    assert n_obs == 112 + 6


@pytest.mark.parametrize("order", list(itertools.permutations(V1 + [V2]))[::17])
def test_v1_v2_arrival_order_does_not_matter(tmp_path, order):
    ref = build(Database(str(tmp_path / "ref.db")), V1 + [V2])
    assert build(Database(str(tmp_path / "o.db")), order) == ref


# --------------------------------------------------------------------------- #
# Mapping
# --------------------------------------------------------------------------- #
def test_adapter_maps_renamed_and_nested_fields():
    as_of, m = v2_to_internal(load(V2)["data"][1])        # SYN-M-222788
    assert as_of == "2026-12-18T09:05:00Z"
    assert (m["mbr_id"], m["first_name"], m["last_name"], m["sex"]) == ("SYN-M-222788", "Dale", "Whitcomb", "M")
    assert (m["phone"], m["care_manager"], m["risk_tier"]) == ("+1-409-555-0147", "Farouk S.", 4)
    assert m["open_gaps"] == ["CBP"] and m["outreach_opt_out"] == "Y"
    assert m["last_contact_outcome"] == "voicemail"        # v2 "left_voicemail" -> API vocabulary
    assert m["_schema"] == "2"


def test_v2_merge_results_on_real_delta(db):
    g = build(db, V1 + [V2])
    # consent moved: v1 'N' -> v2 revoked (newer) => opted out; v1 blank -> v2 granted => contactable
    assert g["SYN-M-222788"]["consent_status"] == "opted_out"
    assert g["SYN-M-730350"]["consent_status"] == "contactable"
    # same member twice in one v2 file: newest source_updated_at wins
    assert g["SYN-M-490239"]["phone"] == "(281) 555-0199"
    # v2 dropped EED for 222788 -> closed as of the v2 update
    assert g["SYN-M-222788"]["open_gaps"] == ["CBP"] and "EED" in g["SYN-M-222788"]["closed_gaps"]
    # explicit closed gap on a new member is reported as closed
    assert g["SYN-M-998120"]["closed_gaps"] == ["EED"] and g["SYN-M-998120"]["open_gaps"] == []
    # deceased new member is not contactable
    assert g["SYN-M-612904"]["deceased_date"] == "2026-12-05" and not g["SYN-M-612904"]["contactable"]
    # identity mismatch between v1 and v2 for the same ID is flagged, newest name kept
    assert g["SYN-M-730350"]["first_name"] == "Rosa"
    assert "name_changed_across_sources" in g["SYN-M-730350"]["dq_flags"]
    # the public shape is unchanged: same keys as a v1-only golden record
    assert set(g["SYN-M-730350"]) <= set(BASELINE["SYN-M-730350"]) | {"phone_raw_latest", "last_contact_rejected"}


def test_later_v1_snapshot_still_wins_during_overlap(db):
    build(db, V1 + [V2])
    late_v1 = {"snapshot_date": "2026-12-19", "data": [dict(next(
        r for r in load("members_page_1.json")["data"] + load("members_page_2.json")["data"]
        + load("members_page_3.json")["data"] if r["mbr_id"] == "SYN-M-222788"), outreach_opt_out="N")]}
    ingest_payload(db, T, late_v1, "late-v1")
    g = golden_all(db)["SYN-M-222788"]
    assert g["consent_status"] == "contactable" and g["snapshot_as_of"] == "2026-12-19"


def test_v2_update_earlier_on_claim_day_does_not_reopen_claim_closed_gap(db):
    ingest_payload(db, T, {"data": [{"mbr_id": "SYN-M-730350", "code": "CBP", "service_date": "2026-12-18",
                                     "note": "closes_gap"}]})
    ingest_payload(db, T, v2_page(v2_record(source_updated_at="2026-12-18T08:00:00Z")))
    assert "CBP" not in golden_all(db)["SYN-M-730350"]["open_gaps"]
    ingest_payload(db, T, v2_page(v2_record(source_updated_at="2026-12-19T08:00:00Z")))   # next day: reopened
    assert "CBP" in golden_all(db)["SYN-M-730350"]["open_gaps"]


def test_invalid_v2_records_are_dead_lettered(db):
    bad = v2_page(v2_record(member_id="nope"), v2_record(source_updated_at=None), v2_record(gaps="CBP"),
                  v2_record(member_id="SYN-M-111111"))
    r = ingest_payload(db, T, bad, "bad-v2")
    assert (r["records_new"], r["records_rejected"]) == (1, 3)
    reasons = sorted(x[0] for x in db.connect().execute("SELECT reason FROM dead_letters"))
    assert reasons == ["gaps_not_list_of_objects", "invalid_member_id", "missing_or_invalid_source_updated_at"]


# --------------------------------------------------------------------------- #
# Flag + rollback
# --------------------------------------------------------------------------- #
def test_flag_off_rejects_v2_but_v1_keeps_working(db, monkeypatch):
    from app.merge import IngestError
    monkeypatch.setenv("INGEST_V2_ENABLED", "false")
    with pytest.raises(IngestError):
        ingest_payload(db, T, load(V2), V2)
    assert build(db, V1) == BASELINE


def test_rollback_restores_exact_v1_state(db):
    build(db, V1 + [V2])
    assert rollback_v2(db, T, dry_run=True) == {"dry_run": True, "v2_records": 6, "members_affected": 5}
    r = rollback_v2(db, T)
    assert r == {"dry_run": False, "v2_records_deleted": 6, "members_rebuilt": 3, "v2_only_members_removed": 2}
    assert golden_all(db) == BASELINE
    assert ingest_payload(db, T, load(V2), V2)["records_new"] == 6       # can be re-applied after a fix


# --------------------------------------------------------------------------- #
# API contract
# --------------------------------------------------------------------------- #
def test_api_contract_unchanged_and_v2_visible(client):
    s = client.get("/admin/status").json()
    assert s["seed"]["files"]["members_v2_delta.json"] == "ingested"
    assert s["tenants"]["lcpa"]["members"] == 114
    m = client.get("/v1/tenants/lcpa/members/SYN-M-222788").json()
    assert m["consent_status"] == "opted_out" and m["care_manager"] == "Farouk S."
    wl = client.get("/v1/tenants/lcpa/worklist/Farouk S.", params={"as_of": "2026-12-31T00:00:00Z"}).json()
    ids = [i["mbr_id"] for i in wl["items"]]
    assert "SYN-M-222788" not in ids                                  # revoked in v2
    assert set(wl["items"][0]) == {"mbr_id", "name", "phone", "preferred_language", "risk_tier", "open_gaps",
                                   "last_contact_at", "last_contact_outcome", "priority_score", "reasons",
                                   "dq_flags", "rank"}
    assert client.post("/v1/tenants/lcpa/ingest", json=load(V2)).json()["status"] == "duplicate"


def test_api_ingest_v2_with_flag_off_returns_422(tmp_path, monkeypatch):
    monkeypatch.setenv("INGEST_V2_ENABLED", "false")
    app = create_app(db_path=str(tmp_path / "f.db"), seed_dir=str(DATA), seed_tenant="lcpa", api_keys="")
    with TestClient(app) as c:
        assert c.get("/admin/status").json()["tenants"]["lcpa"]["members"] == 112
        assert c.post("/v1/tenants/lcpa/ingest", json=load(V2)).status_code == 422
