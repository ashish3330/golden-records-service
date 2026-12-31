**Stack:** FastAPI and SQLite (WAL mode), Docker. Optional API keys scoped to a tenant. JSON logs. 72 unit tests plus a 40-check end-to-end script.

**Merge and idempotency.** Every input (member record, claim, outcome) is stored once, keyed by its content hash.
Records are canonicalised first: gaps sorted, strings trimmed. The golden record is a pure fold over everything
stored for a member, so replaying a file inserts nothing and changes nothing. Whole files are also deduplicated
by hash. Ordering is by event time: snapshot_date for snapshots, service_date for claims, UTC contact time for
contacts. Results are identical whatever order the files arrive in, and tests check this across permutations of
the real files. `POST /outcomes` requires an Idempotency-Key. The same key with the same body returns the original
outcome; a different body returns 409. 30 concurrent retries store exactly one row.

**Assumptions (kickoff rules):**
- Opt-out values Y/TRUE/1 mean opted out and N/0/no mean contactable. Blank or unknown means do not contact.
- Any deceased_date excludes the member permanently.
- Risk tier 4 is the highest risk.
- Priority = risk×100 + open gaps×40 + days since contact (capped at 60).
- Members contacted in the last 2 days are held back. Members with no valid phone sort last.
- Only `closes_gap` claims close gaps; a claim on the same day as the snapshot beats the snapshot.

**Data issues found:**
1. Opt-out comes in 7 spellings; 17 are blank. Normalised, and blank is treated as unknown (not contactable).
2. 5 invalid phones (truncated, 000-000-0000, N/A, 7 digits, empty). Nulled and flagged; the member is kept.
   A bad phone never overwrites a good one.
3. Mixed time zones (Z, -05:00, -06:00). Converted to UTC before comparing.
4. 2 contacts dated after the snapshot (both exactly 06:00Z). Quarantined and flagged, not trusted.
5. The same gaps in different orders. Sorted, so replays hash the same.
6. 4 claims dated after the snapshot close CBP or EED gaps the snapshot still shows open. Applied by event
   time. Informational claims (FLU, AWV) don't touch gaps.
7. Phones shared by up to 6 members, so matching uses mbr_id only.

Invalid records go to the dead letters with a reason. Claims for members not seen yet are kept and applied
when the member arrives.

**Extras:** metrics endpoint, dead letters, a field-level merge audit trail, and a per-client token-bucket rate
limiter (429 with Retry-After; health checks exempt).

**Cut list:** pulling from the live vendor API, an async queue worker, fuzzy identity matching, OIDC auth,
distributed (Redis) rate limiting, dead-letter replay, worklist cursor pagination, migrations tooling.

**Scaling to 5M per tenant (summary of ARCHITECTURE.md):**
- Raw files go to object storage, with one message per page on a queue partitioned by tenant and mbr_id, so
  rebuilds of the same member never race.
- Consumers pull bounded batches, commit after the DB commit, and cap in-flight work per tenant.
- When lag or latency crosses a threshold, ingest returns 429 to slow producers.
- The store moves to Postgres partitioned by tenant, with a stored priority column.
- What SQLite gives up: a single writer, no replicas, scans in Python. Postgres costs ops effort, and the
  observation log needs compaction.

**AI usage:** Claude Code profiled the data, scaffolded the service and drafted the tests and docs. I rejected
the first "finished" build because it had no rate limiting despite the documented 10 req/s vendor limit, and had
a token bucket added. I also had the service run end to end and fuzzed, which exposed bugs (e.g. a 500 on a
non-string care_manager) that I had Claude fix with regression tests. I set the scope, reviewed the changes,
chose the deployment and decided the scaling approach.
