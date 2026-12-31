import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data"

from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402


def load(name: str):
    return json.loads((DATA / name).read_text())


@pytest.fixture
def db(tmp_path):
    return Database(str(tmp_path / "t.db"))


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "api.db"), seed_dir=str(DATA), seed_tenant="lcpa", api_keys="")
    with TestClient(app) as c:
        yield c


def member(mbr_id="SYN-M-000001", **over):
    base = {
        "mbr_id": mbr_id, "first_name": "Test", "last_name": "Member", "sex": "F", "birth_year": 1950,
        "preferred_language": "en", "phone": "(585) 555-0123", "care_manager": "Alvarez R.", "risk_tier": 2,
        "open_gaps": ["CBP", "EED"], "last_contact_at": None, "last_contact_outcome": None,
        "outreach_opt_out": "N", "deceased_date": None,
    }
    base.update(over)
    return base


def page(snapshot_date, *members, page_no=1):
    return {"snapshot_date": snapshot_date, "page": page_no, "page_size": 50, "total_pages": 1,
            "next_page": None, "data": list(members)}


def claims(*rows):
    return {"data": list(rows)}
