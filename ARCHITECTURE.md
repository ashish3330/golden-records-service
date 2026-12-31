# Scaling to 5M records per tenant: proposed approach

Today everything runs in one process on SQLite. At 5M members per tenant I would split it into parts that
scale horizontally.

**Edge.** An API gateway terminates TLS and checks API keys. A load balancer spreads requests across API
replicas. Replicas are stateless, so I add more. The rate limit moves from in-memory buckets to a
**shared Redis**: each request runs one atomic Lua script that refills and takes a token for its tenant + API
key, so the limit holds across every instance. If Redis is down, replicas fall back to local buckets.

**Queue.** `POST /ingest` only stores the raw file in object storage, records its hash and queues one message
per page on Kafka or SQS FIFO, partitioned by tenant + member ID.
Updates for one member always reach the same worker, so two workers never rebuild the same member.

**Backpressure.** Workers pull bounded batches (~1,000 records) and acknowledge only after the database commit,
so a crash means redelivery. Writes are "insert if this content hash is new", so redelivery is harmless.
In-flight batches are capped per tenant so one 5M backfill can't starve others. When queue lag or DB latency
passes a limit, the gateway returns 429 with Retry-After. Poison records go to a dead-letter queue.

**Store.** Postgres, partitioned by tenant, with indexes on care manager and open gap and the priority stored as
a column, so a worklist is an indexed query. Rebuilds stay per member, so cost follows what changed.

**What SQLite gives up.** One writer, one disk, no replicas, and search filtering in Python, so it can't sit
behind a load balancer. Postgres and Redis cost the zero-setup deploy: connections, partitions, migrations and
two more systems to run. Snapshot history also needs periodic compaction.
