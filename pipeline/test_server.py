# -*- coding: utf-8 -*-
"""End-to-end checks for the web server: upload -> review -> compute -> report.

Runs against a throwaway DATA_DIR so nothing touches ./data or the merchant
memory in the repository.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CSV = (
    "Date,Unique Id,Tran Type,Cheque Number,Payee,Memo,Amount\n"
    "2026/06/02,1,D/C,,ACME NZ LTD,SALARY,3200.00\n"
    "2026/06/16,2,D/C,,ACME NZ LTD,SALARY,3200.00\n"
    "2026/06/03,3,EFTPOS,,PAK N SAVE GLENFIELD,,-152.40\n"
    "2026/06/10,4,EFTPOS,,PAK N SAVE GLENFIELD,,-98.10\n"
    "2026/06/05,5,D/D,,MERIDIAN ENERGY,,-180.00\n"
).encode()


@pytest.fixture()
def client(monkeypatch):
    from fastapi.testclient import TestClient

    tmp = tempfile.TemporaryDirectory()
    monkeypatch.setenv("DATA_DIR", tmp.name)
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.delenv("MERCHANT_MEMORY_PATH", raising=False)
    from assessor import server

    yield TestClient(server.app), Path(tmp.name)
    tmp.cleanup()


def _upload(c):
    response = c.post(
        "/api/assessments",
        data={"assessment_date": "2026-07-01"},
        files=[("files", ("ASB-export.csv", CSV, "text/csv"))],
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_full_flow_from_upload_to_report(client):
    c, data = client
    assert c.get("/healthz").json() == {"status": "ok"}
    meta = c.get("/api/meta").json()
    assert any("utilities" in g["categories"] for g in meta["category_groups"])

    batch = _upload(c)
    assert batch["transaction_count"] == 5
    merchants = {(r["merchant"], r["direction"]) for r in batch["worklist"]}
    assert ("PAK N SAVE GLENFIELD", "outflow") in merchants or ("PAK N SAVE", "outflow") in merchants

    worklist = {r["merchant"]: r for r in batch["worklist"]}
    salary = next(m for m in worklist if "ACME" in m)
    power = next(m for m in worklist if "MERIDIAN" in m)
    shop = next(m for m in worklist if "PAK N SAVE" in m)
    saved = c.post(
        f"/api/batches/{batch['batch_id']}/classifications",
        json={"classifications": [
            {"merchant": salary, "direction": "inflow", "category": "salary_wages"},
            {"merchant": power, "direction": "outflow", "category": "utilities", "utility_type": "power"},
            {"merchant": shop, "direction": "outflow", "category": "food_grocery_clothing_personal_care"},
        ]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["total"] == 3

    again = c.get(f"/api/batches/{batch['batch_id']}").json()
    assert all(r["saved"] for r in again["worklist"]), "saved decisions come back with the batch"

    summary = c.post(f"/api/batches/{batch['batch_id']}/summary").json()
    assert summary["audit"]["join_miss_rows"] == 0
    assert summary["recommended_monthly_living"] > 0
    assert "part2" not in summary, "the page gets the slim summary"

    report = c.post(
        f"/api/summaries/{summary['summary_id']}/report",
        json={"format": "both", "commentary": "Stable salary.", "remember": True},
    ).json()
    kinds = sorted(f["format"] for f in report["files"])
    assert kinds == ["html", "xlsx"]
    for f in report["files"]:
        download = c.get(f["download_url"])
        assert download.status_code == 200 and len(download.content) == f["size_bytes"]

    memory = json.loads((data / "merchant_memory.json").read_text(encoding="utf-8"))
    keys = {e["key"] for e in memory["entries"]}
    assert any("MERIDIAN" in k for k in keys), "a public brand is remembered"
    assert not any("ACME" in k for k in keys), "the applicant's employer is not"


def test_bad_inputs_are_refused_with_reasons(client):
    c, _ = client
    r = c.post("/api/assessments", data={"assessment_date": "2026-07-01"},
               files=[("files", ("x.txt", b"hello", "text/plain"))])
    assert r.status_code == 422 and "unsupported" in r.text
    assert c.get("/api/batches/not-an-id").status_code == 422
    assert c.get("/api/batches/00000000T000000-0000000000000000").status_code == 404
    batch = _upload(c)
    r = c.post(f"/api/batches/{batch['batch_id']}/classifications",
               json={"classifications": [{"merchant": "X", "direction": "outflow", "category": "made_up"}]})
    assert r.status_code == 422 and "not a category" in r.text
    assert c.get("/reports/..%2F..%2Fsecrets").status_code in {404, 422}


def test_password_protects_everything_but_health(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("APP_PASSWORD", "s3cret")
    assert c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/", auth=("assessor", "s3cret")).status_code == 200
    assert c.get("/", auth=("assessor", "wrong")).status_code == 401
