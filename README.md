# Golden-record service (Gravity · Lake Country Physician Alliance ACO)

Ingests the Northstar CareOS exports (`members_page_*.json`, `recent_claims.json`) into **tenant-scoped golden
member records** and serves them to care-manager worklists and downstream agents.

- Replaying any file is a no-op. Nothing is double counted and no result changes.
- Updates merge by **event time** (snapshot date, claim service date, contact timestamp), never by arrival order.
- Endpoints: member lookup, search (by care manager), prioritised worklist, idempotent `POST /outcomes`,
  health, readiness, an admin status page, metrics, a dead-letter list and a per-member merge audit trail.

All data is synthetic.

## Run

```bash
# local
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q                                   # 107 tests: merge, idempotency, event time, v1+v2 schemas, priority, rate limit, admin, API
./scripts/e2e.sh                            # 45 end-to-end checks against a real uvicorn (auth, replay, outcomes, 429, restart)
uvicorn app.main:app --reload               # http://localhost:8000/admin  · /docs

# docker
docker build -t golden-records .
docker run -p 8000:8000 golden-records
```

On startup the service ingests every export in `SEED_DIR` (default `./data`) for tenant `SEED_TENANT` (default `lcpa`).
Because ingest is idempotent, restarts are safe.

| Env var | Default | Meaning |
|---|---|---|
| `DB_PATH` | `var/golden.db` | SQLite file |
| `SEED_DIR` / `SEED_TENANT` | `data` / `lcpa` | Exports loaded at boot. Set `SEED_DIR=` (empty) to skip |
| `API_KEYS` | *(empty = auth off)* | `key1:tenantA,key2:tenantB`. Send as `X-API-Key` or `Authorization: Bearer` |
| `RATE_LIMIT_RPS` / `RATE_LIMIT_BURST` | `10` / `20` | Token bucket per tenant + client (API key, else IP). `RATE_LIMIT_ENABLED=false` turns it off |
| `TRUST_PROXY` | `false` | Take the client IP from `X-Forwarded-For` (set behind a load balancer such as Render's) |
| `TRUSTED_PROXY_HOPS` | `1` | How many proxies append to `X-Forwarded-For`. The IP is read that many entries from the **right**, because entries to the left are client-supplied and can be forged |
| `INGEST_API_KEY` | *(empty = open)* | If set, `POST /ingest` requires a matching `X-Ingest-Key` header, even when read auth is off. Set it on a public demo so nobody can overwrite data |
| `INGEST_V2_ENABLED` | `true` | Feature flag for member export v2. `false` rejects v2 files with 422; v1 is unaffected |
| `MAX_BODY_BYTES` | `10485760` (10 MB) | Larger request bodies get 413 before they are parsed |
| `LOG_LEVEL` | `INFO` | JSON logs on stdout |

## API

| Method | Path | Notes |
|---|---|---|
| GET | `/healthz` | Liveness |
| GET | `/readyz` | 503 until the DB is open and the seed ingest has finished |
| GET | `/admin` · `/admin/status` | HTML dashboard / JSON: KPIs, consent and data-quality breakdowns, per-care-manager worklist sizes, ingest history with replay counts, outcomes and dead letters by type. Aggregates only, no PHI; `?tenant=` switches tenant |
| GET | `/metrics` | Prometheus text format |
| POST | `/v1/tenants/{t}/ingest?filename=` | Body = one raw export file. Returns `ingested` or `duplicate` |
| GET | `/v1/tenants/{t}/members/{mbr_id}` | Golden record including `gaps`, `consent_status`, `dq_flags`, sources |
| GET | `/v1/tenants/{t}/members?care_manager=&open_gap=&contactable=&name=&limit=&offset=` | Search |
| GET | `/v1/tenants/{t}/care-managers` | Care managers and their member counts |
| GET | `/v1/tenants/{t}/worklist/{care_manager}?as_of=` | Prioritised worklist, each entry with its reasons and an exclusion summary |
| POST | `/v1/tenants/{t}/outcomes` | Requires `Idempotency-Key`. Same key and body returns the original (200); same key with a different body returns 409 |
| GET | `/v1/tenants/{t}/members/{id}/audit` | Field-level merge audit trail |
| GET | `/v1/tenants/{t}/dead-letters` | Rejected records with their reasons |

```bash
curl -X POST localhost:8000/v1/tenants/lcpa/outcomes -H 'Idempotency-Key: 7f3c…' \
  -H 'content-type: application/json' \
  -d '{"mbr_id":"SYN-M-855440","outcome":"reached","contacted_at":"2026-12-30T15:00:00Z","care_manager":"Jackson D."}'
```

### Rate limiting

All `/v1/tenants/...` routes go through an in-process **token bucket** (`app/ratelimit.py`). Each client gets its
own bucket per tenant; the client is identified by its API key (hashed) or, without one, by its IP. Behind a proxy (`TRUST_PROXY=true`)
the IP is the entry the proxy appended to `X-Forwarded-For`, read from the right, so a forged header can't
dodge the limit. The defaults are
10 requests/s with a burst of 20, matching the upstream Northstar contract in `metadata.json`. When the bucket is
empty the response is **429** with `Retry-After`; every response carries `X-RateLimit-Limit` and
`X-RateLimit-Remaining`. Ops endpoints (`/healthz`, `/readyz`, `/admin`, `/metrics`) are exempt so probes never fail
under load. A 429 is decided before the handler runs, so a throttled `POST /outcomes` stores nothing and the client
can safely retry it with the same `Idempotency-Key`. The 429 count shows in `/metrics` as `route="rate_limited"`.
The buckets live in process memory, so with several replicas each one would limit separately. The proposed
approach for scaling (see [ARCHITECTURE.md](ARCHITECTURE.md)) is a gateway and load balancer in front of horizontally
scaled replicas, with the token bucket moved to a shared Redis so the limit holds across instances.

## Member export v2 (alongside v1)

Northstar shipped export v2 (`data/schema_v2_changes.md`). v1 stops after 2026-12-20; both arrive during the overlap,
sometimes for the same member.

- **Versioned adapter** (`app/adapters.py`): v2 pages are detected by `schema_version: "2"` and each record is
  mapped onto the internal v1-shaped record. Merge, golden record and API are unchanged, so the downstream
  contract is stable. A v3 would be one more adapter.
- **One timeline:** v1 records count at the end of their `snapshot_date`; v2 records at their own
  `source_updated_at`. The newest event wins whichever schema it came from, so a v1 file dated after a v2
  update still wins during the overlap.
- **Mapping decisions:** `consent.outreach` `granted` → contactable, `revoked` → opted out, anything else → unknown
  (not contactable). Only gap `status: "open"` counts as open; an explicit `closed` is reported as closed.
  `last_touch.outcome` `left_voicemail` → `voicemail` (API vocabulary). `+1-409-…` phones normalise to the same format.
- **v1 untouched:** v1 records hash exactly as before, so replays stay no-ops and nothing duplicates. A test checks
  that v1 golden records are byte-identical to a baseline captured before the change, and an old database
  upgraded in place keeps every v1-only member unchanged.
- **Flag + rollback:** `INGEST_V2_ENABLED=false` rejects v2 files. `python -m app.rollback_v2 --db var/golden.db`
  deletes only v2 records and rebuilds the affected members, which restores the exact pre-v2 state (claims and
  outcomes are kept).

v2 data issues found: the same `member_id` appears twice in one file (`SYN-M-490239`, newer wins); 3 members have a
**different name and phone in v2 than in v1** (newest kept, flagged `name_changed_across_sources` for review); a
new member is deceased (excluded from worklists); an invalid record without `source_updated_at` is dead-lettered,
because it can't be ordered.

## How the merge works

Each input is stored **once, keyed by its content**:

- member records go in `member_observations`, keyed by the hash of the canonicalised record plus `snapshot_date`
- claims are keyed by member, code, service date and note
- outcomes are keyed by tenant and Idempotency-Key

The golden record is a **pure fold** over everything stored for that member (`app/merge.py:fold`), rebuilt
whenever a new input touches the member. Replays insert nothing, so nothing changes. The fold sorts by event time
with a deterministic tie-break, so arrival order can't matter. Tests check this across permutations of the
real files.

Field rules:

| Field | Rule |
|---|---|
| Demographics, care manager, risk tier | Taken from the newest snapshot (same-day conflicts are settled by content hash and flagged) |
| Phone | Newest *valid* phone wins. A garbled phone never erases a good one |
| Consent | Newest *known* signal wins, from snapshots and `opted_out` outcomes. A blank never clears a known opt-out |
| Deceased | Sticky: any reported date makes the member uncontactable for good |
| Last contact | The latest timestamp across snapshots and outcomes, compared in UTC |
| Gaps (CBP, EED) | Each measure takes the status of its newest event: a snapshot says open or not open as of its `snapshot_date`, and a `closes_gap` claim says closed as of its `service_date`. On the same day the claim wins |

Every change to a golden field writes a `merge_audit` row with its cause (the file or the outcome). Replays write none.

## Assumptions (the kickoff rules as I applied them)

1. **Consent:** `Y/TRUE/1/yes` means opted out and `N/FALSE/0/no` means contactable. **Blank, null or anything
   else means unknown, and unknown is treated as not contactable.** Unknown members stay searchable but never reach
   a worklist. 17 members are affected. This is the conservative reading of "must not be contacted"; to be confirmed
   with Lucas Lindqvist (compliance). **An opt-out logged through `POST /outcomes` is sticky:** a later vendor
   snapshot that still says `N` can't re-enable contact, because the vendor lags behind our own calls.
2. **Deceased:** any `deceased_date` excludes the member permanently.
3. **Risk tier:** 1–4, where **4 is the highest risk**. The metadata doesn't say which end is high, so this needs
   confirming with Aisha.
4. **Priority:** `risk_tier×100 + open_gaps×40 + min(days since contact, 60)`. Never contacted counts as 60.
   Risk dominates; closing two measures in one call beats one; staleness breaks ties. Members contacted in the last
   2 days are held back. Members with no valid phone stay on the list but sort last, with a reason. Remaining ties
   go by `mbr_id`.
5. **Gaps:** a snapshot that doesn't list a measure means "not open" as of that date. If a measure that was open
   stops being listed, it counts as closed. Only `note == "closes_gap"` claims close gaps; `informational` claims
   (FLU, AWV) are stored but don't change gaps.
6. **Snapshot timing:** a snapshot represents the end of its `snapshot_date` (UTC).
7. Tenant = path segment. The bundled exports belong to tenant `lcpa`.
8. Outcome values: `reached, voicemail, no_answer, wrong_number, declined, scheduled, opted_out`. An outcome may not
   be more than 5 minutes in the future and must reference a known member.

## Data issues found and how they were handled

| # | Issue | Handling |
|---|---|---|
| 1 | `outreach_opt_out` comes in 7 spellings (`N, 0, no, "", TRUE, 1, Y`); 17 are blank | Normalised to opted_out, contactable or unknown. Unknown is treated as not contactable and flagged `unknown_opt_out_value` |
| 2 | 5 bad phones: `(585) 555-01`, `000-000-0000`, `""`, `5550100`, `N/A` | Stored as null and flagged `invalid_phone_in_latest_snapshot` / `no_valid_phone`. The member is kept, and the raw value is kept |
| 3 | Mixed time zones in `last_contact_at` (`Z`, `-05:00`, `-06:00`) | Everything is converted to UTC before comparing |
| 4 | 2 contacts dated **after** the snapshot (`SYN-M-935748` on 12-15, `SYN-M-889900` on 12-20, both at exactly 06:00Z) | Quarantined: not used as last contact, kept as `last_contact_rejected`, flagged `last_contact_after_snapshot`. These members rank as if not recently contacted. The check uses the contact's **local** date, so an evening call in Central time on the snapshot day (already the next day in UTC) is kept |
| 5 | The same gaps listed in different orders (`["EED","CBP"]` vs `["CBP","EED"]`) | Sorted before hashing, so a replay or re-pull counts as identical |
| 6 | 4 claims dated 12-14 to 12-16 close gaps that the 12-13 snapshot shows open | Applied by event time. They close CBP for 355615 and 041721, and EED for 230312 and 799295, whatever order the files arrive in |
| 7 | 4 informational claims (FLU, AWV) | Stored. They don't affect gaps |
| 8 | 14 members whose last outcome was `wrong_number` but whose phone is unchanged | Flagged `last_outcome_wrong_number` for the care manager. Not excluded |
| 9 | Phones shared by up to 6 members | Phone is never used as a match key. Matching uses `mbr_id` only |
| 10 | No duplicate `mbr_id`s and no deceased members in this export | The duplicate risk comes from replays, which are covered. Deceased exclusion has a test |
| 11 | Cosmetic: 585 area code for a Texas ACO, name and sex mismatches, about 50 members under 65 | Synthetic data, or valid (disability entitlement). Left as is |

Records that fail validation go to `dead_letters` with a reason: a missing or malformed `mbr_id`, `open_gaps` that
isn't a list, or a claim without a code or valid date. Dead-lettering is idempotent. Claims for members not seen yet
are **kept** and applied once the member arrives (out-of-order arrival). The admin view counts them as unmatched.

## QA findings (found in my QA review rounds, all fixed with regression tests)

After the first build passed its unit tests, I ran QA rounds: running the service end to end, attacking every
endpoint with malformed input, and reviewing how it behaves behind Render's proxy and on a public URL.

| # | Found | Impact before the fix | Fix |
|---|---|---|---|
| 1 | No API rate limiting, though `metadata.json` documents a 10 req/s limit | Unbounded load from any client | Token bucket per tenant + client, 429 with `Retry-After` |
| 2 | A non-string `care_manager` in an export crashed ingest | 500, and the whole file was lost | Free-text fields coerced; the file loads |
| 3 | An object in `care_manager` or `notes` on `POST /outcomes` | 500 | 422 with a clear message; `notes` capped at 2,000 chars |
| 4 | `POST /outcomes` without `mbr_id` | 404 "member '' not found" | 422 "mbr_id is required" |
| 5 | Junk gap codes such as `[1, null]` | Stored as fake measures `"1"` and `"NONE"` | Dropped and flagged `invalid_gap_codes_dropped` |
| 6 | Claim note spelled `" Closes_Gap "` | Gap stayed open; spelling variants made duplicate claims | Note normalised before matching and hashing |
| 7 | Worklist `?as_of=…+00:00` | 422 (`+` arrives as a space) | Accepted |
| 8 | Evening contact in Central time on the snapshot day | Wrongly quarantined as "after the snapshot" | Compared on the contact's local date |
| 9 | Opt-out by phone, then a lagging vendor snapshot saying `N` | **Member became contactable again (compliance)** | Opt-outs we record are sticky |
| 10 | Forged first `X-Forwarded-For` entry behind the proxy | Rate limit bypassed | Client IP read from the right |
| 11 | Anonymous `POST /ingest` on a public deployment | Anyone could overwrite members | Optional `INGEST_API_KEY` guards writes |
| 12 | Unbounded request bodies | A huge upload could exhaust the 512 MB free instance | 413 above `MAX_BODY_BYTES` |
| 13 | Admin worklist links not URL-encoded | Links with spaces relied on browser leniency | Encoded |

## Choices

- **Framework:** FastAPI on uvicorn.
- **Persistence:** SQLite in WAL mode, written through a single serialised transaction. Zero-ops for a one-box
  deploy, and the schema is portable to Postgres. See [ARCHITECTURE.md](ARCHITECTURE.md) for what this gives up.
- **Auth:** optional static API keys mapped to tenants (`API_KEYS`). A key for one tenant gets 403 on another.
  Ops endpoints are open and expose no PHI.
- **Logs:** one JSON line per request (`request_id`, route template, status, duration) plus ingest and outcome events.

## Cut list

- Pulling straight from the vendor API (pagination, 429 / Retry-After handling). The service ingests the files
  instead, through the seed or `POST /ingest`.
- A queue or async ingest worker. Ingest is synchronous per file. See the architecture note.
- Probabilistic or fuzzy identity matching. Not needed here because `mbr_id` is unique and stable.
- Rotating real auth (OIDC/JWT), per-user care-manager scoping.
- The shared-Redis rate limiter, gateway and load balancer from the proposed scaling approach (designed, not built),
  and per-route costs (e.g. ingest weighted higher).
- Replaying dead letters after a fix; retention and PHI-redaction policy for logs and the audit trail.
- Worklist pagination with stable cursors, and an "attempts this week" cap.
- Migrations tooling (the schema is `CREATE IF NOT EXISTS`).
- v2: a re-consent path for opt-outs, an identity-review queue for `name_changed_across_sources`, and a hard v1 cut-off (old v1 files can still be replayed on purpose).

## Deploy (Render) and where the database lives

The service uses **SQLite**: a single file at `DB_PATH` (default `var/golden.db`, inside the app folder). Render
runs it like any other process; nothing extra needs provisioning. The admin page shows the database path, its
size and the `DB_PERSISTENT` label.

| Setup | What happens to the DB | Cost |
|---|---|---|
| **Free web service** (current) | The filesystem is ephemeral: the file is wiped on every redeploy and restart, and when a free service spins down after 15 min idle. On the next boot the service **re-ingests the four exports automatically**. Because ingest is idempotent and order-independent, the golden records come back **identical** every time. **Logged outcomes, the audit trail and dead letters are lost.** The first request after spin-down takes about 1 minute. | $0 |
| **Paid instance + persistent disk** | Attach a disk (e.g. mount path `/var/data`) and set `DB_PATH=/var/data/golden.db`. Everything survives deploys and restarts; Render snapshots the disk every 24 h. A disk limits the service to one instance and turns off zero-downtime deploys. | Starter instance plus disk |
| **Render Postgres** | Not implemented. It would need a Postgres adapter for `db.py`. The free Postgres tier expires after 30 days (1 GB, no backups), so it's only a step up on a paid plan. See ARCHITECTURE.md. | Paid plan |

For this submission the free tier is enough: health, readiness, admin, lookup, search, worklist and
`POST /outcomes` all work, and idempotency holds within an instance's lifetime. Reviewers should know that
outcomes reset when the instance restarts.

Python runtime settings: build `pip install -r requirements.txt`, start
`uvicorn app.main:app --host 0.0.0.0 --port $PORT`, env `PYTHON_VERSION=3.12.8` and `TRUST_PROXY=true`
(so the rate limiter sees the real client IP behind Render's proxy), health check `/healthz`.
Or use the Docker runtime with the included Dockerfile and `render.yaml`.
