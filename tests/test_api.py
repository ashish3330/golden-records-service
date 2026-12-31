import os

os.environ.setdefault("RATE_LIMIT_ENABLED", "false")  # functional tests; limiter has its own tests

from fastapi.testclient import TestClient

from app.main import create_app
from conftest import DATA

B = "/v1/tenants/lcpa"


def post_outcome(client, key, **body):
    return client.post(f"{B}/outcomes", json=body, headers={"Idempotency-Key": key} if key else {})


def test_health_ready_admin_metrics(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}
    s = client.get("/admin/status").json()["tenants"]["lcpa"]
    # seed = v1 pages (112 members) + v2 delta (2 new members; 730350 unknown->granted, 222788 N->revoked)
    assert s["members"] == 114 and s["claims"] == 8 and s["last_ingest"]
    assert s["consent"] == {"contactable": 85, "unknown": 16, "opted_out": 13}
    assert "Golden-record service" in client.get("/admin").text
    assert 'golden_members{tenant="lcpa"} 114' in client.get("/metrics").text


def test_member_lookup_and_404(client):
    r = client.get(f"{B}/members/SYN-M-799295")
    assert r.status_code == 200 and r.json()["open_gaps"] == ["CBP"]
    assert client.get(f"{B}/members/SYN-M-999999").status_code == 404


def test_search_by_care_manager(client):
    r = client.get(f"{B}/members", params={"care_manager": "dube n.", "limit": 500}).json()
    assert r["total"] > 0 and all(m["care_manager"] == "Dube N." for m in r["items"])
    eed = client.get(f"{B}/members", params={"care_manager": "Dube N.", "open_gap": "EED", "limit": 500}).json()
    assert all("EED" in m["open_gaps"] for m in eed["items"]) and eed["total"] <= r["total"]


def test_worklist_only_contains_contactable_members_with_gaps(client):
    wl = client.get(f"{B}/worklist/Jackson D.", params={"as_of": "2026-12-31T00:00:00Z"}).json()
    assert wl["count"] > 0
    for item in wl["items"]:
        m = client.get(f"{B}/members/{item['mbr_id']}").json()
        assert m["consent_status"] == "contactable" and m["deceased_date"] is None and m["open_gaps"]
    scores = [(i["phone"] is None, -i["priority_score"]) for i in wl["items"]]
    assert scores == sorted(scores)


def test_outcome_is_idempotent_and_updates_golden_record(client):
    body = dict(mbr_id="SYN-M-855440", outcome="reached", contacted_at="2026-12-30T15:00:00Z")
    first = post_outcome(client, "key-1", **body)
    again = post_outcome(client, "key-1", **body)
    assert first.status_code == 201 and again.status_code == 200
    assert first.json()["outcome_id"] == again.json()["outcome_id"] and again.json()["idempotent_replay"]
    m = client.get(f"{B}/members/SYN-M-855440").json()
    assert m["last_contact_at"] == "2026-12-30T15:00:00Z" and m["last_contact_outcome"] == "reached"
    assert client.get("/admin/status").json()["tenants"]["lcpa"]["outcomes"] == 1


def test_outcome_key_reuse_with_different_body_is_409(client):
    post_outcome(client, "key-2", mbr_id="SYN-M-855440", outcome="reached", contacted_at="2026-12-30T15:00:00Z")
    r = post_outcome(client, "key-2", mbr_id="SYN-M-855440", outcome="voicemail", contacted_at="2026-12-30T15:00:00Z")
    assert r.status_code == 409


def test_outcome_validation(client):
    assert post_outcome(client, None, mbr_id="SYN-M-855440", outcome="reached").status_code == 400
    assert post_outcome(client, "k", mbr_id="SYN-M-855440", outcome="teleported").status_code == 422
    assert post_outcome(client, "k2", mbr_id="SYN-M-000000", outcome="reached").status_code == 404
    assert post_outcome(client, "k3", mbr_id="SYN-M-855440", outcome="reached",
                        contacted_at="2099-01-01T00:00:00Z").status_code == 422


def test_older_outcome_does_not_override_newer_contact(client):
    post_outcome(client, "n1", mbr_id="SYN-M-855440", outcome="reached", contacted_at="2026-12-30T15:00:00Z")
    post_outcome(client, "n2", mbr_id="SYN-M-855440", outcome="no_answer", contacted_at="2026-12-20T15:00:00Z")
    m = client.get(f"{B}/members/SYN-M-855440").json()
    assert m["last_contact_outcome"] == "reached"


def test_opted_out_outcome_removes_member_from_worklist(client):
    wl = lambda: [i["mbr_id"] for i in client.get(f"{B}/worklist/Jackson D.",  # noqa: E731
                                                   params={"as_of": "2026-12-31T00:00:00Z"}).json()["items"]]
    target = wl()[0]
    post_outcome(client, "oo", mbr_id=target, outcome="opted_out", contacted_at="2026-12-29T10:00:00Z")
    assert target not in wl()
    assert client.get(f"{B}/members/{target}").json()["consent_status"] == "opted_out"


def test_ingest_endpoint_replay_is_noop(client):
    import json
    payload = json.loads((DATA / "recent_claims.json").read_text())
    r = client.post(f"{B}/ingest", json=payload)
    assert r.json()["status"] == "duplicate"
    assert client.post(f"{B}/ingest", json={"nope": 1}).status_code == 422


def test_audit_trail_recorded(client):
    audit = client.get(f"{B}/members/SYN-M-799295/audit").json()
    assert any(a["field"] == "open_gaps" for a in audit)


def test_api_key_auth_and_tenant_scoping(tmp_path):
    app = create_app(db_path=str(tmp_path / "a.db"), seed_dir=str(DATA), seed_tenant="lcpa",
                     api_keys="secret:lcpa,other:acme")
    with TestClient(app) as c:
        assert c.get(f"{B}/members/SYN-M-799295").status_code == 401
        assert c.get(f"{B}/members/SYN-M-799295", headers={"X-API-Key": "other"}).status_code == 403
        assert c.get(f"{B}/members/SYN-M-799295", headers={"Authorization": "Bearer secret"}).status_code == 200
        assert c.get("/healthz").status_code == 200


def test_concurrent_outcome_retries_store_exactly_one(client):
    from concurrent.futures import ThreadPoolExecutor
    body = dict(mbr_id="SYN-M-855440", outcome="reached", contacted_at="2026-12-30T15:00:00Z")
    with ThreadPoolExecutor(10) as ex:
        rs = list(ex.map(lambda _: post_outcome(client, "race-key", **body), range(30)))
    assert sorted({r.status_code for r in rs}) == [200, 201]
    assert [r.status_code for r in rs].count(201) == 1
    assert len({r.json()["outcome_id"] for r in rs}) == 1
    assert client.get("/admin/status").json()["tenants"]["lcpa"]["outcomes"] == 1


def test_outcome_input_validation_regressions(client):
    assert post_outcome(client, "v1", outcome="reached").status_code == 422          # no mbr_id
    assert post_outcome(client, "v2", mbr_id=5, outcome="reached").status_code == 422
    assert post_outcome(client, "v3", mbr_id="SYN-M-855440", outcome="reached",
                        care_manager={"a": 1}).status_code == 422                     # was a 500
    assert post_outcome(client, "v4", mbr_id="SYN-M-855440", outcome="reached",
                        notes="x" * 2001).status_code == 422
    assert post_outcome(client, "v5", mbr_id="SYN-M-855440", outcome="reached",
                        contacted_at=12345).status_code == 422
    assert client.get("/admin/status").json()["tenants"]["lcpa"]["outcomes"] == 0


def test_worklist_accepts_unencoded_plus_offset(client):
    r = client.get(f"{B}/worklist/Jackson D.?as_of=2026-12-31T00:00:00+00:00")
    assert r.status_code == 200 and r.json()["as_of"] == "2026-12-31T00:00:00Z"


def test_admin_page_shows_breakdowns_without_member_data(client):
    page = client.get("/admin").text
    for text in ("Care managers", "Ingest history", "Replays ignored", "Consent", "Data-quality flags", "Jackson D."):
        assert text in page
    assert "SYN-M-" not in page and "(585)" not in page          # aggregates only, no PHI
    s = client.get("/admin/status").json()["tenants"]["lcpa"]
    assert s["replays_ignored"] == 0 and len(s["ingest_history"]) == 5
    assert sum(c["members"] for c in s["care_managers"]) == 114


def test_ingest_key_protects_writes_even_with_read_auth_off(tmp_path, monkeypatch):
    monkeypatch.setenv("INGEST_API_KEY", "ingest-secret")
    app = create_app(db_path=str(tmp_path / "ik.db"), seed_dir=str(DATA), seed_tenant="lcpa", api_keys="")
    evil = {"snapshot_date": "2027-01-01", "data": [{"mbr_id": "SYN-M-799295", "care_manager": "Hacker", "open_gaps": []}]}
    with TestClient(app) as c:
        assert c.post(f"{B}/ingest", json=evil).status_code == 401
        assert c.post(f"{B}/ingest", json=evil, headers={"X-Ingest-Key": "wrong"}).status_code == 401
        assert c.get(f"{B}/members/SYN-M-799295").json()["care_manager"] == "Jackson D."
        assert c.get("/readyz").status_code == 200                       # boot seed is unaffected
        ok = c.post(f"{B}/ingest", json=evil, headers={"X-Ingest-Key": "ingest-secret"})
        assert ok.status_code == 200


def test_oversized_body_is_rejected_with_413(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_BODY_BYTES", "1000")
    app = create_app(db_path=str(tmp_path / "big.db"), seed_dir="", seed_tenant="lcpa", api_keys="")
    with TestClient(app) as c:
        r = c.post(f"{B}/ingest", content=b'{"data":[' + b'1,' * 2000 + b'1]}', headers={"content-type": "application/json"})
        assert r.status_code == 413
        small = c.post(f"{B}/ingest", json={"data": []})
        assert small.status_code == 200


def test_admin_links_are_url_encoded(client):
    assert "/worklist/Jackson%20D." in client.get("/admin").text
