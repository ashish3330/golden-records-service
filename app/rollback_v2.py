"""Roll back member-export v2 data without touching v1 data.

    python -m app.rollback_v2 --db var/golden.db [--tenant lcpa] [--dry-run]

Because golden records are a pure fold over stored inputs, deleting the v2 observations and rebuilding the
affected members restores exactly the pre-v2 result (claims and outcomes are kept). Pair with
INGEST_V2_ENABLED=false so v2 files are rejected until the adapter is fixed.
"""
from __future__ import annotations

import argparse
import json

from .db import Database
from .merge import rebuild_member

V2_FILTER = "json_extract(record_json, '$._schema') = '2'"


def rollback_v2(db: Database, tenant: str | None = None, dry_run: bool = False) -> dict:
    where = V2_FILTER + (" AND tenant_id = ?" if tenant else "")
    args = (tenant,) if tenant else ()
    with db.transaction() as conn:
        affected = [(r[0], r[1]) for r in conn.execute(
            f"SELECT DISTINCT tenant_id, mbr_id FROM member_observations WHERE {where}", args)]
        n_obs = conn.execute(f"SELECT COUNT(*) FROM member_observations WHERE {where}", args).fetchone()[0]
        if dry_run:
            return {"dry_run": True, "v2_records": n_obs, "members_affected": len(affected)}
        conn.execute(f"DELETE FROM member_observations WHERE {where}", args)
        removed = 0
        for t, m in affected:
            if conn.execute("SELECT 1 FROM member_observations WHERE tenant_id=? AND mbr_id=?", (t, m)).fetchone():
                rebuild_member(conn, t, m, "rollback:v2")
            else:  # member only ever existed in v2
                conn.execute("DELETE FROM members WHERE tenant_id=? AND mbr_id=?", (t, m))
                removed += 1
        conn.execute("DELETE FROM ingest_files WHERE kind = 'members_v2'" + (" AND tenant_id = ?" if tenant else ""), args)
    return {"dry_run": False, "v2_records_deleted": n_obs, "members_rebuilt": len(affected) - removed,
            "v2_only_members_removed": removed}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="var/golden.db")
    ap.add_argument("--tenant")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    print(json.dumps(rollback_v2(Database(a.db), a.tenant, a.dry_run)))
