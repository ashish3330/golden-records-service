#!/bin/bash
# End-to-end check against a real uvicorn process.
set -u
ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}; WORK=${2:-$(mktemp -d)}; PORT=8091; BASE=http://127.0.0.1:$PORT; T=$BASE/v1/tenants/lcpa
K='X-API-Key: devkey'
PASS=0; FAIL=0
check() { if [ "$2" == "$3" ]; then echo "PASS  $1"; PASS=$((PASS+1)); else echo "FAIL  $1  (expected '$3', got '$2')"; FAIL=$((FAIL+1)); fi; }
start() {
  if curl -s -o /dev/null $BASE/healthz; then echo "ABORT: port $PORT already in use"; exit 1; fi
  ( cd $ROOT && exec env DB_PATH=$WORK/golden.db API_KEYS="devkey:lcpa,otherkey:acme" RATE_LIMIT_RPS=5 RATE_LIMIT_BURST=10 \
      $ROOT/.venv/bin/uvicorn app.main:app --port $PORT >> $WORK/server.log 2>&1 ) &
  echo $! > $WORK/pid
  for i in $(seq 50); do curl -sf $BASE/readyz >/dev/null && break; sleep 0.2; done
  ps -o command= -p $(cat $WORK/pid) | grep -q uvicorn || { echo "ABORT: pid is not uvicorn"; exit 1; }
}
stop() { local p=$(cat $WORK/pid); kill $p; for i in $(seq 50); do kill -0 $p 2>/dev/null || break; sleep 0.1; done; if curl -s -o /dev/null $BASE/healthz; then echo "ABORT: server still up after stop"; exit 1; fi; }
J() { python3 -c "import json,sys;d=json.load(sys.stdin);print($1)"; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

start
echo "== ops"
check "healthz"              "$(curl -s $BASE/healthz | J 'd["status"]')" ok
check "readyz"               "$(curl -s $BASE/readyz | J 'd["status"]')" ready
check "admin html"           "$(curl -s $BASE/admin | grep -c 'Golden-record service')" 1
check "admin members (v1+v2)" "$(curl -s $BASE/admin/status | J 'd["tenants"]["lcpa"]["members"]')" 114
check "admin last ingest"    "$(curl -s $BASE/admin/status | J 'd["tenants"]["lcpa"]["last_ingest"]["filename"]')" members_v2_delta.json
check "metrics gauge"        "$(curl -s $BASE/metrics | grep -c 'golden_members{tenant="lcpa"} 114')" 1

echo "== v2 export"
check "v2 consent revoked -> opted_out" "$(curl -s -H "$K" $T/members/SYN-M-222788 | J 'd["consent_status"]')" opted_out
check "v2 newest dup wins (phone)"      "$(curl -s -H "$K" $T/members/SYN-M-490239 | J 'd["phone"]')" "(281) 555-0199"
check "v2 deceased new member"          "$(curl -s -H "$K" $T/members/SYN-M-612904 | J 'd["contactable"]')" False
check "v2 name change flagged"          "$(curl -s -H "$K" $T/members/SYN-M-730350 | J '"name_changed_across_sources" in d["dq_flags"]')" True

echo "== auth"
check "no key -> 401"        "$(code $T/members/SYN-M-799295)" 401
check "other tenant -> 403"  "$(code -H 'X-API-Key: otherkey' $T/members/SYN-M-799295)" 403

echo "== members / merge"
check "lookup"               "$(curl -s -H "$K" $T/members/SYN-M-799295 | J 'd["open_gaps"]')" "['CBP']"
check "claim closed EED"     "$(curl -s -H "$K" $T/members/SYN-M-799295 | J 'd["gaps"]["EED"]["source"]')" "claim:EED:2026-12-15"
check "unknown -> 404"       "$(code -H "$K" $T/members/SYN-M-000000)" 404
check "future contact quarantined" "$(curl -s -H "$K" $T/members/SYN-M-889900 | J 'd["last_contact_at"], "last_contact_after_snapshot" in d["dq_flags"]')" "None True"
check "search by CM"         "$(curl -s -H "$K" "$T/members?care_manager=Dube%20N.&limit=500" | J 'all(m["care_manager"]=="Dube N." for m in d["items"]) and d["total"]>0')" True

echo "== worklist"
WL=$(curl -s -H "$K" "$T/worklist/Jackson%20D.?as_of=2026-12-31T00:00:00Z")
check "worklist non-empty"   "$(echo "$WL" | J 'd["count"]>0')" True
check "worklist sorted"      "$(echo "$WL" | J '[(i["phone"] is None,-i["priority_score"]) for i in d["items"]]==sorted((i["phone"] is None,-i["priority_score"]) for i in d["items"])')" True
for id in $(echo "$WL" | J '" ".join(i["mbr_id"] for i in d["items"])'); do
  ok=$(curl -s -H "$K" $T/members/$id | J 'd["consent_status"]=="contactable" and not d["deceased_date"] and bool(d["open_gaps"])')
  [ "$ok" == True ] || { check "worklist member $id eligible" "$ok" True; }
  sleep 0.2   # stay under the 5 rps limit during this loop
done
check "every worklist member eligible" ok ok

echo "== replay idempotency"
BEFORE=$(curl -s -H "$K" "$T/members?limit=500" | python3 -c "import sys,hashlib;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())")
for f in members_page_1.json members_page_2.json members_page_3.json recent_claims.json members_v2_delta.json; do
  check "replay $f" "$(curl -s -H "$K" -H 'content-type: application/json' --data-binary @$ROOT/data/$f "$T/ingest?filename=$f" | J 'd["status"]')" duplicate
done
python3 -c "import json;d=json.load(open('$ROOT/data/members_page_2.json'));d['data'].reverse();d['next_page']=None;print(json.dumps(d,indent=4))" > $WORK/p2_reshuffled.json
check "re-pulled page: 0 new" "$(curl -s -H "$K" -H 'content-type: application/json' --data-binary @$WORK/p2_reshuffled.json "$T/ingest" | J 'd["records_new"], d["members_changed"]')" "0 0"
AFTER=$(curl -s -H "$K" "$T/members?limit=500" | python3 -c "import sys,hashlib;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())")
check "golden records unchanged after replays" "$AFTER" "$BEFORE"
check "bad payload -> 422" "$(code -H "$K" -H 'content-type: application/json' -d '{"x":1}' $T/ingest)" 422
sleep 2

echo "== outcomes"
B='{"mbr_id":"SYN-M-855440","outcome":"reached","contacted_at":"2026-12-30T15:00:00Z","care_manager":"Jackson D."}'
check "first post -> 201"   "$(code -H "$K" -H 'Idempotency-Key: e2e-1' -H 'content-type: application/json' -d "$B" $T/outcomes)" 201
check "retry -> 200"        "$(code -H "$K" -H 'Idempotency-Key: e2e-1' -H 'content-type: application/json' -d "$B" $T/outcomes)" 200
check "key reuse diff body -> 409" "$(code -H "$K" -H 'Idempotency-Key: e2e-1' -H 'content-type: application/json' -d '{"mbr_id":"SYN-M-855440","outcome":"voicemail"}' $T/outcomes)" 409
check "missing key -> 400"  "$(code -H "$K" -H 'content-type: application/json' -d "$B" $T/outcomes)" 400
check "golden updated"      "$(curl -s -H "$K" $T/members/SYN-M-855440 | J 'd["last_contact_at"], d["last_contact_outcome"]')" "2026-12-30T15:00:00Z reached"
check "outcomes stored = 1" "$(curl -s $BASE/admin/status | J 'd["tenants"]["lcpa"]["outcomes"]')" 1
sleep 2

echo "== rate limit (5 rps, burst 10)"
codes=$(for i in $(seq 15); do code -H "$K" $T/members/SYN-M-799295; echo; done | sort | uniq -c | tr -s ' ' | tr '\n' ';')
check "burst then 429"      "$(echo "$codes" | grep -c 429)" 1
H=$(curl -s -D - -o /dev/null -H "$K" $T/members/SYN-M-799295)
check "Retry-After header"  "$(echo "$H" | grep -ci '^retry-after: 1')" 1
check "health not limited"  "$(code $BASE/healthz)" 200
check "other key own bucket" "$(code -H 'X-API-Key: otherkey' $BASE/v1/tenants/acme/members/x)" 404
sleep 2.5
check "recovers after wait" "$(code -H "$K" $T/members/SYN-M-799295)" 200

echo "== restart persistence"
stop; start
check "outcome survives restart" "$(curl -s $BASE/admin/status | J 'd["tenants"]["lcpa"]["outcomes"]')" 1
check "seed replay on boot = duplicate" "$(curl -s $BASE/admin/status | J 'set(d["seed"]["files"].values())')" "{'duplicate'}"
check "retry after restart -> 200" "$(code -H "$K" -H 'Idempotency-Key: e2e-1' -H 'content-type: application/json' -d "$B" $T/outcomes)" 200
check "golden same after restart" "$(curl -s -H "$K" $T/members/SYN-M-855440 | J 'd["last_contact_outcome"]')" reached
stop

echo "== logs"
check "all log lines are JSON" "$(python3 -c "
import json,sys
bad=0
for l in open('$WORK/server.log'):
    l=l.strip()
    if not l: continue
    try: json.loads(l)
    except Exception: bad+=1; print(l,file=sys.stderr)
print(bad)")" 0
check "429 logged" "$(grep -c '"event": "rate_limited"' $WORK/server.log | awk '{print ($1>0)}')" 1
echo; echo "RESULT: $PASS passed, $FAIL failed"
