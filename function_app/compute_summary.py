# -*- coding: utf-8 -*-
"""Servicing calc engine. LLM classifies; this module owns every total."""

from __future__ import annotations

import json
import re

from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Any

from extract_normalize import (
    collapse_merchant,
    descriptor_core,
    looks_like_payer_name,
    looks_like_person_payee,
    normalize_merchant,
)

UTILITY_TYPES = frozenset({"power", "water", "gas", "internet", "phone_mobile", "other_utility"})
INSURANCE_TYPES = frozenset({
    "home_contents", "vehicle", "life_personal_risk", "medical_health", "pet", "funeral", "other_insurance"
})
INCOME_TYPES = frozenset({
    "salary_wages", "benefit", "child_support_received", "rental_income",
    "investment_income", "other_income", "business_receipts",
})


def _closed_subcategory(row: dict[str, Any]) -> str | None:
    """Return only a subtype from the three closed classification enums."""
    category = row.get("category")
    if category == "utilities" and row.get("utility_type") in UTILITY_TYPES:
        return str(row["utility_type"])
    if category == "insurance" and row.get("insurance_type") in INSURANCE_TYPES:
        return str(row["insurance_type"])
    if category in INCOME and row.get("income_type") in INCOME_TYPES:
        return str(row["income_type"])
    return None


def _review_type(category: str, business_flag: str) -> str | None:
    if category == "unclear":
        return "unclear"
    if category == "underwriter_manual":
        return "underwriter_manual"
    if business_flag in {"yes", "review"}:
        return "business_review"
    return None


def _income_regularity(frequency: str, observations: int) -> str:
    """Closed display rule: one-off lacks evidence; unknown is not assessable."""
    if frequency == "unknown":
        return "not_assessable"
    if frequency == "one_off" or observations < 2:
        return "insufficient_observations"
    if frequency == "irregular":
        return "irregular"
    return "regular"

RECOMMENDED = frozenset(
    {
        "transport",
        "utilities",
        "insurance",
        "food_grocery_clothing_personal_care",
        "recreation_entertainment",
        "monthly_subscriptions",
        "education",
        "childcare_child_support",
        "rent_board_paid",
        "medical",
        "extracurricular",
        "other",
    }
)
SAVINGS_GIVING = frozenset({"kiwisaver_savings_investments", "donations_tithings"})
INCOME = frozenset(
    {
        "salary_wages",
        "benefit",
        "child_support_received",
        "rental_income",
        "investment_income",
        "other_income",
        "income_credit",
    }
)
# Trading receipts from a side business. Deliberately not in INCOME: a bank
# statement evidences money arriving, not profit, and servicing runs on
# profit. Deliberately not `unclear` either - "unclear" means the file could
# not tell, and this is the opposite, a row we identified. Calling a known
# thing unknown is what made an applicant's bun-and-egg takings read as 150
# unclassified rows.
BUSINESS_RECEIPTS = "business_receipts"

EXCLUSIONS = frozenset(
    {
        BUSINESS_RECEIPTS,
        "internal_transfer",
        "credit_card_repayment",
        "loan_repayment",
        "mortgage_repayment",
        "interest_charge",
        "redraw",
        "reimbursement",
        "underwriter_manual",
        "unclear",
        "one_off",
    }
)

PART1_ROWS = [
    ("transport", "Transport"),
    ("utilities", "Utilities"),
    ("insurance", "Insurance (combined)"),
    ("food_grocery_clothing_personal_care", "Food / grocery / clothing / personal care"),
    ("recreation_entertainment", "Recreation and entertainment"),
    ("monthly_subscriptions", "Monthly subscriptions"),
    ("education", "Education"),
    ("kiwisaver_savings_investments", "KiwiSaver and savings (NOT in recommended)"),
    ("childcare_child_support", "Childcare and child support"),
    ("donations_tithings", "Donations / tithings (NOT in recommended)"),
    ("rent_board_paid", "Rent / board paid"),
    ("medical", "Medical"),
    ("extracurricular", "Extracurricular"),
    ("other", "Other"),
]


def parse_date(value: str) -> date:
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _months_between(start: date, end: date) -> float:
    return max(((end - start).days + 1) / 30.436875, 1.0)


def _resolve_account_id(row: dict[str, Any], accounts: list[dict[str, Any]]) -> str | None:
    """Use the row's account_id, or a unique source_file match. Never guess by date."""
    aid = row.get("account_id")
    if aid:
        return str(aid)
    src = row.get("source_file")
    if not src:
        return None
    matches = [
        str(a["account_id"])
        for a in accounts
        if a.get("source_file") == src and a.get("account_id")
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _stream_observation(
    rows: list[dict[str, Any]],
    account_by_id: dict[str, dict[str, Any]],
    accounts: list[dict[str, Any]],
    fallback_months: float,
) -> tuple[float, str, str | None]:
    """Window of the account(s) this stream actually appears in.

    Returns (months, basis_clause, account_id). A spanning stream names every
    window; it does not silently pick one. Unattributed streams keep the
    household fallback and say so — they are not assigned an account.
    """
    ids: list[str] = []
    for row in rows:
        aid = _resolve_account_id(row, accounts)
        if aid:
            ids.append(aid)
    unique = list(dict.fromkeys(ids))

    windows: list[tuple[date, date]] = []
    labels: list[str] = []
    for aid in unique:
        acct = account_by_id.get(aid) or {}
        if not (acct.get("period_start") and acct.get("period_end")):
            continue
        start = parse_date(acct["period_start"])
        end = parse_date(acct["period_end"])
        windows.append((start, end))
        inst = acct.get("institution") or acct.get("account_label") or aid
        days = (end - start).days + 1
        labels.append(f"{inst} {days}d")

    if not windows:
        acct_id = unique[0] if len(unique) == 1 else (",".join(unique) if unique else None)
        return fallback_months, " (account not attributed)", acct_id

    start = min(w[0] for w in windows)
    end = max(w[1] for w in windows)
    months = _months_between(start, end)
    if len(windows) == 1:
        return months, f" ({labels[0]})", unique[0]
    return months, f" (spans {', '.join(labels)})", ",".join(unique)


def _business_flag(raw: Any) -> str:
    """Read the model's is_business field. Never infer from a merchant name."""
    val = str(raw or "no").strip().lower()
    if val in {"yes", "review"}:
        return val
    return "no"


def _stream_business_flag(rows: list[dict[str, Any]]) -> str:
    flags = {_business_flag(r.get("is_business")) for r in rows}
    if "yes" in flags:
        return "yes"
    if "review" in flags:
        return "review"
    return "no"


def _amount_clusters(amounts: list[float]) -> list[list[float]]:
    pts = sorted(abs(float(a)) for a in amounts)
    if not pts:
        return []
    groups: list[list[float]] = []
    cur = [pts[0]]
    for amount in pts[1:]:
        ref = cur[-1]
        if abs(amount - ref) <= max(2.0, 0.05 * max(abs(amount), abs(ref))):
            cur.append(amount)
        else:
            groups.append(cur)
            cur = [amount]
    groups.append(cur)
    return groups


def dominant_cluster_amount(amounts: list[float]) -> float:
    """Median of the amount cluster with the largest total.

    A mixed median of $2,880 rent plus $54 water/rates lands on $1,800 and
    reports neither number. Clustering (5% or $2) keeps the repeating charge.

    A cluster of one is not a rhythm. Eight grocery shops from $28 to $222
    used to pick $222 as typical, then weekly × 52/12 turned $645 of food
    into $963 a month.
    """
    groups = _amount_clusters(amounts)
    if not groups:
        return 0.0
    pts = [a for group in groups for a in group]
    best = max(groups, key=lambda group: (sum(group), len(group)))
    if len(best) == 1 and len(pts) >= 3:
        return float(median(pts))
    return float(median(best))


def dominant_cluster_size(amounts: list[float]) -> int:
    groups = _amount_clusters(amounts)
    if not groups:
        return 0
    best = max(groups, key=lambda group: (sum(group), len(group)))
    return len(best)


def mark_extract_duplicates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop a second extraction of the same charge; keep genuine repeats.

    Same date + merchant + amount, raw descriptions equal only after stripping
    bank prefixes/suffixes → one charge read twice. Keep the most common raw
    wording and mark the rest. Byte-identical raw descriptions are real
    repeat postings and must keep summing (AGENT-ROOM 3×8.44).
    """
    groups: dict[tuple, list[int]] = defaultdict(list)
    out = [dict(row) for row in rows]
    for i, row in enumerate(out):
        if row.get("direction") == "info":
            continue
        key = (
            str(row.get("date"))[:10],
            row.get("merchant_normalized"),
            round(abs(float(row.get("amount") or 0)), 2),
        )
        groups[key].append(i)
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        by_raw: dict[str, list[int]] = defaultdict(list)
        for i in idxs:
            by_raw[str(out[i].get("description") or "")].append(i)
        if len(by_raw) == 1:
            continue
        cores = {raw: descriptor_core(raw) for raw in by_raw}
        if len(set(cores.values())) != 1:
            continue
        keep_raw = max(by_raw.items(), key=lambda kv: (len(kv[1]), -len(kv[0])))[0]
        for raw, ixs in by_raw.items():
            if raw == keep_raw:
                continue
            for i in ixs:
                out[i]["extract_duplicate"] = True
                out[i]["include"] = False
    return out


def merge_same_day(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sum same merchant+category+direction on the same calendar day."""
    buckets: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    leftovers: list[dict[str, Any]] = []
    for row in rows:
        if row.get("direction") == "info":
            continue
        if row.get("extract_duplicate"):
            leftovers.append(dict(row, same_day_merged=0))
            continue
        buckets[
            (str(row.get("date"))[:10], row.get("merchant_normalized"), row.get("category"), row.get("direction"))
        ].append(row)
    merged: list[dict[str, Any]] = []
    seen_info = False
    for row in rows:
        if row.get("direction") == "info":
            merged.append(dict(row, same_day_merged=1))
            seen_info = True
    merged.extend(leftovers)
    for group in buckets.values():
        head = dict(group[0])
        if len(group) == 1:
            head["same_day_merged"] = 1
            merged.append(head)
            continue
        head["amount"] = round(sum(abs(float(item["amount"])) for item in group), 2)
        head["same_day_merged"] = len(group)
        extra = len(group) - 1
        desc = head.get("description") or ""
        if extra and "[+" not in desc:
            head["description"] = f"{desc}  [+{extra} same-day rows merged]"
        merged.append(head)
    return merged if seen_info or merged else rows


def monthly_equivalent(amount: float, frequency: str) -> float:
    amount = abs(float(amount))
    if frequency == "weekly":
        return amount * 52 / 12
    if frequency == "fortnightly":
        return amount * 26 / 12
    if frequency == "monthly":
        return amount
    if frequency == "quarterly":
        return amount / 3
    if frequency == "annual":
        return amount / 12
    return amount


NOMINAL_GAP_DAYS = {
    "weekly": 7.0,
    "fortnightly": 14.0,
    "monthly": 30.436875,
    "quarterly": 91.31,
    "annual": 365.2425,
}

# A hint is accepted when at least this share of the postings the cadence
# implies actually appear in the window. Half is deliberately generous: a
# genuine monthly bill can miss a month in a three-month binder, but four
# grocery visits can never be weekly.
HINT_MIN_COVERAGE = 0.5


def hint_is_supported(hint: str, observations: int, observation_months: float) -> bool:
    """Does the number of postings support the cadence the model claimed?

    The model is not allowed to set an amount, and setting the multiplier is
    setting the amount. A `weekly` claim over 92 days implies about 13 postings;
    honouring it on four turned $800 of groceries into $1,384 a month.
    """
    gap = NOMINAL_GAP_DAYS.get(hint)
    if not gap:
        return False
    if observations <= 1:
        # One sighting is not evidence of a rhythm, but it is not evidence
        # against a slow one either: a single power bill in a three-month window
        # is still a monthly power bill, and refusing the hint zeroes a real
        # cost. Rejecting it here once turned a $214.50 Meridian bill into $0.
        # So honour monthly-or-slower, where the monthly figure can never exceed
        # the amount actually seen.
        #
        # Weekly and fortnightly are the opposite case. `weekly` over 92 days
        # predicts about 13 postings; seeing one contradicts the claim, and
        # honouring it multiplies a sighting by 4.33 into money that was never
        # on the statement. One $92.40 grocery shop became $400.40 a month.
        return gap >= 28.0
    implied = (observation_months * 30.436875) / gap
    if implied <= 1:
        return True  # the window is too short to expect more than one
    return observations >= implied * HINT_MIN_COVERAGE


def detect_frequency(dates: list[date]) -> str:
    """Infer a payment cadence from when a merchant was paid.

    Only claims a cadence when the gaps actually agree with each other. Three
    rent payments 26 days and then 4 days apart are not fortnightly - they are
    two statements whose periods overlap, and the 4-day gap is an artefact of
    merging accounts, not a real payment rhythm. Taking the median of
    inconsistent gaps turns that artefact into a confident wrong answer: a
    $2,400 rent became $5,200 a month, more than the applicant earned.

    When the gaps disagree, say `irregular`. The caller then normalises the
    observed spend over the observation window instead of multiplying up a
    cadence nobody can see.
    """
    uniq = sorted(set(dates))
    if len(uniq) < 2:
        return "unknown"
    gaps = [(b - a).days for a, b in zip(uniq, uniq[1:]) if (b - a).days > 0]
    if not gaps:
        return "unknown"

    # One gap is one data point, not a rhythm. Two fuel stops 18 days apart
    # are not a fortnightly commitment, but a single 18-day gap lands inside
    # the fortnightly band and multiplies the spend by 26/12 anyway. Require at
    # least two gaps before claiming any cadence from dates.
    if len(gaps) < 2:
        return "unknown"

    # Consistency gate. One outlying gap is enough to disqualify a cadence
    # claim, because the wrong cadence is worse than an honest "irregular".
    if max(gaps) > 2 * min(gaps):
        return "irregular"

    g = median(gaps)
    if 5 <= g <= 9:
        return "weekly"
    if 12 <= g <= 18:
        return "fortnightly"
    if 25 <= g <= 35:
        return "monthly"
    if 80 <= g <= 100:
        return "quarterly"
    if 330 <= g <= 400:
        return "annual"
    return "irregular"


def effective_include(category: str, direction: str, model_include: bool) -> bool:
    if direction != "outflow":
        return False
    if category in EXCLUSIONS or category in INCOME or category in SAVINGS_GIVING:
        return False
    if category == "rent_board_paid":
        return True
    if category in RECOMMENDED:
        return True
    return bool(model_include) and category in RECOMMENDED


# How a statement writes a person's name is not how the classifier writes it.
# The same payer arrives as "MISS Y ZHANG a", "Direct Credit MISS Y ZHANG" and
# "Bill Payment ZHANG RUOYU"; the model claims one spelling and the engine's
# exact-match join drops the rest as unclassified. This key is used ONLY to
# match a classification to a row - never to group amounts - so widening it
# cannot move a total.
_JOIN_PREFIXES = (
    "DIRECT CREDIT", "DIRECT DEBIT", "BILL PAYMENT", "TRANSFER TO",
    "TRANSFER FROM", "TFR TO", "TFR FROM", "POS W/D", "ATM W/D",
    "PAY", "FROM", "TFR",
)
_JOIN_SUFFIXES = ("BILL PAYMENT", "DIRECT CREDIT", "DIRECT DEBIT")


def merchant_join_key(raw: Any) -> str:
    """Match key for one payer, however the statement spelled them."""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    # Transport wrappers first, keeping the original casing: the alias rule
    # below needs to see which words the statement actually lower-cased.
    changed = True
    while changed:
        changed = False
        upper = text.upper()
        for prefix in _JOIN_PREFIXES:
            if upper.startswith(prefix + " ") and len(text) > len(prefix) + 1:
                text = text[len(prefix) + 1:].strip()
                changed = True
                break
        if changed:
            continue
        for suffix in _JOIN_SUFFIXES:
            if upper.endswith(" " + suffix) and len(text) > len(suffix) + 1:
                text = text[: -(len(suffix) + 1)].strip()
                changed = True
                break
    # A trailing all-lowercase word is the payer's own reference, not part of
    # the name: "MISS Y ZHANG a". Only drop it when at least two words of name
    # remain, so "PAY Xiuyuan zhang" keeps its surname.
    parts = text.split(" ")
    if len(parts) >= 3 and parts[-1].islower() and len(parts[-1]) <= 15:
        parts = parts[:-1]
    return " ".join(" ".join(parts).upper().split())


def _index_classifications(
    batch: dict[str, Any], txns: list[dict[str, Any]] | None = None,
    protected_ids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Map each transaction to its classification.

    Two shapes are accepted, and both end up keyed by transaction_id here:

    - `{transaction_id, category, ...}` classifies one row.
    - `{merchant, category, ...}` classifies every row of that merchant.

    The second exists because the first does not scale. A real binder is 611
    rows; asking a model to emit 611 objects burned 94k tokens and 494 seconds
    and then it declined, correctly, rather than guess. Those 611 rows are 238
    merchants, and a shop does not change category between visits - so the
    merchant is the right unit of judgement, and one decision covering sixteen
    Fu Market visits is more consistent than sixteen separate ones.

    A per-row classification still wins over a merchant-level one for the same
    row: the specific instruction beats the general.
    """
    out: dict[str, dict[str, Any]] = {}
    protected_ids = protected_ids or set()

    by_merchant: dict[str, list[str]] = defaultdict(list)
    txn_by_id = {txn.get("transaction_id"): txn for txn in txns or []}
    for txn in txns or []:
        keys = {
            str(txn.get("merchant_normalized") or "").upper().strip(),
            merchant_join_key(txn.get("merchant_normalized")),
            merchant_join_key(txn.get("description")),
        }
        # Statement processors sometimes append the country to the legal
        # entity (`NZ100% LTD NZ`) while the classifier returns the trading
        # name (`NZ100% LTD`). Add this alias only for the explicit legal
        # entity + NZ suffix form; do not strip arbitrary final words.
        keys |= {
            key[:-3].rstrip()
            for key in tuple(keys)
            if re.search(r"\bLTD NZ$", key)
        }
        for key in keys:
            if key:
                by_merchant[key].append(txn["transaction_id"])

    rows = batch.get("classifications") or []
    for row in rows:
        raw = str(row.get("merchant") or "").strip()
        if raw and not row.get("transaction_id"):
            for key in {raw.upper(), merchant_join_key(raw)}:
                for txn_id in by_merchant.get(key, ()):
                    requested_direction = row.get("direction")
                    if requested_direction and txn_by_id.get(txn_id, {}).get("direction") != requested_direction:
                        continue
                    if txn_id not in protected_ids:
                        out[txn_id] = row
    for row in rows:
        if row.get("transaction_id"):
            out[row["transaction_id"]] = row
    return out


# Merchant memory. The model is handed 238 merchants and, on a real binder,
# hands back 67-115 of them; everything it leaves out lands in the ledger as
# unclear, and repair passes do not reliably close the gap. A merchant's
# nature does not change between runs, so a classification an underwriter has
# already accepted is a better default than "unclear" - but it is only a
# default: whatever the model sends for a row always wins.
#
# Scope is the guard against leaking one applicant into another. A shop
# (DIDI, a car park, a supermarket) is the same shop for everyone, so a
# household outflow category travels. Anything that describes the applicant
# rather than the merchant - who pays them, who they pay, what counts as
# their business - is pinned to the statement files it was learned from.
MERCHANT_MEMORY_PATH = Path(__file__).with_name("merchant_memory.json")
GLOBAL_MEMORY_CATEGORIES = frozenset({
    "transport", "utilities", "insurance", "food_grocery_clothing_personal_care",
    "recreation_entertainment", "monthly_subscriptions", "education",
    "childcare_child_support", "rent_board_paid", "medical", "extracurricular",
})
_MEMORY_FIELDS = (
    "category", "include_in_living_expenses", "is_business", "business_reason",
    "utility_type", "insurance_type", "income_type",
)


def memory_keys_for_descriptor(description: str) -> set[str]:
    """Join keys a raw statement descriptor produces under TODAY's normaliser.

    Memory stores the descriptors it learned from, not the keys, because the
    normaliser keeps improving: since the 2026-09-17 run it began stripping
    `- :` time residue and folding `PAK N SAVE` to `PAK SAVE`, and every key
    frozen at that date stopped matching. Re-keying at load time means a
    normaliser change can never silently switch the memory off.
    """
    return {
        k for k in (
            merchant_join_key(normalize_merchant(description)),
            merchant_join_key(description),
        ) if k
    }


@lru_cache(maxsize=4)
def load_merchant_memory(path: str | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    """(join key, direction) -> remembered classification. Empty if no file."""
    source = Path(path) if path else MERCHANT_MEMORY_PATH
    if not source.is_file():
        return {}
    data = json.loads(source.read_text(encoding="utf-8"))
    candidates: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for entry in data.get("entries") or []:
        direction = str(entry.get("direction") or "")
        if direction not in {"inflow", "outflow"} or entry.get("category") in {None, "unclear"}:
            continue
        keys = {str(entry.get("key") or "").upper().strip()} - {""}
        for descriptor in entry.get("descriptors") or []:
            keys |= memory_keys_for_descriptor(descriptor)
        for key in keys:
            candidates[(key, direction)].append(entry)
    # Two remembered merchants that now fold onto one key but disagree are a
    # guess either way; leave that key to the model rather than pick one.
    return {
        key: entries[0]
        for key, entries in candidates.items()
        if len({(e["category"], e.get("is_business")) for e in entries}) == 1
    }


def memory_classification(
    txn: dict[str, Any], memory: dict[tuple[str, str], dict[str, Any]]
) -> dict[str, Any] | None:
    """A classification row for `txn` from memory, or None.

    Tries the same keys the model join uses, so a remembered merchant matches
    exactly the rows a model classification for it would have matched.
    """
    direction = str(txn.get("direction") or "")
    if not memory or direction not in {"inflow", "outflow"}:
        return None
    keys = dict.fromkeys(
        k for k in (
            merchant_join_key(txn.get("merchant_normalized")),
            merchant_join_key(txn.get("description")),
            str(txn.get("merchant_normalized") or "").upper().strip(),
        ) if k
    )
    for key in keys:
        entry = memory.get((key, direction))
        if entry is None:
            continue
        files = entry.get("source_files")
        if files and str(txn.get("source_file") or "") not in files:
            continue
        row = {field: entry[field] for field in _MEMORY_FIELDS if entry.get(field) is not None}
        row["reason"] = f"merchant memory: {entry.get('reason') or entry['category']}"
        return row
    return None


# Applied only when the model already said unclear. A real category the model
# chose is left alone. These are the rows a lender can name without guessing:
# a school, a payment processor, a fine, or IKEA. A truncated shop stays unclear.
# Statements glue the next word on: "HIGH SCHNORTH", "SMARTPARKINGBREACH".
# Those have no word boundary after SCH or SMARTPARKING, so the token is
# matched without requiring one.
_SCHOOL_UNCLEAR_RE = re.compile(
    r"\b(?:HIGH\s+SCH|INTERMEDIATE|SCHOOL|COLLEGE|KINDERGARTEN)|GREENHILL\s+INTER",
    re.I,
)
_TRADE_UNCLEAR_RE = re.compile(
    # Google appends the customer/account reference directly to ADS (for
    # example `GOOGLE ADS9346458813`), so permit digits before the word edge.
    r"\b(?:GOCARDLESS|GOOGLE\s*ADS\d*|IWG|GITHUB|UPWORK|FREELANCER|ANTHROPIC|CLAUDE|VERCEL|ELEVENLABS|WE\s+WORK\s+REMOTELY)\b",
    re.I,
)
_TRANSPORT_UNCLEAR_RE = re.compile(
    r"\b(?:INFRINGEMENTS?|AUCKLAND\s+TRANSPORT)\b|\bSMARTPARKING",
    re.I,
)
_IKEA_RE = re.compile(r"\bIKEA\b", re.I)
_SPORTS_RETAIL_UNCLEAR_RE = re.compile(
    r"\b(?:99\s*BIKES?|STIRLING\s+SPORTS?|SP\s+BLUE\s+SPORT)\b", re.I
)
_GROCERY_RETAIL_UNCLEAR_RE = re.compile(r"\bPANDA\s+MART\b", re.I)
_HOMEWARE_RETAIL_UNCLEAR_RE = re.compile(
    r"\b(?:PERFECT\s+LIFE\s+HOMEWARE|GIFT\s+EMOTION)\b", re.I
)
_INVESTMENT_PLATFORM_UNCLEAR_RE = re.compile(r"\bMOOMOO\s+SECURITIES\b", re.I)
_GOVERNMENT_FEE_UNCLEAR_RE = re.compile(
    r"\b(?:INLAND\s+REVENUE|IRD\s+CONV(?:ERSION)?\s+FEE|"
    r"MIN\s+BUS\s+INNOVATION|MINISTRY\s+OF\s+BUSINESS)\b", re.I
)


def obvious_unclear_classification(txn: dict[str, Any]) -> dict[str, Any] | None:
    """Classify named, high-confidence merchants omitted by the model."""
    text = f"{txn.get('description') or ''} {txn.get('merchant_normalized') or ''}"
    if _SPORTS_RETAIL_UNCLEAR_RE.search(text):
        return {
            "category": "recreation_entertainment",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "recognised bicycle/sports retailer; discretionary recreation spend",
        }
    if _GROCERY_RETAIL_UNCLEAR_RE.search(text):
        return {
            "category": "food_grocery_clothing_personal_care",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "recognised grocery/variety retailer; household purchase",
        }
    if _HOMEWARE_RETAIL_UNCLEAR_RE.search(text):
        return {
            "category": "other",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "recognised homeware/gift retailer; household discretionary purchase",
        }
    if _INVESTMENT_PLATFORM_UNCLEAR_RE.search(text):
        return {
            "category": "kiwisaver_savings_investments",
            "include_in_living_expenses": False,
            "is_business": "no",
            "reason": "recognised investment platform; savings/investment transfer",
        }
    if _GOVERNMENT_FEE_UNCLEAR_RE.search(text):
        return {
            "category": "other",
            "include_in_living_expenses": False,
            "is_business": "no",
            "reason": "identified government/tax payment; excluded from household living spend",
        }
    if _SCHOOL_UNCLEAR_RE.search(text):
        return {
            "category": "education",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "school payment, not unclear",
        }
    if _TRADE_UNCLEAR_RE.search(text):
        return {
            "category": "monthly_subscriptions",
            "include_in_living_expenses": False,
            "is_business": "yes",
            "reason": "known trade processor or software, not unclear",
        }
    if _TRANSPORT_UNCLEAR_RE.search(text):
        return {
            "category": "transport",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "transport charge or infringement, not unclear",
        }
    if _IKEA_RE.search(text):
        if re.search(r"RESTAUR", text, re.I):
            return {
                "category": "recreation_entertainment",
                "include_in_living_expenses": True,
                "is_business": "no",
                "reason": "IKEA restaurant, not unclear",
            }
        return {
            "category": "food_grocery_clothing_personal_care",
            "include_in_living_expenses": True,
            "is_business": "no",
            "reason": "IKEA store purchase, not unclear",
        }
    return None


def payer_classification(txn: dict[str, Any]) -> dict[str, Any] | None:
    """Side-business takings for an inflow under a person's name, or None.

    Memory can only speak for merchants an accepted run already saw, which
    makes it useless for the payers of the next applicant - and their payers
    are the bulk of what a side business looks like on a statement. This is
    the general form of the same call: it reads the shape of the name instead
    of matching a remembered one, so it works on a binder the engine has
    never processed.

    Only inflows. `ZHANG,MENG` arriving is revenue. The same name leaving is
    an internal transfer (see the join loop), not living expense and not income.
    """
    if str(txn.get("direction") or "") != "inflow":
        return None
    for field in ("merchant_normalized", "description"):
        value = str(txn.get(field) or "").strip()
        if value and looks_like_payer_name(value):
            return {
                "category": "business_receipts",
                "is_business": "yes",
                "income_type": "business_receipts",
                "include_in_living_expenses": False,
                "business_reason": "inflow under a person's name",
                "reason": "payer name: side-business gross receipts, not net profit",
            }
    return None


def _liability_rows(
    accounts: list[dict[str, Any]], joined: list[dict[str, Any]],
    calculations: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    """Build evidenced debt facilities; never turn an everyday account into debt."""
    result: list[dict[str, Any]] = []
    account_by_id = {a.get("account_id"): a for a in accounts}

    for account in accounts:
        if account.get("account_type") != "credit_card":
            continue
        repayments = [
            r for r in joined
            if r.get("account_id") == account.get("account_id")
            and r.get("direction") == "inflow"
            and (r.get("category") == "credit_card_repayment" or "PAYMENT" in r.get("description", "").upper())
        ]
        repayment_amount = median([abs(r["amount"]) for r in repayments]) if repayments else None
        repayment_frequency = detect_frequency([parse_date(r["date"]) for r in repayments]) if repayments else "Not observed"
        result.append(
            {
                "institution": account.get("institution"),
                "facility_type": "Credit card",
                "account_label": account.get("account_label") or "Not provided in binder",
                "credit_limit": account.get("credit_limit"),
                "current_balance": account.get("closing_balance"),
                "observed_repayment": round(repayment_amount, 2) if repayment_amount is not None else None,
                "frequency": repayment_frequency,
                "evidence": account.get("source_file"),
            }
        )

    debt_categories = {
        "mortgage_repayment": "Home loan",
        "loan_repayment": "Personal loan / HP / BNPL",
        "credit_card_repayment": "Credit card repayment (facility not otherwise identified)",
    }
    seen = {(r["facility_type"], r.get("institution"), r.get("account_label")) for r in result}
    for calc in calculations:
        category = calc.get("category")
        if category not in debt_categories:
            continue
        source_account = account_by_id.get(calc.get("account_id"), {})
        if category == "credit_card_repayment" and any(
            a.get("account_type") == "credit_card" for a in accounts
        ):
            continue
        key = (debt_categories[category], calc.get("merchant"), source_account.get("account_label"))
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "institution": calc.get("merchant") or source_account.get("institution"),
                "facility_type": debt_categories[category],
                "account_label": source_account.get("account_label") or "Not provided in binder",
                "credit_limit": None,
                "current_balance": None,
                "observed_repayment": calc.get("average_amount"),
                "frequency": calc.get("assessed_frequency"),
                "evidence": ", ".join(calc.get("dates_observed") or []),
            }
        )

    return result, ("identified" if result else "no liability evidence identified")


def _conduct_rows(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "institution": account.get("institution"),
            "account_label": account.get("account_label") or "Not provided in binder",
            "source_file": account.get("source_file"),
            "conduct": account.get("conduct") or {
                "status": "Not returned by extractor",
            },
        }
        for account in accounts if account.get("is_statement", True)
    ]


# --- Evidence gaps -----------------------------------------------------------
#
# A binder can be arithmetically perfect and still be the wrong binder. These
# checks read what is already in the extract and name what is missing from it,
# so nobody signs a complete-looking report over an incomplete file. Every
# check reports absence of evidence, never a finding of fact - "no power bill
# in these statements" is not "this household has no power".

_OTHER_BANKS = {
    "ASB": r"\bASB\b",
    "BNZ": r"\bBNZ\b",
    "Westpac": r"\bWESTPAC\b",
    "ANZ": r"\bANZ\b",
    "Kiwibank": r"\bKIWIBANK\b",
    "TSB": r"\bTSB\b",
    "Co-operative Bank": r"\bCO-?OPERATIVE BANK\b",
    "Heartland": r"\bHEARTLAND\b",
    "SBS": r"\bSBS BANK\b",
    "Rabobank": r"\bRABOBANK\b",
}
_DEPENDANT_EVIDENCE = (
    r"\bSCHOOL\b|\bCOLLEGE\b|\bINTERMEDIATE\b|\bKINDERGARTEN\b|\bKINDY\b|"
    r"\bDAYCARE\b|\bDAY CARE\b|\bCHILDCARE\b|\bEARLY LEARNING\b|\bPRE-?SCHOOL\b|"
    r"\bBOARD OF TRUSTEES\b|\bPTA\b"
)
_VEHICLE_EVIDENCE = (
    r"\bNZ TRANSPORT AGENCY\b|\bNZTA\b|\bWAKA KOTAHI\b|\bREGO\b|\bVTNZ\b|\bVINZ\b|"
    r"\bWOF\b|\bAA \b|\bAUTOMOBILE ASSOCIATION\b|\bREPCO\b|\bMOTOR\b|\bTYRE\b|"
    r"\bAUTOMOTIVE\b|\bPANELBEAT\b|\bMECHANIC\b"
)
_VEHICLE_INSURER = (
    r"\bAMI\b|\bSTATE INSURANCE\b|\bTOWER\b|\bVERO\b|\bAA INSURANCE\b|\bPROTECTA\b|"
    r"\bSTAR INSURANCE\b|\bINITIO\b|\bCOVE INSURANCE\b"
)
_ENERGY_RETAILER = (
    r"\bMERIDIAN\b|\bGENESIS\b|\bCONTACT ENERGY\b|\bMERCURY\b|\bNOVA ENERGY\b|"
    r"\bFRANK ENERGY\b|\bELECTRIC KIWI\b|\bPOWERSHOP\b|\bFLICK ELECTRIC\b|"
    r"\bPULSE ENERGY\b|\bTRUSTPOWER\b|\bZ ENERGY LTD\b|\bVECTOR\b|\bELECTRICITY\b|"
    r"\bPOWER CO\b|\bSLINGSHOT POWER\b|\bTOAST ELECTRIC\b|\bECOTRICITY\b"
)
_REMITTER = (
    r"\bRMTLY\b|\bREMITLY\b|\bWISE\b|\bTRANSFERWISE\b|\bOFX\b|\bWESTERN UNION\b|"
    r"\bMONEYGRAM\b|\bXE\.COM\b|\bWORLDREMIT\b|\bORBIT REMIT\b|\bRIA MONEY\b"
)
REMITTANCE_WINDOW_DAYS = 30
REMITTANCE_MIN_AMOUNT = 500.0
# Trading receipts look like this: lots of small credits, lots of different
# payers. One flatmate paying board is neither.
SIDE_INCOME_MAX_TICKET = 500.0
SIDE_INCOME_MIN_CREDITS = 10
SIDE_INCOME_MIN_PAYERS = 5
# Named, not a bare string, because two places have to agree on it: the
# income row that carries the turnover and the audit figure that leaves it
# out. A servicing calculation reads the second one.
SIDE_INCOME_TYPE = "side_business_gross_not_assessable"


def _observation_months(accounts: list[dict[str, Any]], rows: list[dict[str, Any]]) -> float:
    """Months the file actually observes: earliest start to latest end."""
    starts, ends = [], []
    for a in accounts:
        try:
            starts.append(parse_date(a.get("period_start")))
            ends.append(parse_date(a.get("period_end")))
        except (ValueError, TypeError):
            continue
    if starts and ends:
        return max(_months_between(min(starts), max(ends)), 1.0)
    dates = []
    for r in rows:
        try:
            dates.append(parse_date(r.get("date")))
        except (ValueError, TypeError):
            continue
    if dates:
        return max(_months_between(min(dates), max(dates)), 1.0)
    return 1.0


def _row_blob(row: dict[str, Any]) -> str:
    return f"{row.get('description') or ''} {row.get('merchant_normalized') or ''}".upper()


def _gap(topic: str, note: str, evidence: list[str]) -> dict[str, Any]:
    return {
        "topic": topic,
        "note": note,
        "evidence": "; ".join(evidence[:6]) if evidence else "no matching transactions",
        "requires_signoff": True,
    }


def evidence_gaps(
    joined: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    applicant: dict[str, Any],
    assessment_date: str | None,
    insurance_monthly: dict[str, float],
    utility_monthly: dict[str, float],
) -> list[dict[str, Any]]:
    """Name what this binder cannot answer. Detection only - no amount moves."""

    rows = [r for r in joined if r.get("direction") != "info"]
    gaps: list[dict[str, Any]] = []

    # (a) A transfer naming a bank whose statement is not in this binder.
    held = {str(a.get("institution") or "").upper() for a in accounts}
    for name, pattern in _OTHER_BANKS.items():
        if name.upper() in held:
            continue
        hits = [r for r in rows if re.search(pattern, _row_blob(r))]
        if hits:
            gaps.append(_gap(
                f"Account outside binder - {name}",
                f"{len(hits)} transaction(s) name {name}, which has no statement in this "
                f"binder. Spend settled from that account is invisible here.",
                [f"{r['date']} {str(r.get('description') or '')[:40]} {abs(float(r.get('amount') or 0)):.2f}" for r in hits],
            ))

    # (b) School / childcare spend while the file records no dependants.
    dependants = str((applicant or {}).get("Dependants") or "").strip()
    dependants_unknown = (not dependants) or dependants.lower().startswith("not provided")
    child_hits = [r for r in rows if re.search(_DEPENDANT_EVIDENCE, _row_blob(r))]
    if child_hits and dependants_unknown:
        schools = sorted({str(r.get("merchant_normalized") or r.get("description") or "")[:40] for r in child_hits})
        gaps.append(_gap(
            "Dependants not recorded",
            f"{len(child_hits)} school/childcare transaction(s) across {len(schools)} provider(s), "
            f"but Dependants is '{dependants or 'blank'}'. Dependant count drives the living "
            f"expense benchmark and is unresolved.",
            schools,
        ))

    # (c) Vehicle running costs with no vehicle insurer anywhere in the file.
    vehicle_hits = [r for r in rows if re.search(_VEHICLE_EVIDENCE, _row_blob(r))]
    insurer_hits = [r for r in rows if re.search(_VEHICLE_INSURER, _row_blob(r))]
    subtypes = " ".join(insurance_monthly).lower()
    subtype_vehicle = any(w in subtypes for w in ("vehicle", "car", "motor"))
    if vehicle_hits and not insurer_hits and not subtype_vehicle:
        gaps.append(_gap(
            "Vehicle costs without vehicle insurance",
            f"{len(vehicle_hits)} vehicle-related transaction(s) but no vehicle insurer in "
            f"this binder. Either the premium is paid elsewhere, is annual and outside the "
            f"window, or the vehicle is uninsured.",
            sorted({str(r.get("merchant_normalized") or "")[:40] for r in vehicle_hits if r.get("merchant_normalized")}),
        ))

    # (d) No energy retailer at all across the whole window.
    if rows and not any(re.search(_ENERGY_RETAILER, _row_blob(r)) for r in rows):
        days = sum(int(a.get("days_covered") or 0) for a in accounts)
        util_subtypes = " ".join(utility_monthly).lower()
        if not any(w in util_subtypes for w in ("power", "electric", "energy", "gas")):
            gaps.append(_gap(
                "No power or gas in the file",
                f"No electricity or gas retailer appears in {days} statement-days. A household "
                f"pays for energy somewhere - this binder does not show where.",
                [],
            ))

    # (e) Large money out of the country close to the assessment date.
    if assessment_date:
        try:
            asof = parse_date(assessment_date)
        except (ValueError, TypeError):
            asof = None
        if asof:
            def _within_window(row: dict[str, Any]) -> bool:
                # A gap check is a reporting aid. It must never be the thing
                # that fails an assessment, so one unreadable date drops that
                # row from this check rather than raising.
                try:
                    days = (asof - parse_date(row.get("date"))).days
                except (ValueError, TypeError):
                    return False
                return 0 <= days <= REMITTANCE_WINDOW_DAYS

            recent = [
                r for r in rows
                if r.get("direction") == "outflow"
                and abs(float(r.get("amount") or 0)) >= REMITTANCE_MIN_AMOUNT
                and re.search(_REMITTER, _row_blob(r))
                and _within_window(r)
            ]
            if recent:
                total = sum(abs(float(r.get("amount") or 0)) for r in recent)
                gaps.append(_gap(
                    "Large offshore transfer before assessment",
                    f"{len(recent)} remittance(s) totalling {total:.2f} left the country within "
                    f"{REMITTANCE_WINDOW_DAYS} days of the assessment date. Excluded as one-off; "
                    f"the reason for the transfer is not evidenced.",
                    [f"{r['date']} {str(r.get('description') or '')[:40]} {abs(float(r.get('amount') or 0)):.2f}" for r in recent],
                ))

    # (f) Many small credits from many different payers, none of them read as
    # income. That is the shape of trading receipts, and a side business the
    # file never assessed changes both sides of the assessment: the receipts
    # are not in income, and the cost of whatever was sold is sitting in
    # household spending. Deliberately shape-based - counterparty count and
    # ticket size - rather than guessing which descriptions are personal
    # names; a name heuristic misreads shop names and remitters, and this
    # check has to be defensible to an underwriter.
    credits = [
        r for r in rows
        if r.get("direction") == "inflow"
        and r.get("category") in {BUSINESS_RECEIPTS, "unclear", "underwriter_manual"}
        and 0 < abs(float(r.get("amount") or 0)) <= SIDE_INCOME_MAX_TICKET
    ]
    payers = {str(r.get("merchant_normalized") or r.get("description") or "").strip().upper()
              for r in credits}
    payers.discard("")
    if len(credits) >= SIDE_INCOME_MIN_CREDITS and len(payers) >= SIDE_INCOME_MIN_PAYERS:
        total = sum(abs(float(r.get("amount") or 0)) for r in credits)
        # The window is the span the statements cover together, not the sum of
        # their day counts. Two overlapping statements - 61 days inside 92 -
        # sum to 153 and would divide a three-month turnover by five, which
        # understates the business and flatters the applicant.
        months = _observation_months(accounts, credits)
        gaps.append(_gap(
            "Unassessed receipts - possible trading income",
            f"{len(credits)} credit(s) totalling {total:.2f} ({total / months:.2f}/month) "
            f"from {len(payers)} different payers, none classified as income. That is the "
            f"shape of trading receipts. If it is a business, this binder shows turnover "
            f"and not profit - the receipts are outside income and the cost of sales is "
            f"inside household spending. Obtain business financials before relying on "
            f"either figure.",
            sorted(
                (f"{r['date']} {str(r.get('description') or '')[:34]} "
                 f"{abs(float(r.get('amount') or 0)):.2f}" for r in credits),
                key=lambda t: -float(t.rsplit(" ", 1)[1]),
            ),
        ))

    return gaps


# A repair pass can only fix what it can see. The HTTP layer drops `part2`
# from the Chat response because the full ledger is too big for the tool
# channel, which left the agent reading `join_miss_rows: 91` with no way to
# learn WHICH merchants missed - so it had nothing to re-classify and the
# unclear rows stayed unclear. This is the same list keyed by merchant
# instead of by row: a few hundred bytes per merchant rather than per
# transaction, which is small enough to survive the slimming.
UNCLASSIFIED_MERCHANT_CAP = 120


def unclassified_merchants(joined: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Distinct merchants whose rows came out of the join unclassified.

    Direction is carried because it changes the answer: an unclassified
    *inflow* from a person's name is side-business takings, while the same
    name on an outflow is not. Truncated descriptor, not the whole row.
    """
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for row in joined:
        if row.get("classified") or row.get("direction") == "info":
            continue
        merchant = str(row.get("merchant_normalized") or "").strip()
        descriptor = str(row.get("description") or "").strip()
        if not merchant and not descriptor:
            continue
        direction = str(row.get("direction") or "outflow")
        key = (merchant or descriptor, direction)
        bucket = buckets.get(key)
        if bucket is None:
            entry = {"merchant": key[0], "direction": direction, "rows": 1}
            # Only carry the raw descriptor when the normalised merchant has
            # thrown something away. Repeating the same string twice per
            # merchant is what pushes this list back out of the tool channel.
            if not descriptor.upper().startswith(key[0].upper()):
                entry["example"] = descriptor[:48]
            buckets[key] = entry
        else:
            bucket["rows"] += 1
    ordered = sorted(buckets.values(), key=lambda b: (-b["rows"], b["merchant"]))
    return ordered[:UNCLASSIFIED_MERCHANT_CAP]


def compute_summary(canonical: dict[str, Any], classifications: dict[str, Any]) -> dict[str, Any]:
    txns = canonical.get("transactions") or []
    # Akahu's saved per-transaction decisions are the default. Agent merchant
    # decisions fill unresolved rows, while an explicit transaction_id from
    # the Agent remains a deliberate row-level correction.
    akahu_rows = canonical.get("akahu_classifications") or []
    if akahu_rows:
        tagged_akahu = [dict(row, _classification_source="akahu") for row in akahu_rows]
        akahu_by_id = _index_classifications({"classifications": tagged_akahu}, txns)
        model_by_id = _index_classifications(
            classifications, txns, protected_ids=set(akahu_by_id)
        )
        by_id = {**akahu_by_id, **model_by_id}
    else:
        by_id = _index_classifications(classifications, txns)
    accounts = canonical.get("accounts") or []
    assessment_date = canonical.get("assessment_date") or classifications.get("assessment_date")
    memory = (
        load_merchant_memory()
        if classifications.get("use_merchant_memory", True)
        else {}
    )

    joined = []
    for txn in txns:
        cls = by_id.get(txn["transaction_id"])
        source = str(cls.get("_classification_source") or "model") if isinstance(cls, dict) and cls else None
        if source is None:
            cls = memory_classification(txn, memory)
            source = "memory" if cls else None
        if source is None:
            cls = payer_classification(txn)
            source = "payer_name" if cls else None
        classified = isinstance(cls, dict) and bool(cls)
        cls = cls or {}
        category = cls.get("category") or "unclear"
        direction = txn.get("direction") or "info"
        amount = float(txn.get("amount") or 0)
        if direction == "info":
            amount = 0.0
        include = effective_include(category, direction, bool(cls.get("include_in_living_expenses")))
        raw_merchant = cls.get("merchant_normalized") or txn.get("merchant_normalized") or txn.get("description") or ""
        merchant = collapse_merchant(str(raw_merchant), str(txn.get("description") or ""))
        business_flag = _business_flag(cls.get("is_business"))
        if business_flag == "yes":
            include = False
        resolved_account = _resolve_account_id(txn, accounts)
        reason = str(cls.get("reason") or "").strip()
        if not classified:
            reason = "join miss - no classification for this transaction"
        elif category == "unclear" and not reason:
            reason = "model low confidence / ambiguous"
        # The model saying unclear is not the last word. A remembered brand,
        # a school, or a named processor is classified. A truncated shop is not.
        if category == "unclear" and direction in {"inflow", "outflow"}:
            remembered = memory_classification(txn, memory) if memory else None
            repaired = None if remembered and (remembered.get("category") or "") != "unclear" else obvious_unclear_classification(txn)
            chosen = remembered if remembered and (remembered.get("category") or "") != "unclear" else repaired
            if chosen:
                category = chosen["category"]
                include = effective_include(
                    category, direction, bool(chosen.get("include_in_living_expenses"))
                )
                business_flag = _business_flag(chosen.get("is_business"))
                if business_flag == "yes":
                    include = False
                classified = True
                source = "memory" if chosen is remembered else "pattern"
                reason = str(chosen.get("reason") or reason)
        # Person-name outflows are internal transfers, including when the model
        # left them unclear or called them grocery. Rent the model already
        # named stays rent: `RENT A. LANDLORD` is a person and a living expense.
        # Inflows stay on the business_receipts path above.
        if (
            direction == "outflow"
            and category != "rent_board_paid"
            and (
                looks_like_person_payee(txn.get("description"))
                or looks_like_person_payee(txn.get("merchant_normalized"))
            )
        ):
            category = "internal_transfer"
            include = False
            business_flag = "no"
            classified = True
            if (cls.get("category") or "") != "internal_transfer":
                source = "payer_name"
            reason = "payer name outflow: internal transfer, not a living expense"
        joined.append(
            {
                **txn,
                "amount": amount,
                "category": category,
                "include": include,
                "model_include": bool(cls.get("include_in_living_expenses")),
                "suggested_frequency": cls.get("suggested_frequency") or "unknown",
                "merchant_normalized": merchant,
                # Merchant-nature risk only, and only from the closed enum.
                # Anything else the model puts here is dropped rather than
                # rendered to an underwriter as a flagged transaction.
                "risk_flag": (
                    str(cls.get("risk_flag") or "").strip().lower()
                    if str(cls.get("risk_flag") or "").strip().lower()
                    in {"gambling", "payday_high_cost_lending", "bnpl_arrears"}
                    else None
                ),
                "is_business": business_flag,
                "business_reason": str(cls.get("business_reason") or "").strip(),
                "reason": reason,
                "classified": classified,
                "classification_source": source,
                "confidence": cls.get("confidence") if source in {"model", "akahu"} else None,
                "utility_type": cls.get("utility_type"),
                "insurance_type": cls.get("insurance_type"),
                "income_type": cls.get("income_type"),
                "account_id": resolved_account or txn.get("account_id"),
            }
        )

    joined = mark_extract_duplicates(joined)
    joined = merge_same_day(joined)
    n_explicit_business = sum(
        1
        for row in (classifications.get("classifications") or [])
        if "is_business" in row and str(row.get("is_business") or "").strip() != ""
    )
    has_outflow = any(r.get("direction") == "outflow" for r in joined)
    business_classification_missing = n_explicit_business == 0 and has_outflow

    # Recurring streams: same merchant + category, use typical amount x frequency (do not sum each hit).
    streams: dict[tuple[str, str], list] = defaultdict(list)
    for row in joined:
        if row["direction"] == "info" or row.get("extract_duplicate"):
            continue
        streams[(row["category"], row["merchant_normalized"])].append(row)

    # One observation window for the whole binder, used as the denominator for
    # every irregular category so they are all normalised the same way.
    #
    # Prefer the statement periods: they are what the binder actually covers.
    # Transaction dates only bound the window from below - a statement that runs
    # to 31 July still covers July even if the last posting was on the 4th, and
    # using the last posting instead shrinks the denominator and inflates every
    # monthly figure computed from it.
    _starts = [parse_date(a["period_start"]) for a in accounts if a.get("period_start")]
    _ends = [parse_date(a["period_end"]) for a in accounts if a.get("period_end")]
    if _starts and _ends:
        observation_months = _months_between(min(_starts), max(_ends))
    else:
        _dates = [parse_date(r["date"]) for r in joined]
        observation_months = (
            _months_between(min(_dates), max(_dates)) if _dates else 1.0
        )

    category_monthly: dict[str, float] = defaultdict(float)
    income_rows = []
    line_items = []
    one_offs = []
    savings_giving = 0.0
    calculations: list[dict[str, Any]] = []
    utility_monthly: dict[str, float] = defaultdict(float)
    insurance_monthly: dict[str, float] = defaultdict(float)
    business_monthly = 0.0
    rent_cadence_notes: list[dict[str, Any]] = []
    account_by_id = {a.get("account_id"): a for a in accounts}

    for (category, merchant), rows in streams.items():
        dates = [parse_date(r["date"]) for r in rows]
        stream_months, window_clause, stream_account_id = _stream_observation(
            rows, account_by_id, accounts, observation_months
        )
        hinted = rows[0].get("suggested_frequency") or "unknown"
        desc = " ".join(r.get("description", "") for r in rows).upper()
        # A cadence printed on the statement itself is the document speaking, so
        # it outranks both the model's hint and date inference.
        # Otherwise the hint is accepted only if the postings can support it.
        if ("ANNUAL" in desc or "YEARLY" in desc or "QUARTER" in desc
                or "MONTHLY" in desc or "FORTNIGHT" in desc or "WEEKLY" in desc):
            freq = (
                "annual" if ("ANNUAL" in desc or "YEARLY" in desc)
                else "quarterly" if "QUARTER" in desc
                else "fortnightly" if "FORTNIGHT" in desc
                else "weekly" if "WEEKLY" in desc
                else "monthly"
            )
        elif hinted in {"weekly", "fortnightly", "monthly", "quarterly", "annual"} and hint_is_supported(
            hinted, len(rows), stream_months
        ):
            inferred = detect_frequency(dates)
            # Veto a cadence hint only when the dates are irregular AND the
            # amounts are multi-modal. A genuine fortnightly salary seen
            # through overlapping statements (gaps 25, 4, 28) is irregular in
            # the dates but all one amount — the hint is still right. Barfoot
            # ($2,880 rent + $54 fees, gaps [12,18,11,5,13,2,2]) fails both.
            amounts = [abs(float(r["amount"])) for r in rows]
            multi_modal = len({round(a, 2) for a in amounts}) > 1 and (
                max(amounts) > 2 * min(amounts) if amounts else False
            )
            freq = "irregular" if inferred == "irregular" and multi_modal else hinted
            # Weekly cadence with wildly different ticket sizes is a shopping
            # habit, not a bill. Honouring weekly on the largest shop is how
            # FU MARKET $222 × 52/12 became $963 from $645 of actual spend.
            if (
                freq in {"weekly", "fortnightly"}
                and category in {
                    "food_grocery_clothing_personal_care",
                    "transport",
                    "recreation_entertainment",
                }
                and amounts
                and max(amounts) > 3 * min(amounts)
            ):
                freq = "irregular"
        else:
            freq = detect_frequency(dates)
            if freq == "unknown":
                # One sighting cannot establish a grocery/dining/retail rhythm.
                # Treating it as irregular used to monthlyise Blue Sport $749.99
                # and Homeware $500 over the window.
                if len(rows) < 2:
                    freq = "one_off"
                elif category in {
                    "food_grocery_clothing_personal_care",
                    "transport",
                    "recreation_entertainment",
                    "other",
                }:
                    freq = "irregular"
                else:
                    freq = "monthly"

        income_amounts = [abs(float(r["amount"])) for r in rows]
        if (
            category in INCOME
            and freq == "monthly"
            and len(income_amounts) >= 2
            and max(income_amounts) > 2 * min(income_amounts)
        ):
            # $8,882 in July next to $3,500 in May is not an $8,881 monthly salary.
            freq = "irregular"

        typical = dominant_cluster_amount([r["amount"] for r in rows])
        run_rate = sum(abs(float(r["amount"])) for r in rows) / stream_months
        business_flag = _stream_business_flag(rows)
        business = business_flag == "yes"
        if freq == "irregular":
            # Normalise over the statement window of the account(s) this
            # stream actually appears in — not the merchant's own first-to-
            # last span, and not a longer household window from another
            # account. Three rent payments inside one month on a two-month
            # ANZ statement are two months of rent, not $7,200, and not a
            # 3.02-month Kiwibank discount either.
            monthly = (
                sum(abs(r["amount"]) for r in rows if r["direction"] == "outflow")
                / stream_months
            )
            # Repeating rent of $2,880 plus catch-up/fees must not average to
            # $4,116: the repeating amount is the rent, and the extras stay
            # visible on Part 2 rather than being monthlyised.
            #
            # When that amount posts more often than the window has months,
            # the engine still reports $2,880. Four postings in 3.02 months
            # can be a tenancy that bills fortnightly, a catch-up after
            # arrears, or a second property - and those have different
            # servicing consequences that no amount of arithmetic can tell
            # apart. Guessing 4/3.02 and writing $3,811 would put a number
            # nobody can source into recommended living. So the cadence is
            # reported as a question for the underwriter, with the figure the
            # cadence reading would give, and the money does not move.
            rent_cluster_n = dominant_cluster_size([r["amount"] for r in rows])
            if category == "rent_board_paid" and rent_cluster_n >= 2:
                monthly = monthly_equivalent(typical, "monthly")
                cadence = rent_cluster_n / stream_months
                if cadence > 1.0:
                    rent_cadence_notes.append(
                        {
                            "topic": "Rent cadence",
                            "note": (
                                f"{merchant}: repeating ${typical:.2f} posted "
                                f"{rent_cluster_n} times in {stream_months:.2f} months "
                                f"(not a clean monthly cycle). Reported monthly rent is "
                                f"the repeating amount, ${monthly:.2f}. Read as a cadence "
                                f"instead it would be ${typical * cadence:.2f}/month, and "
                                f"the all-in run-rate is ${run_rate:.2f} - the engine uses "
                                f"neither. Confirm the contracted rent and what the extra "
                                f"postings are (fortnightly tenancy, arrears catch-up, or "
                                f"a second property) before relying on this line."
                            ),
                            "requires_signoff": True,
                        }
                    )
        elif freq == "one_off" or freq == "unknown":
            monthly = 0.0
        else:
            monthly = monthly_equivalent(typical, freq)

        dates_observed = sorted({r["date"] for r in rows})
        rent_cluster_n = dominant_cluster_size([r["amount"] for r in rows])
        rent_cadence_adjusted = (
            freq == "irregular"
            and category == "rent_board_paid"
            and rent_cluster_n >= 2
        )
        calculation_basis = (
            (
                (
                    f"dominant repeating amount; extras not monthlyised "
                    f"({rent_cluster_n} postings in {stream_months:.2f} months "
                    f"- see the Rent cadence note)"
                    if rent_cluster_n / stream_months > 1.0
                    else "dominant repeating amount; extras not monthlyised"
                )
                if rent_cadence_adjusted
                else f"observed outflows / {stream_months:.2f} months{window_clause}"
            )
            if freq == "irregular"
            else "excluded: one-off/unknown cadence"
            if freq in {"one_off", "unknown"}
            else {
                "weekly": "average amount × 52 / 12",
                "fortnightly": "average amount × 26 / 12",
                "monthly": "average amount",
                "quarterly": "average amount / 3",
                "annual": "average amount / 12",
            }[freq]
        )
        calc = {
            "merchant": merchant,
            "category": category,
            "account_id": stream_account_id,
            "dates_observed": dates_observed,
            "average_amount": round(typical, 2),
            "dominant_amount": round(typical, 2),
            "observed_run_rate": round(run_rate, 2),
            "assessed_frequency": freq,
            "calculated_monthly_impact": round(monthly, 2),
            "calculation_basis": calculation_basis,
            "include": bool(rows[0].get("include")) and not business,
            "observations": len(rows),
            "is_business": business_flag,
        }
        calculations.append(calc)

        if category == "utilities":
            subtype = next((r.get("utility_type") for r in rows if r.get("utility_type")), None) or "other"
            utility_monthly[subtype] += monthly
        if category == "insurance":
            subtype = next((r.get("insurance_type") for r in rows if r.get("insurance_type")), None) or "other"
            insurance_monthly[subtype] += monthly

        if category in INCOME and rows[0]["direction"] == "inflow":
            income_rows.append(
                {
                    "source": merchant,
                    "type": category,
                    "amount_observed": typical,
                    "frequency": freq,
                    "monthly_equivalent": round(monthly_equivalent(typical, freq if freq != "unknown" else "irregular"), 2),
                    "regularity": _income_regularity(freq, len(rows)),
                    "evidence": ", ".join(sorted({r["date"] for r in rows})),
                }
            )
            # Income must be monthlyised the same way spending is, or the two
            # sides of the assessment disagree in the applicant's favour. A
            # single IRD refund of $4,217.53 was being reported as $4,217.53 a
            # month on top of a $3,459 salary - the file read as 122% more
            # income than the statements show. Meanwhile a one-off *expense*
            # contributes $0 a month. Both errors point the same way: towards
            # lending more than the evidence supports.
            if freq in {"one_off", "unknown"}:
                # Real money, but not a monthly amount. Show it, count it as
                # nothing recurring, and say why.
                income_rows[-1]["monthly_equivalent"] = 0.0
                income_rows[-1]["basis"] = (
                    "one-off receipt: listed, not counted as recurring income"
                )
            elif freq == "irregular":
                income_rows[-1]["monthly_equivalent"] = round(
                    sum(abs(r["amount"]) for r in rows) / stream_months, 2
                )
                income_rows[-1]["basis"] = (
                    f"observed receipts / {stream_months:.2f} months{window_clause}"
                )

        if category in SAVINGS_GIVING:
            savings_giving += monthly
            category_monthly[category] += monthly
        elif category in RECOMMENDED and not business:
            category_monthly[category] += monthly
        if business and rows[0]["direction"] == "outflow":
            business_monthly += monthly
        elif category == "one_off":
            for r in rows:
                one_offs.append(
                    {
                        "date": r["date"],
                        "description": r["description"],
                        "amount": r["amount"],
                        "reason": r.get("reason") or "one_off",
                    }
                )
        if freq == "one_off" and category != "one_off" and rows[0]["direction"] == "outflow":
            for r in rows:
                one_offs.append(
                    {
                        "date": r["date"],
                        "description": r["description"],
                        "amount": r["amount"],
                        "reason": r.get("reason") or "single observation - no cadence provable",
                    }
                )

        for r in rows:
            line_include = bool(r["include"]) and not business and freq != "one_off"
            if category in INCOME or category in EXCLUSIONS or category in SAVINGS_GIVING:
                line_include = False
            exclusion = ""
            if not line_include:
                # Trading receipts are checked before the is_business branch:
                # they are flagged is_business too, and "business /
                # non-household" would describe them as spending.
                if category == BUSINESS_RECEIPTS:
                    exclusion = (
                        r.get("reason")
                        or "side-business gross receipts, not net profit"
                    )
                elif business:
                    why = r.get("business_reason") or "business / non-household"
                    exclusion = why if why.startswith("business") else f"business / non-household: {why}"
                elif category in INCOME:
                    exclusion = "income"
                elif category == "unclear":
                    if not r.get("classified"):
                        exclusion = "no classification joined"
                    else:
                        exclusion = r.get("reason") or "model low confidence / unclear"
                elif freq == "one_off":
                    exclusion = "single observation - no cadence provable"
                elif category in EXCLUSIONS:
                    exclusion = category
                elif category in SAVINGS_GIVING:
                    exclusion = "savings / giving - listed, not recommended"
            acct = account_by_id.get(r.get("account_id")) or {}
            line_items.append(
                {
                    "date": r["date"],
                    "description": r["description"],
                    "amount": r["amount"],
                    "direction": r.get("direction") or "info",
                    "frequency": freq,
                    "include": "Yes" if line_include else "No",
                    "category": category,
                    "transaction_id": r["transaction_id"],
                    "source_file": r.get("source_file"),
                    "account": acct.get("account_label") or acct.get("institution") or "Not provided in binder",
                    "exclusion_reason": exclusion,
                    "reason": r.get("reason") or "",
                    "classified": bool(r.get("classified")),
                    "merchant": r.get("merchant_normalized") or None,
                    "confidence": r.get("confidence"),
                    "subcategory": _closed_subcategory(r),
                    "review_type": _review_type(category, business_flag),
                    "needs_review": _review_type(category, business_flag) is not None,
                    "is_business": business_flag,
                }
            )

    for r in joined:
        if not r.get("extract_duplicate"):
            continue
        acct = account_by_id.get(r.get("account_id")) or {}
        line_items.append(
            {
                "date": r["date"],
                "description": r["description"],
                "amount": r["amount"],
                "direction": r.get("direction") or "info",
                "frequency": "one_off",
                "include": "No",
                "category": r.get("category"),
                "transaction_id": r["transaction_id"],
                "source_file": r.get("source_file"),
                "account": acct.get("account_label") or acct.get("institution") or "Not provided in binder",
                "exclusion_reason": "duplicate extraction (descriptions match after bank prefix/suffix strip)",
                "reason": r.get("reason") or "",
                "classified": bool(r.get("classified")),
                "merchant": r.get("merchant_normalized") or None,
                "confidence": r.get("confidence"),
                "subcategory": _closed_subcategory(r),
                "review_type": None,
                "needs_review": True,
                "is_business": r.get("is_business") or "no",
            }
        )

    recommended = sum(category_monthly[k] for k in RECOMMENDED)
    part1 = []
    for key, label in PART1_ROWS:
        if key == "utilities":
            notes = "; ".join(f"{k}: {v:.2f}" for k, v in sorted(utility_monthly.items())) or "No utility transactions identified"
        elif key == "insurance":
            notes = "; ".join(f"{k}: {v:.2f}" for k, v in sorted(insurance_monthly.items())) or "No insurance transactions identified"
        elif key == "recreation_entertainment":
            notes = f"Observed discretionary spend normalised over {observation_months:.2f} statement months"
        elif key == "monthly_subscriptions":
            notes = "See Part 2 calculation table for merchant cadence conversions"
        else:
            notes = f"Computed in code over {observation_months:.2f} statement months"
        part1.append(
            {
                "category": label,
                "monthly_equivalent": round(category_monthly.get(key, 0.0), 2),
                "notes": notes,
            }
        )
    part1.append({"category": "TOTAL RECURRING LIVING", "monthly_equivalent": round(recommended, 2), "notes": "MODEL DRAFT"})
    part1.append({"category": "TOTAL SAVINGS AND GIVING", "monthly_equivalent": round(savings_giving, 2), "notes": "MODEL DRAFT"})
    part1.append(
        {
            "category": "TOTAL ONE-OFF EXCLUDED",
            "monthly_equivalent": round(sum(x["amount"] for x in one_offs), 2),
            "notes": "MODEL DRAFT - raw sum, not monthlyised",
        }
    )
    part1.append({"category": "RECOMMENDED MONTHLY LIVING", "monthly_equivalent": round(recommended, 2), "notes": "MODEL DRAFT"})
    part1.append(
        {
            "category": "BUSINESS EXPENSES (not in recommended)",
            "monthly_equivalent": round(business_monthly, 2),
            "notes": (
                "NOT ASSESSED: no classification set is_business — recommended living may include business spend"
                if business_classification_missing
                else "Model-flagged business spend — reported, not household living"
            ),
        }
    )

    # Part 5 merchants: annualised recurring living, computed from the same
    # monthly stream values used in Part 1 (never relabel raw observed spend).
    annualised: dict[tuple[str, str], float] = defaultdict(float)
    annual_basis: dict[tuple[str, str], list[str]] = defaultdict(list)
    hits: dict[str, int] = defaultdict(int)
    for calc in calculations:
        if calc["include"] and calc["category"] in RECOMMENDED and calc["assessed_frequency"] not in {"one_off", "unknown"}:
            key = (calc["merchant"], calc["category"])
            annualised[key] += calc["calculated_monthly_impact"] * 12
            annual_basis[key].append(calc["calculation_basis"])
    for row in joined:
        if row["direction"] != "info":
            hits[row["merchant_normalized"]] += 1
    top = sorted(annualised.items(), key=lambda kv: kv[1], reverse=True)[:10]

    part4, liability_status = _liability_rows(accounts, joined, calculations)
    account_conduct = _conduct_rows(accounts)
    conduct_flags = sum(
        1 for row in account_conduct
        for check in (row.get("conduct") or {}).values()
        if isinstance(check, dict) and check.get("identified")
    )
    discretionary = round(category_monthly.get("recreation_entertainment", 0.0), 2)
    unclear_manual = sum(1 for r in joined if r["category"] in {"unclear", "underwriter_manual"})
    extraction_errors = canonical.get("errors") or []
    applicant = canonical.get("applicant") or {
        "Full Name(s)": "Not provided in binder",
        "Age(s)": "Not provided in binder",
        "Dependants": "Not provided in binder",
        "Address and living situation": "Not provided in binder",
    }
    gaps = evidence_gaps(
        joined, accounts, applicant, assessment_date, insurance_monthly, utility_monthly
    )

    # The trading receipts get a line of their own in Part 1.4, because an
    # underwriter should not have to find $2,000 a month of business turnover
    # by reading Part 5. It is one line, it says GROSS in the column a reader
    # checks for gross-versus-net, and it is left out of
    # audit.assessable_income_monthly - what a bank statement evidences here
    # is money arriving, not profit, and servicing runs on profit.
    trading = next(
        (g for g in gaps if g["topic"] == "Unassessed receipts - possible trading income"),
        None,
    )
    if trading:
        credits = [
            r for r in joined
            if r.get("direction") == "inflow"
            and r.get("category") in {BUSINESS_RECEIPTS, "unclear", "underwriter_manual"}
            and 0 < abs(float(r.get("amount") or 0)) <= SIDE_INCOME_MAX_TICKET
        ]
        total = sum(abs(float(r.get("amount") or 0)) for r in credits)
        months = _observation_months(accounts, credits)
        payers = {str(r.get("merchant_normalized") or r.get("description") or "").strip().upper()
                  for r in credits}
        payers.discard("")
        dates = sorted(str(r.get("date"))[:10] for r in credits)
        income_rows.append({
            "source": f"Side business (unassessed) - {len(payers)} payers",
            "type": SIDE_INCOME_TYPE,
            "amount_observed": round(total, 2),
            "frequency": "irregular",
            "monthly_equivalent": round(total / months, 2),
            "regularity": _income_regularity("irregular", len(credits)),
            "gross_net": (
                "GROSS RECEIPTS - not net profit. Excluded from assessable income; "
                "obtain business financials."
            ),
            "evidence": (
                f"{len(credits)} credits, {dates[0]} to {dates[-1]}" if dates else "no dates"
            ),
        })

    assessable_income_monthly = round(
        sum(
            float(r.get("monthly_equivalent") or 0)
            for r in income_rows
            if r.get("type") != SIDE_INCOME_TYPE
        ),
        2,
    )
    underwriter_notes = [
        {"topic": "File quality", "note": f"{len(accounts)} statement records; {len(txns)} canonical rows; {len(extraction_errors)} extraction errors.", "requires_signoff": bool(extraction_errors)},
        {
            "topic": "Account conduct",
            "note": (
                "NOT ASSESSABLE from extract: no running balance / limit / fee-code fields."
                if not any(
                    isinstance((row.get("conduct") or {}).get("arrears_or_overdrawn"), dict)
                    and "identified" in ((row.get("conduct") or {}).get("arrears_or_overdrawn") or {})
                    for row in account_conduct
                )
                else f"{conduct_flags} conduct exceptions identified across accepted statements."
            ),
            "requires_signoff": True if not conduct_flags else bool(conduct_flags),
        },
        {"topic": "Liabilities", "note": f"{len(part4)} evidenced facilities; status: {liability_status}.", "requires_signoff": bool(part4)},
        {"topic": "Discretionary spend", "note": f"Recreation and entertainment monthly equivalent: {discretionary:.2f}.", "requires_signoff": discretionary > 0},
        {"topic": "Unclear/manual", "note": f"{unclear_manual} transactions require manual review or remain unclear.", "requires_signoff": unclear_manual > 0},
        {
            "topic": "Evidence gaps",
            "note": (
                f"{len(gaps)} evidence gap(s) detected - see the Evidence gaps block: "
                + "; ".join(g["topic"] for g in gaps)
                if gaps
                else "No evidence gaps detected by the automated checks."
            ),
            "requires_signoff": bool(gaps),
        },
    ]
    # Info rows - opening balances, `Ref:` continuations, the international
    # transaction fee lines - move no money and are deliberately kept off the
    # classification worklist. Counting them as join misses reported 68
    # unclassified rows on a file whose money rows were fully classified but
    # two, and an underwriter reading that goes looking for a problem that is
    # not there.
    join_miss = sum(
        1 for r in joined
        if r["category"] == "unclear"
        and not r.get("classified")
        and r.get("direction") != "info"
    )
    model_unclear = sum(
        1 for r in joined
        if r["category"] == "unclear" and r.get("classified")
    )
    if join_miss or model_unclear:
        underwriter_notes.append(
            {
                "topic": "Unclear sources",
                "note": (
                    f"{join_miss} join-miss (no classification); "
                    f"{model_unclear} model unclear/low confidence."
                ),
                "requires_signoff": True,
            }
        )
    unclear_in = [r for r in joined if r["category"] == "unclear" and r.get("direction") == "inflow"]
    unclear_out = [r for r in joined if r["category"] == "unclear" and r.get("direction") == "outflow"]
    if unclear_in or unclear_out:
        in_sum = sum(abs(float(r.get("amount") or 0)) for r in unclear_in)
        out_sum = sum(abs(float(r.get("amount") or 0)) for r in unclear_out)
        underwriter_notes.append(
            {
                "topic": "Unclear by direction",
                "note": (
                    f"{len(unclear_in)} inflow ${in_sum:.2f}; "
                    f"{len(unclear_out)} outflow ${out_sum:.2f}."
                ),
                "requires_signoff": True,
            }
        )
    # The payer-name rule books person-name outflows as internal transfers,
    # which drops them out of "Unclear by direction" and out of living
    # expenses with no other trace: part2 leaves needs_review False and the
    # worklist never sees them. Say how much it removed, because a recurring
    # payment to a person can be rent, board or child support.
    payer_out = [
        r for r in joined
        if r["category"] == "internal_transfer"
        and str(r.get("reason") or "").startswith("payer name outflow:")
    ]
    if payer_out:
        payer_out_sum = sum(abs(float(r.get("amount") or 0)) for r in payer_out)
        underwriter_notes.append(
            {
                "topic": "Person-name outflows excluded",
                "note": (
                    f"{len(payer_out)} outflow ${payer_out_sum:.2f} booked as internal "
                    f"transfers from the payee name, excluded from living expenses. "
                    f"Confirm none is rent, board or child support."
                ),
                "requires_signoff": True,
            }
        )
    underwriter_notes.extend(rent_cadence_notes)
    # The model answered is_business on every row and never once said yes,
    # while leaving some rows unresolved. "Nothing was found" and "some rows
    # could not be decided" print the same $0 in Part 1, so say which it is.
    # Outflows only, to match BUSINESS EXPENSES itself: business_monthly sums
    # spending. Side-business *receipts* are flagged is_business too, and
    # counting those as evidence that business spend was assessed would
    # silence this note in exactly the file that needs it.
    _spend = [r for r in joined if r.get("direction") == "outflow"]
    business_yes = sum(1 for r in _spend if r.get("is_business") == "yes")
    business_review = sum(1 for r in _spend if r.get("is_business") == "review")
    if not business_classification_missing and business_yes == 0 and business_review:
        underwriter_notes.insert(
            0,
            {
                "topic": "Business spend not resolved",
                "note": (
                    f"No row is marked as business spend, but {business_review} row(s) "
                    f"came back unresolved. Business expenses report as 0.00 and every "
                    f"unresolved row is inside recommended living. Zero here means "
                    f"undecided, not absent."
                ),
                "requires_signoff": True,
            },
        )
    if business_classification_missing:
        underwriter_notes.insert(
            0,
            {
                "topic": "Business classification missing",
                "note": (
                    "No classification in this run set is_business, so recommended "
                    "living may include business spend. This was not assessed — "
                    "not the same as finding no business spend."
                ),
                "requires_signoff": True,
            },
        )

    result = {
        "assessment_date": assessment_date,
        "applicant": applicant,
        "accounts": accounts,
        "document_index": canonical.get("document_index") or [
            {
                "institution": a.get("institution"),
                "account_label": a.get("account_label") or "Not provided in binder",
                "account_type": a.get("account_type"),
                "period_start": a.get("period_start"),
                "period_end": a.get("period_end"),
                "days_covered": a.get("days_covered"),
                "days_old": a.get("days_old"),
                "source_file": a.get("source_file"),
            } for a in accounts if a.get("is_statement", True)
        ],
        "account_conduct": account_conduct,
        "income": income_rows,
        "part1": part1,
        "part2": sorted(line_items, key=lambda r: r["date"]),
        "part2_calculations": sorted(calculations, key=lambda r: (r["category"], r["merchant"])),
        "part3": one_offs,
        "part4": part4,
        "liability_evidence_status": liability_status,
        "subtype_breakdowns": {
            "utilities": [{"subtype": k, "monthly_equivalent": round(v, 2)} for k, v in sorted(utility_monthly.items())],
            "insurance": [{"subtype": k, "monthly_equivalent": round(v, 2)} for k, v in sorted(insurance_monthly.items())],
        },
        "recommended_monthly_living": round(recommended, 2),
        "business_monthly": round(business_monthly, 2),
        "part5": {
            "top_merchants": [
                {
                    "merchant": key[0],
                    "annual_spend": round(value, 2),
                    "category": key[1],
                    "calculation_basis": "; ".join(sorted(set(annual_basis[key]))),
                }
                for key, value in top
            ],
            "high_frequency": sorted(
                [{"merchant": m, "hits": n} for m, n in hits.items() if n >= 3],
                key=lambda r: (-r["hits"], r["merchant"]),
            ),
            "evidence_gaps": gaps,
            "underwriter_notes": underwriter_notes,
        },
        "audit": {
            "transaction_count": len(txns),
            "assessable_income_monthly": assessable_income_monthly,
            # What C9 actually wants to know. One merchant classification
            # covers every row of that merchant, so comparing the number of
            # classification objects against the number of transactions is a
            # comparison between two different things - 238 merchants will
            # never equal 611 rows. This counts rows that came out of the
            # join with no classification at all.
            "join_miss_rows": sum(
                1 for r in joined
                if not r.get("classified") and r.get("direction") != "info"
            ),
            "classified_rows": sum(1 for r in joined if r.get("classified")),
            # Rows the model left out that merchant memory filled. Counted
            # inside classified_rows; reported apart so a reader can see how
            # much of the file rests on an earlier run rather than this one.
            "memory_filled_rows": sum(
                1 for r in joined
                if r.get("classification_source") == "memory" and r.get("direction") != "info"
            ),
            # New payer names are deliberately not remembered. This is the
            # generic inflow rule's contribution on the current binder.
            "payer_name_filled_rows": sum(
                1 for r in joined
                if r.get("classification_source") == "payer_name"
                and r.get("direction") != "info"
            ),
            # The names behind join_miss_rows, so a repair pass has something
            # to act on after the HTTP layer drops part2. Capped; the count
            # above stays authoritative.
            "unclassified_merchants": unclassified_merchants(joined),
            "unclassified_merchants_truncated": len(
                {
                    (
                        str(r.get("merchant_normalized") or "").strip()
                        or str(r.get("description") or "").strip(),
                        str(r.get("direction") or "outflow"),
                    )
                    for r in joined
                    if not r.get("classified") and r.get("direction") != "info"
                }
            ) > UNCLASSIFIED_MERCHANT_CAP,
            "side_business_gross_monthly": round(
                sum(
                    float(r.get("monthly_equivalent") or 0)
                    for r in income_rows
                    if r.get("type") == SIDE_INCOME_TYPE
                ),
                2,
            ),
            "info_rows_zeroed": sum(1 for t in txns if t.get("direction") == "info"),
            "rent_monthly": round(category_monthly.get("rent_board_paid", 0.0), 2),
            "is_business_classifications": n_explicit_business,
            "business_classification_missing": business_classification_missing,
        },
    }
    from report_view_fields import build_observed_fields  # noqa: E402

    result.update(build_observed_fields(canonical, joined, accounts, result))
    return result
