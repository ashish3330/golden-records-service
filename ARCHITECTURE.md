# Scaling to 5M records per tenant

**Ingest path.** The API stops ingesting inline. `POST /ingest` (or a vendor poller that respects 429 and
Retry-After) writes the raw file to object storage, records `(tenant, sha256)`, and enqueues one message per page
on a partitioned queue (Kafka/Redpanda, or SQS FIFO with `MessageGroupId=tenant:hash(mbr_id)`). Partitioning by
member keeps every rebuild of a member on one consumer, so per-member rebuilds never race, and no global lock is
needed.

**Backpressure.** Consumers pull in bounded batches (say 1,000 records), commit offsets only after the DB
transaction commits, and cap in-flight batches per tenant, so one tenant's 5M backfill can't starve another tenant's
daily delta. When consumer lag or DB p95 latency crosses a threshold, the poller slows down and `POST /ingest`
returns 429 with Retry-After. Poison records go to a dead-letter topic after N retries. Replays stay safe because
every write is still `INSERT … ON CONFLICT DO NOTHING` on content keys. Exactly-once delivery isn't needed.

**Store.** Postgres, with tables partitioned by `tenant_id`. Golden rows go in typed columns plus JSONB, with
`(tenant_id, care_manager)` and `(tenant_id, open_gap)` indexes. Worklists come from a materialised priority
column, so they're served in O(page) instead of a full scan. Rebuilds stay per member (only the members touched in a
batch), so cost scales with the delta, not the tenant.

**What SQLite gives up today.** A single writer: ingest and outcomes serialise. No horizontal scale and no
replicas; the data lives on one disk with whatever durability the volume has. Search filters run in Python over
JSON, which is fine for 112 rows and not for 5M. Postgres gives up the zero-ops deploy and adds connection
management, partition maintenance and migrations. The append-only observation log also grows without bound, so
compacting superseded snapshots once a rebuild is final becomes necessary.
