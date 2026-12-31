# Scaling to 5M records per tenant

Today ingest runs inside the request. At 5M per tenant I would split it up.

**Queue.** `POST /ingest` (or a poller calling the vendor API, honouring its 429s) would only save the raw file to
object storage, note its hash and put one message per page on a queue: Kafka, or SQS FIFO on AWS. I'd partition by
tenant + member ID so all updates for one member land on the same consumer. Two workers never rebuild the same
member at once, so I don't need a global lock.

**Backpressure.** Workers pull a bounded batch (around 1,000 records) and acknowledge it only after the database
commit, so a crash just means redelivery. Every write is already "insert if this content hash is new", so
redelivery is harmless and I don't need exactly-once delivery. I'd cap in-flight batches per tenant so one
tenant's 5M backfill can't block another tenant's daily update. If queue lag or DB latency passes a limit, the
poller slows down and `/ingest` returns 429 with Retry-After, like the rate limiter already does. Repeatedly failing
records go to a dead-letter queue.

**Store.** I'd move to Postgres, partitioned by tenant, with indexes on care manager and open gap and the priority
score stored as a column. The worklist becomes an indexed query.
Rebuilds stay per member, so cost depends on how much changed, not on tenant size.

**What SQLite gives up.** One writer, so ingest and outcomes wait on each other. No replicas, so everything
depends on one disk. Search filters run in Python, which won't work at 5M. Postgres fixes these, but I lose the
zero-setup deploy and take on connections, partitions and migrations. The stored snapshot history also keeps
growing, so I'd need a job to compact old snapshots.
