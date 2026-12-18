# -*- coding: utf-8 -*-
"""Web server for the statement assessor.

One process serves the review page and its JSON API:

  upload statements -> local extraction -> review worklist (merchant memory
  pre-fills what it knows) -> save decisions -> compute_summary -> render the
  Excel / HTML report -> optionally teach merchant memory the confirmed brands.

No cloud service is called. Every figure still comes from compute_summary;
the page only records what kind of payment each merchant is.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(REPO))

import compute_summary as calc  # noqa: E402
from extract_normalize import (  # noqa: E402
    BatchNotFound,
    ExtractionError,
    STATEMENT_SUFFIXES,
    data_dir,
    extract_and_normalize,
    load_batch,
    merge_classifications,
    publish_report,
    report_path,
    store_batch,
    stored_classifications,
    validate_batch_id,
)
from render_html import build_report_artifacts  # noqa: E402

SCHEMA_PATH = REPO / "schemas" / "classification.schema.json"
WEB_DIR = REPO / "web"
SEED_MEMORY = ROOT / "merchant_memory.json"
MAX_FILES = 40


# ---------------------------------------------------------------------------
# Merchant memory lives on the data volume so confirmed brands survive deploys.
# The copy in the repository is only the seed for a fresh volume.


def memory_path() -> Path:
    configured = os.environ.get("MERCHANT_MEMORY_PATH")
    return Path(configured) if configured else data_dir() / "merchant_memory.json"


def _activate_memory() -> Path:
    path = memory_path()
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        if SEED_MEMORY.is_file():
            shutil.copyfile(SEED_MEMORY, path)
    calc.MERCHANT_MEMORY_PATH = path
    calc.load_merchant_memory.cache_clear()
    return path


def remember_confirmed(canonical: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    """Add this run's confirmed public brands to merchant memory.

    The builder keeps public outflow brands only and drops anything that
    describes the applicant (people, employers, side-business payers), so a
    reviewed file teaches the next one without carrying its applicant along.
    A later decision for the same merchant replaces the earlier one.
    """
    from pipeline.build_merchant_memory import build

    path = _activate_memory()
    learned = build(canonical, summary, f"reviewed run {summary.get('assessment_date') or ''}".strip())
    current = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"version": 1, "entries": []}
    by_key = {(e.get("key"), e.get("direction")): e for e in current.get("entries") or []}
    added = replaced = 0
    for entry in learned["entries"]:
        key = (entry["key"], entry["direction"])
        if key in by_key:
            replaced += 1
        else:
            added += 1
        by_key[key] = entry
    current["entries"] = sorted(by_key.values(), key=lambda e: (e.get("key") or "", e.get("direction") or ""))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)
    calc.load_merchant_memory.cache_clear()
    return {
        "added": added,
        "replaced": replaced,
        "total": len(current["entries"]),
        "skipped_as_applicant_specific": learned["applicant_specific_skipped_count"],
    }


# ---------------------------------------------------------------------------
# Payload helpers (kept from the original HTTP tools; covered by
# pipeline/test_batch_store.py).


def _as_classification_payload(raw):
    """Accept either {classifications:[...]} or a bare list of entries."""
    if raw is None:
        return {}
    if isinstance(raw, list):
        return {"classifications": raw}
    if isinstance(raw, dict):
        return raw
    raise ValueError(
        "classifications must be an object {assessment_date, classifications:[...]} "
        f"or a list of entries, not {type(raw).__name__}"
    )


def _check_not_truncated(canonical: dict, classifications) -> None:
    """Reject a payload that arrived cut in half, and say so in those words."""
    rows = canonical.get("transactions")
    if isinstance(rows, list):
        for i, row in enumerate(rows):
            if row is None or not isinstance(row, dict):
                raise ValueError(
                    f"canonical.transactions[{i}] is {row!r}, so this request body was "
                    f"truncated in transit ({len(rows)} rows arrived). Do not resend the "
                    "canonical batch: pass the batch_id the upload returned instead."
                )

    classifications = _as_classification_payload(classifications)
    items = classifications.get("classifications")
    if isinstance(items, list):
        for i, item in enumerate(items):
            if item is None or not isinstance(item, dict):
                raise ValueError(
                    f"classifications[{i}] is {item!r}, so this request body was truncated "
                    f"in transit ({len(items)} classifications arrived). Save in "
                    "smaller batches rather than resending this one."
                )
            if not item.get("transaction_id") and not item.get("merchant"):
                raise ValueError(
                    f"classifications[{i}] names neither a transaction_id nor a merchant: "
                    f"{sorted(item)!r}. Every classification must say what it classifies - "
                    "a `merchant` from the worklist, or a `transaction_id` for one row."
                )


def _slim_summary_for_http(summary: dict, body: dict) -> dict:
    """Drop the row arrays the page does not need. Full payload stays on summary_id."""
    if body.get("include_full_summary"):
        return summary
    arrays = (
        ("report_view", "include_report_view", "report_view_omitted", None),
        ("part2", "include_part2", "part2_omitted", "part2_row_count"),
        ("part3", "include_part3", "part3_omitted", "part3_row_count"),
        (
            "part2_calculations",
            "include_part2_calculations",
            "part2_calculations_omitted",
            "part2_calculations_row_count",
        ),
    )
    for key, flag, omitted, count_key in arrays:
        if body.get(flag):
            continue
        value = summary.pop(key, None)
        summary[omitted] = True
        if count_key:
            summary[count_key] = len(value) if isinstance(value, list) else 0
    return summary


def _check_summary_intact(summary: dict) -> None:
    """Catch a summary that was abbreviated on the way in."""
    for key in ("part1", "part2", "part2_calculations", "part3", "part4", "income"):
        rows = summary.get(key)
        if not isinstance(rows, list):
            continue
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(
                    f"summary.{key}[{i}] is {row!r}, not a row. The summary was "
                    "abbreviated instead of sent whole. Do not resend the summary: "
                    "pass the `summary_id` that compute_summary returned."
                )


# ---------------------------------------------------------------------------
# Review worklist


def _nz_today() -> str:
    return datetime.now(ZoneInfo("Pacific/Auckland")).date().isoformat()


def _schema_enum(name: str) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return list(schema["$defs"][name]["enum"])


def _category_groups() -> list[dict[str, Any]]:
    categories = _schema_enum("category")
    groups = [
        ("Living expenses", [c for c in categories if c in calc.RECOMMENDED or c in calc.SAVINGS_GIVING or c == "one_off"]),
        ("Income", [c for c in categories if c in calc.INCOME]),
        ("Excluded from living", [c for c in categories if c in calc.EXCLUSIONS]),
    ]
    placed = {c for _, members in groups for c in members}
    groups.append(("Needs a person", [c for c in categories if c not in placed]))
    return [{"label": label, "categories": members} for label, members in groups if members]


def _suggestion(txn: dict[str, Any], memory: dict) -> dict[str, Any] | None:
    for source, finder in (
        ("memory", lambda t: calc.memory_classification(t, memory)),
        ("payer_name", calc.payer_classification),
        ("pattern", calc.obvious_unclear_classification),
    ):
        found = finder(txn)
        if found and found.get("category") not in {None, "unclear"}:
            return {
                "source": source,
                "category": found["category"],
                "is_business": found.get("is_business") or "no",
                "utility_type": found.get("utility_type"),
                "insurance_type": found.get("insurance_type"),
                "reason": found.get("reason") or "",
            }
    return None


def review_worklist(batch: dict[str, Any], saved: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per merchant and direction, biggest money first.

    `suggestion` is what memory or a name pattern would decide on its own;
    `saved` is what a reviewer already chose for this batch.
    """
    from statistics import median

    _activate_memory()
    memory = calc.load_merchant_memory()
    saved_by_key = {
        (str(r.get("merchant") or "").upper(), str(r.get("direction") or "")): r
        for r in saved
        if r.get("merchant")
    }
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for txn in batch.get("transactions") or []:
        direction = txn.get("direction") or "info"
        if direction == "info":
            continue
        merchant = str(txn.get("merchant_normalized") or "").upper().strip()
        if not merchant:
            merchant = str(txn.get("description") or "").upper().strip()[:60]
        groups.setdefault((merchant, direction), []).append(txn)

    rows = []
    for (merchant, direction), txns in groups.items():
        amounts = [abs(float(t.get("amount") or 0)) for t in txns]
        dates = sorted(str(t.get("date") or "") for t in txns)
        rows.append(
            {
                "merchant": merchant,
                "direction": direction,
                "occurrences": len(txns),
                "total_amount": round(sum(amounts), 2),
                "median_amount": round(median(amounts), 2) if amounts else 0.0,
                "first_date": dates[0] if dates else None,
                "last_date": dates[-1] if dates else None,
                "sample_description": str(txns[0].get("description") or "")[:80],
                "suggestion": _suggestion(txns[0], memory),
                "saved": saved_by_key.get((merchant, direction)),
            }
        )
    rows.sort(key=lambda r: -r["total_amount"])
    return rows


def _clean_decision(row: dict[str, Any]) -> dict[str, Any]:
    """A reviewer decision in the shape compute_summary reads."""
    categories = set(_schema_enum("category"))
    merchant = str(row.get("merchant") or "").strip()
    direction = str(row.get("direction") or "").strip()
    category = str(row.get("category") or "").strip()
    if not merchant:
        raise ValueError("every decision needs the worklist merchant")
    if direction not in {"inflow", "outflow"}:
        raise ValueError(f"{merchant}: direction must be inflow or outflow")
    if category not in categories:
        raise ValueError(f"{merchant}: {category!r} is not a category in the schema")
    is_business = str(row.get("is_business") or "no")
    if is_business not in {"yes", "no", "review"}:
        raise ValueError(f"{merchant}: is_business must be yes, no or review")
    out: dict[str, Any] = {
        "merchant": merchant,
        "direction": direction,
        "category": category,
        "include_in_living_expenses": calc.effective_include(category, direction, True)
        and is_business != "yes",
        "is_business": is_business,
        "confidence": 1.0,
        "reason": (str(row.get("reason") or "").strip() or "reviewer decision")[:400],
    }
    if category == "utilities" and row.get("utility_type"):
        out["utility_type"] = str(row["utility_type"])
    if category == "insurance" and row.get("insurance_type"):
        out["insurance_type"] = str(row["insurance_type"])
    if category in calc.INCOME_TYPES:
        out["income_type"] = category
    return out


# ---------------------------------------------------------------------------
# App

app = FastAPI(title="Statement assessor", docs_url=None, redoc_url=None)


@app.middleware("http")
async def _require_password(request: Request, call_next):
    """HTTP Basic auth when APP_PASSWORD is set; /healthz stays open for Fly."""
    password = os.environ.get("APP_PASSWORD")
    if password and request.url.path != "/healthz":
        expected = "Basic " + base64.b64encode(f"assessor:{password}".encode()).decode()
        given = request.headers.get("authorization") or ""
        if not secrets.compare_digest(given.encode(), expected.encode()):
            return Response(
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="assessor"'},
            )
    return await call_next(request)


def _error(exc: Exception) -> JSONResponse:
    status = 404 if isinstance(exc, BatchNotFound) else 422 if isinstance(exc, (ExtractionError, ValueError)) else 500
    return JSONResponse({"error": str(exc)}, status_code=status)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/guide")
def guide() -> Response:
    text = (REPO / "docs" / "classification-guide.md").read_text(encoding="utf-8")
    return Response(text, media_type="text/plain; charset=utf-8")


@app.get("/api/meta")
def meta() -> dict:
    return {
        "today": _nz_today(),
        "category_groups": _category_groups(),
        "utility_types": _schema_enum("utility_type"),
        "insurance_types": _schema_enum("insurance_type"),
        "accepted_files": list(STATEMENT_SUFFIXES),
    }


@app.post("/api/assessments")
async def create_assessment(
    files: list[UploadFile] = File(...),
    assessment_date: str = Form(""),
):
    try:
        if len(files) > MAX_FILES:
            raise ValueError(f"upload at most {MAX_FILES} files at once")
        date_text = (assessment_date or _nz_today()).strip()
        datetime.strptime(date_text, "%Y-%m-%d")
        uploaded = [(f.filename or "unnamed", await f.read()) for f in files]
        batch = extract_and_normalize(uploaded, date_text)
        if not batch["transactions"]:
            return JSONResponse(
                {"error": "no file could be read", "errors": batch["errors"]}, status_code=422
            )
        batch_id = store_batch(batch)
        return _batch_view(batch_id, batch)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


def _batch_view(batch_id: str, batch: dict[str, Any]) -> dict[str, Any]:
    saved = stored_classifications(batch_id)
    return {
        "batch_id": batch_id,
        "assessment_date": batch.get("assessment_date"),
        "accounts": batch.get("accounts") or [],
        "errors": batch.get("errors") or [],
        "warnings": batch.get("warnings") or [],
        "transaction_count": len(batch.get("transactions") or []),
        "worklist": review_worklist(batch, saved),
    }


@app.get("/api/batches/{batch_id}")
def get_batch(batch_id: str):
    try:
        batch_id = validate_batch_id(batch_id)
        return _batch_view(batch_id, load_batch(batch_id))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@app.post("/api/batches/{batch_id}/classifications")
async def save_classifications(batch_id: str, request: Request):
    try:
        batch_id = validate_batch_id(batch_id)
        load_batch(batch_id)
        body = _as_classification_payload(await request.json())
        rows = [_clean_decision(r) for r in body.get("classifications") or []]
        _, stats = merge_classifications(batch_id, rows)
        return {"status": "saved", **stats}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@app.post("/api/batches/{batch_id}/summary")
async def summarise(batch_id: str, request: Request):
    try:
        batch_id = validate_batch_id(batch_id)
        canonical = load_batch(batch_id)
        body = await request.json() if (await request.body()) else {}
        classifications = {
            "assessment_date": canonical.get("assessment_date"),
            "classifications": stored_classifications(batch_id),
        }
        _check_not_truncated(canonical, classifications)
        _activate_memory()
        summary = calc.compute_summary(canonical, classifications)
        summary["batch_id"] = batch_id
        summary["summary_id"] = store_batch(summary)
        return _slim_summary_for_http(summary, body or {})
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@app.post("/api/summaries/{summary_id}/report")
async def render(summary_id: str, request: Request):
    try:
        summary = load_batch(validate_batch_id(summary_id))
        _check_summary_intact(summary)
        body = await request.json() if (await request.body()) else {}
        commentary = str(body.get("commentary") or "").strip()
        if commentary:
            notes = summary.setdefault("part5", {}).setdefault("underwriter_notes", [])
            notes.append({"topic": "Assessor commentary", "note": commentary[:4000], "requires_signoff": False})
        fmt = body.get("format") or "both"
        artifacts = build_report_artifacts(summary, body.get("applicant"), fmt, body.get("filename"))
        published = [dict(publish_report(a["content"], a["filename"], a["content_type"]), format=a["kind"]) for a in artifacts]
        learned = None
        if body.get("remember") and summary.get("batch_id"):
            learned = remember_confirmed(load_batch(summary["batch_id"]), summary)
        return {"status": "ok", "files": published, "memory": learned}
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@app.get("/reports/{stored_as}")
def download_report(stored_as: str):
    try:
        path = report_path(stored_as)
    except Exception as exc:  # noqa: BLE001
        return _error(exc)
    return FileResponse(path, filename=stored_as.split("-", 1)[1])


def main() -> None:  # pragma: no cover - process entry point
    import uvicorn

    _activate_memory()
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":  # pragma: no cover
    main()
