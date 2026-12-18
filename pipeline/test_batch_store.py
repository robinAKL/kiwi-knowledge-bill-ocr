# -*- coding: utf-8 -*-
"""Offline checks for the canonical batch store and truncation diagnostics.

Storage goes to a throwaway DATA_DIR. What is under test is the id format,
the refusal to read anything that is not a batch, and whether a truncated
payload is reported as truncated instead of as a NoneType crash.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "assessor"))
sys.path.insert(0, str(ROOT))

# Every batch this suite writes goes to a temporary folder, never ./data.
_TMP = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP.name

import extract_normalize as E  # noqa: E402

FAILURES: list[str] = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}{(': ' + str(detail)) if detail else ''}")
    else:
        FAILURES.append(label)
        print(f"  FAIL  {label}: {detail}")


def raises(label, fn, expect_substring=""):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        ok = expect_substring.lower() in str(exc).lower()
        check(label, ok, str(exc)[:110] if ok else f"wrong message: {exc}")
        return
    check(label, False, "did not raise")


print("== batch_id format ==")
good = "68b6a1f0T0c3d5e-9f2c4a7b1d8e0f36"
check("well-formed id accepted", E.validate_batch_id(good) == good, good)
check("surrounding whitespace tolerated", E.validate_batch_id(f"  {good} ") == good)

for bad, why in [
    ("../etc/passwd", "path traversal"),
    ("client-samples", "a container name is not a batch id"),
    ("merchant_memory", "another data file is not a batch id"),
    (f"{good}/../other", "traversal appended to a valid id"),
    (f"{good}.json", "file name rather than id"),
    ("68b6a1f0T0c3d5-9f2c4a7b1d8e0f36", "one hex digit short"),
    ("68B6A1F0T0C3D5E-9F2C4A7B1D8E0F36", "uppercase"),
    ("", "empty"),
    (None, "none"),
]:
    raises(f"rejects {why}", lambda b=bad: E.validate_batch_id(b), "not a valid id")

print("\n== a generated id validates, and ids do not collide ==")
seen = set()
for _ in range(200):
    from datetime import datetime, timezone
    import os as _os

    stamp = f"{int(datetime.now(timezone.utc).timestamp()):08x}"
    bid = f"{stamp}T{_os.urandom(3).hex()}-{_os.urandom(8).hex()}"
    E.validate_batch_id(bid)
    seen.add(bid)
check("200 generated ids all valid and distinct", len(seen) == 200, len(seen))

print("\n== store/load round trip (local disk) ==")

batch = {
    "assessment_date": "2026-09-02",
    "transactions": [{"transaction_id": "a1", "amount": 4.5, "description": "PARKABLE"}],
    "accounts": [{"account_id": "b1", "period_start": "2026-05-20"}],
}
bid = E.store_batch(batch)
check("store returns a valid id", E.validate_batch_id(bid) == bid, bid)
check("round trip is byte-faithful", E.load_batch(bid) == batch)
stored = sorted(p.name for p in (Path(_TMP.name) / "batches").iterdir())
check("stored under <id>.json only", stored == [f"{bid}.json"], stored)

raises(
    "a missing batch is reported, not returned empty",
    lambda: E.load_batch("00000000T000000-0000000000000000"),
    "no stored batch",
)
raises("load validates the id too", lambda: E.load_batch("../etc"), "not a valid id")

print("\n== truncation diagnostics ==")

from assessor.server import (  # noqa: E402
    _as_classification_payload,
    _check_not_truncated,
    _check_summary_intact,
    _slim_summary_for_http,
)

good_canon = {"transactions": [{"transaction_id": "a1"}, {"transaction_id": "a2"}]}
good_cls = {"classifications": [{"transaction_id": "a1", "category": "transport"}]}
try:
    _check_not_truncated(good_canon, good_cls)
    check("a healthy payload passes", True)
except Exception as exc:  # noqa: BLE001
    check("a healthy payload passes", False, exc)

# This is robin's actual failure: seven rows then a null.
raises(
    "trailing null in transactions is called truncation",
    lambda: _check_not_truncated(
        {"transactions": [{"transaction_id": "a1"}, None]}, good_cls
    ),
    "truncated in transit",
)
raises(
    "the message names the batch_id remedy",
    lambda: _check_not_truncated(
        {"transactions": [{"transaction_id": "a1"}, None]}, good_cls
    ),
    "pass the batch_id",
)
raises(
    "null inside classifications is caught too",
    lambda: _check_not_truncated(good_canon, {"classifications": [None]}),
    "truncated in transit",
)
raises(
    "a classification naming neither row nor merchant is caught",
    lambda: _check_not_truncated(
        good_canon, {"classifications": [{"category": "transport"}]}
    ),
    "neither a transaction_id nor a merchant",
)
# Regression: the truncation guard must not reject the merchant-keyed shape it
# was written before. It demanded transaction_id on every entry, which would
# have rejected every worklist classification the moment both shipped together.
try:
    _check_not_truncated(
        good_canon, {"classifications": [{"merchant": "FU MARKET", "category": "food"}]}
    )
    check("a merchant-keyed classification is accepted", True)
except Exception as exc:  # noqa: BLE001
    check("a merchant-keyed classification is accepted", False, exc)

# A caller posted the bare array, not {classifications:[...]}.
# The next .get used to raise "'list' object has no attribute 'get'".
wrapped = _as_classification_payload(
    [{"merchant": "ATOM DATA NZ LIMITED", "category": "salary_wages"}]
)
check(
    "a bare list becomes the documented object",
    wrapped == {
        "classifications": [
            {"merchant": "ATOM DATA NZ LIMITED", "category": "salary_wages"}
        ]
    },
    wrapped,
)
check(
    "an object is left alone",
    _as_classification_payload(good_cls) == good_cls,
)
check("None becomes empty object", _as_classification_payload(None) == {})
try:
    _check_not_truncated(
        good_canon,
        [{"merchant": "ATOM DATA NZ LIMITED", "category": "salary_wages"}],
    )
    check("truncation guard accepts a bare list", True)
except Exception as exc:  # noqa: BLE001
    check("truncation guard accepts a bare list", False, exc)
raises(
    "null inside a bare list is still called truncation",
    lambda: _check_not_truncated(good_canon, [None]),
    "truncated in transit",
)



print("\n== classification worklist ==")
wl_batch = {
    "transactions": [
        {"transaction_id": "t1", "merchant_normalized": "FU MARKET", "amount": 20.0,
         "direction": "outflow", "date": "2026-06-27", "description": "FU MARKET 483561 ****** 7996"},
        {"transaction_id": "t2", "merchant_normalized": "FU MARKET", "amount": 40.0,
         "direction": "outflow", "date": "2026-07-04", "description": "FU MARKET 483561 ****** 7996"},
        {"transaction_id": "t3", "merchant_normalized": "OPENING BALANCE", "amount": 0.0,
         "direction": "info", "date": "2026-06-01", "description": "Opening Balance"},
        {"transaction_id": "t4", "merchant_normalized": "ACME PAY", "amount": 5000.0,
         "direction": "inflow", "date": "2026-06-15", "description": "DIRECT CREDIT ACME"},
    ]
}
wl = E.classification_worklist(wl_batch)
by = {e["merchant"]: e for e in wl}
check("info rows are not put to the model", "OPENING BALANCE" not in by, sorted(by))
check("one entry per merchant, not per row", len(wl) == 2, len(wl))
check("repeat visits collapse to one question", by["FU MARKET"]["occurrences"] == 2)
check("total spend is summed", by["FU MARKET"]["total_amount"] == 60.0)
check("median is reported", by["FU MARKET"]["median_amount"] == 30.0)
check("date span is reported", by["FU MARKET"]["first_date"] == "2026-06-27")
check("direction carried", by["ACME PAY"]["direction"] == "inflow")
check("biggest spend sorts first", wl[0]["merchant"] == "ACME PAY", wl[0]["merchant"])

print("\n== merchant-level classification fans out to every row ==")
sys.path.insert(0, str(ROOT / "assessor"))
from compute_summary import _index_classifications  # noqa: E402

txns = wl_batch["transactions"]
idx = _index_classifications(
    {"classifications": [{"merchant": "FU MARKET", "category": "food_grocery_clothing_personal_care",
                          "include_in_living_expenses": True}]},
    txns,
)
check("both Fu Market rows get the category", 
      idx.get("t1", {}).get("category") == "food_grocery_clothing_personal_care"
      and idx.get("t2", {}).get("category") == "food_grocery_clothing_personal_care")
check("an unclassified merchant stays unclassified", "t4" not in idx, sorted(idx))

idx2 = _index_classifications(
    {"classifications": [
        {"merchant": "FU MARKET", "category": "food_grocery_clothing_personal_care"},
        {"transaction_id": "t2", "category": "recreation_entertainment"},
    ]},
    txns,
)
check("a per-row classification overrides the merchant default",
      idx2["t2"]["category"] == "recreation_entertainment"
      and idx2["t1"]["category"] == "food_grocery_clothing_personal_care")

print("\n== merchant keys drop the bank's own furniture ==")
for raw, want in [
    ("FU MARKET 483561 ****** 7996 Orig date 27/06/2026", "FU MARKET"),
    ("Costco Whs Auckland 483561 ****** 7996 C", "COSTCO WHS"),
    ("Pak N Save Wairau Road Northshore NZL", "PAK N SAVE"),
]:
    got = E.normalize_merchant(raw)
    check(f"{want} key is clean", got == want, got)
check("dangling hyphen after bank prefix is stripped",
      E.normalize_merchant("Direct Debit -PARTNERS LIFE LIMITED") == "PARTNERS LIFE LIMITED")
check("the unprefixed form is the same key",
      E.normalize_merchant("PARTNERS LIFE LIMITED") == "PARTNERS LIFE LIMITED")
check("GoCardless hyphen form collapses",
      E.normalize_merchant("Direct Debit -GOCARDLESS LTD") == "GOCARDLESS LTD")
check("a real name is not over-stripped",
      E.normalize_merchant("PAYDAY LOANS LTD") == "PAYDAY LOANS LTD")



print("\n== a trimmed summary is refused, and named as trimmed ==")



try:
    _check_summary_intact({"part1": [{"category": "Transport"}], "part2": [{"date": "2026-06-01"}]})
    check("a whole summary passes", True)
except Exception as exc:  # noqa: BLE001
    check("a whole summary passes", False, exc)

# Exactly what a real run sent when asked to resend the summary.
raises(
    "a placeholder string among the rows is called out",
    lambda: _check_summary_intact(
        {"part2": [{"date": "2026-05-20"}, "... trimmed for brevity in this call ..."]}
    ),
    "abbreviated instead of sent whole",
)
raises(
    "the message names summary_id as the remedy",
    lambda: _check_summary_intact({"part2": [{"date": "x"}, "..."]}),
    "pass the `summary_id`",
)
raises(
    "part2_calculations is checked too",
    lambda: _check_summary_intact({"part2_calculations": [{"merchant": "X"}, "..."]}),
    "abbreviated instead of sent whole",
)

print()
print("== incremental classifications: a retry sends only what is new ==")

bid = E.validate_batch_id("68b6a1f0T0c3d5e-9f2c4a7b1d8e0f36")

first = [
    {"merchant": "PAK N SAVE W", "category": "food_grocery_clothing_personal_care"},
    {"merchant": "BARFOOT & THOMPSON", "category": "rent_board_paid"},
]
merged, stats = E.merge_classifications(bid, first)
check("first pass stores what it was sent", len(merged) == 2, stats)
check("nothing was known before", stats["known_before"] == 0, stats)

# The repair pass sends ONE merchant, not the two it already decided.
second = [{"merchant": "AUCKLAND TRANSPORT", "category": "transport"}]
merged, stats = E.merge_classifications(bid, second)
check(
    "a one-entry retry still yields the full set",
    len(merged) == 3 and stats["sent_this_call"] == 1,
    stats,
)
check("the earlier entries were retained", stats["known_before"] == 2, stats)
check("the new entry is counted as added", stats["added"] == 1 and stats["replaced"] == 0, stats)
by_merchant = {r.get("merchant"): r for r in merged}
check(
    "all three merchants present after a partial resend",
    set(by_merchant) == {"PAK N SAVE W", "BARFOOT & THOMPSON", "AUCKLAND TRANSPORT"},
    sorted(by_merchant),
)

# A correction is a resend of that one entry: last write wins, deterministically.
merged, stats = E.merge_classifications(
    bid, [{"merchant": "AUCKLAND TRANSPORT", "category": "underwriter_manual"}]
)
by_merchant = {r.get("merchant"): r for r in merged}
check(
    "resending an entry replaces it rather than duplicating",
    len(merged) == 3 and by_merchant["AUCKLAND TRANSPORT"]["category"] == "underwriter_manual",
    stats,
)
check("the replacement is counted as replaced", stats["replaced"] == 1 and stats["added"] == 0, stats)

# Merchant-level and per-row decisions are different keys, so a row-level
# correction can sit alongside the merchant rule it overrides.
merged, _ = E.merge_classifications(bid, [{"transaction_id": "t7", "category": "one_off"}])
check("a transaction_id entry does not collide with a merchant entry", len(merged) == 4)

# A merchant-less, id-less row is not a decision about anything.
merged, stats = E.merge_classifications(bid, [{"category": "transport"}])
check("an entry naming neither merchant nor transaction is dropped", stats["added"] == 0, stats)

E.merge_classifications(bid, [])
merged, stats = E.merge_classifications(bid, [])
check("an empty retry changes nothing", len(merged) == 4 and stats["total"] == 4, stats)

other = E.validate_batch_id("68b6a1f0T0c3d5e-9f2c4a7b1d8e0f37")
merged, stats = E.merge_classifications(other, [{"merchant": "X", "category": "transport"}])
check("a different batch starts empty", stats["known_before"] == 0 and len(merged) == 1, stats)

print("\n== HTTP slim drops part2 and report_view, keeps counts ==")



fat = {
    "summary_id": "s1",
    "part1": [{"category": "rent_board_paid"}],
    "part2": [{"date": "2026-06-01", "description": "X"} for _ in range(611)],
    "part2_calculations": [{"merchant": "X"} for _ in range(238)],
    "part3": [{"date": "2026-06-02", "description": "one off"} for _ in range(80)],
    "report_view": {"ledger": [{"transaction_id": "t"} for _ in range(611)]},
    "recommended_monthly_living": 1.0,
}
slim = _slim_summary_for_http(dict(fat), {})
check("default drops part2", "part2" not in slim)
check("default drops report_view", "report_view" not in slim)
check("default drops part3", "part3" not in slim)
check("default drops part2_calculations", "part2_calculations" not in slim)
check("default sets part2_omitted", slim.get("part2_omitted") is True)
check("default counts 611 part2 rows", slim.get("part2_row_count") == 611, slim.get("part2_row_count"))
check("default counts 80 part3 rows", slim.get("part3_row_count") == 80, slim.get("part3_row_count"))
check("default counts 238 calc rows", slim.get("part2_calculations_row_count") == 238)
check("default sets report_view_omitted", slim.get("report_view_omitted") is True)
check("default keeps part1 and summary_id", slim.get("part1") == fat["part1"] and slim.get("summary_id") == "s1")

kept = _slim_summary_for_http(
    dict(fat),
    {"include_part2": True, "include_report_view": True, "include_part3": True, "include_part2_calculations": True},
)
check("scripts can keep part2", isinstance(kept.get("part2"), list) and len(kept["part2"]) == 611)
check("scripts can keep report_view", "ledger" in (kept.get("report_view") or {}))
check("scripts can keep part3", isinstance(kept.get("part3"), list) and len(kept["part3"]) == 80)
check("opt-in does not set omit flags", "part2_omitted" not in kept and "report_view_omitted" not in kept)
full = _slim_summary_for_http(dict(fat), {"include_full_summary": True})
check("include_full_summary keeps every array", "part2" in full and "part3" in full and "report_view" in full)

print()
if FAILURES:
    print(f"FAILED ({len(FAILURES)}): " + ", ".join(FAILURES))
    raise SystemExit(1)
print("All checks passed. Batches stored on local disk, ids validated.")
