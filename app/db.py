"""SQLite persistence. One file, WAL mode, schema created on startup."""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_files (
    tenant_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    filename TEXT,
    kind TEXT NOT NULL,
    records_total INTEGER NOT NULL,
    records_new INTEGER NOT NULL,
    records_rejected INTEGER NOT NULL,
    members_changed INTEGER NOT NULL,
    ingested_at TEXT NOT NULL,
    replays INTEGER NOT NULL DEFAULT 0,
    last_replayed_at TEXT,
    PRIMARY KEY (tenant_id, sha256)
);

-- Every distinct member record we have ever seen, keyed by content hash.
-- The golden record is a pure fold over these + claims + outcomes.
CREATE TABLE IF NOT EXISTS member_observations (
    tenant_id TEXT NOT NULL,
    mbr_id TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    as_of TEXT NOT NULL,
    record_json TEXT NOT NULL,
    source_file TEXT,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, mbr_id, record_hash)
);

CREATE TABLE IF NOT EXISTS claims (
    tenant_id TEXT NOT NULL,
    claim_key TEXT NOT NULL,
    mbr_id TEXT NOT NULL,
    code TEXT NOT NULL,
    service_date TEXT NOT NULL,
    received_date TEXT,
    note TEXT,
    source_file TEXT,
    first_seen_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, claim_key)
);
CREATE INDEX IF NOT EXISTS ix_claims_member ON claims (tenant_id, mbr_id);

CREATE TABLE IF NOT EXISTS outcomes (
    tenant_id TEXT NOT NULL,
    outcome_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    mbr_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    contacted_at TEXT NOT NULL,
    care_manager TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, outcome_id),
    UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS ix_outcomes_member ON outcomes (tenant_id, mbr_id);

-- Materialised golden record (rebuilt per member from the tables above).
CREATE TABLE IF NOT EXISTS members (
    tenant_id TEXT NOT NULL,
    mbr_id TEXT NOT NULL,
    care_manager TEXT,
    golden_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, mbr_id)
);
CREATE INDEX IF NOT EXISTS ix_members_cm ON members (tenant_id, care_manager);

CREATE TABLE IF NOT EXISTS dead_letters (
    tenant_id TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    record_json TEXT NOT NULL,
    source_file TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, record_hash, reason)
);

CREATE TABLE IF NOT EXISTS merge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    mbr_id TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    cause TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_member ON merge_audit (tenant_id, mbr_id);
"""

_write_lock = threading.Lock()


class Database:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._local = threading.local()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(ingest_files)")}
            for col, ddl in (("replays", "INTEGER NOT NULL DEFAULT 0"), ("last_replayed_at", "TEXT")):
                if col not in cols:  # forward-migrate databases created before these columns existed
                    conn.execute(f"ALTER TABLE ingest_files ADD COLUMN {col} {ddl}")

    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialised write transaction (process lock + BEGIN IMMEDIATE)."""
        conn = self.connect()
        with _write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def ping(self) -> bool:
        try:
            self.connect().execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
