# -*- coding: utf-8 -*-
"""Akahu Apply direct-PDF ingestion and canonical transaction adapter.

This module deliberately does not call Document Intelligence. It uploads PDFs
from the configured private Blob binder to Akahu Apply, waits for Akahu's
resources/report, and converts the report's paginated JSON into our canonical
batch and the project's classification contract.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from zoneinfo import ZoneInfo
from typing import Any

from extract_normalize import ExtractionError, normalize_merchant, read_binder

AKAHU_BASE_URL = os.environ.get("AKAHU_APPLY_BASE_URL", "https://api.apply.akahu.nz/v1").rstrip("/")
MAX_PDF_BYTES = 50 * 1024 * 1024
POLL_SECONDS = max(2, int(os.environ.get("AKAHU_POLL_SECONDS", "4")))
MAX_WAIT_SECONDS = max(30, int(os.environ.get("AKAHU_MAX_WAIT_SECONDS", "45")))
RESUME_DELAY_SECONDS = 20


class AkahuError(ExtractionError):
    """Akahu API or document processing failed."""


class AkahuInputError(ExtractionError):
    """Invalid caller input or unsupported Blob file."""


class AkahuPendingError(AkahuError):
    """Akahu is still processing; retain its IDs so the caller can resume."""

    def __init__(self, application_id: str, report_id: str | None = None):
        self.application_id = application_id
        self.report_id = report_id
        detail = f"Akahu is still processing application {application_id}"
        if report_id:
            detail += f" (report {report_id})"
        super().__init__(detail)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so bearer credentials or one-use upload URLs stay scoped."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _api_key() -> str:
    value = os.environ.get("AKAHU_APPLY_API_KEY", "").strip()
    if not value:
        raise AkahuError("AKAHU_APPLY_API_KEY is not configured on this Function App")
    if value.upper().startswith("REPLACE_WITH_") or value.upper().startswith("YOUR_"):
        raise AkahuError(
            "AKAHU_APPLY_API_KEY still contains the setup placeholder; replace it in "
            "Function App > Settings > Environment variables before running an assessment"
        )
    return value


def _request(path: str, *, method: str = "GET", payload: dict | None = None,
             data: bytes | None = None, content_type: str = "application/json") -> Any:
    url = path if path.startswith("https://") else f"{AKAHU_BASE_URL}/{path.lstrip('/')}"
    headers = {"Accept": "application/json"}
    if urllib.parse.urlsplit(url).hostname == urllib.parse.urlsplit(AKAHU_BASE_URL).hostname:
        headers["Authorization"] = f"Bearer {_api_key()}"
    body = data
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif data is not None:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        opener = urllib.request.build_opener(_NoRedirects)
        with opener.open(request, timeout=30) as response:
            raw = response.read()
            if not raw:
                return None
            response_type = response.headers.get("Content-Type", "")
            return json.loads(raw) if "json" in response_type.lower() else raw
    except urllib.error.HTTPError as exc:
        detail = exc.read(2000).decode("utf-8", errors="replace")
        raise AkahuError(f"Akahu API {method} {urllib.parse.urlsplit(url).path} returned HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AkahuError(f"Akahu API request failed ({type(exc).__name__})") from exc


def _items(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        rows = payload.get("items")
        if isinstance(rows, list):
            return [item for item in rows if isinstance(item, dict)]
    return []


def _list_all(path: str) -> list[dict]:
    """Read every page; Apply's cursor may be null, a string, or {next: ...}."""
    rows: list[dict] = []
    cursor = None
    seen: set[str] = set()
    while True:
        url = path
        if cursor:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"cursor": cursor})
        page = _request(url)
        rows.extend(_items(page))
        token = page.get("cursor") if isinstance(page, dict) else None
        if isinstance(token, dict):
            token = token.get("next")
        if not token:
            return rows
        token = str(token)
        if token in seen:
            raise AkahuError("Akahu pagination repeated a cursor; refusing to omit or duplicate transactions")
        seen.add(token)
        cursor = token


def _date(value: Any) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # Akahu timestamps are UTC. The statement's posted date is the New
        # Zealand local date; taking .date() from UTC moves evening postings
        # back by one day during NZ business hours.
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(ZoneInfo("Pacific/Auckland"))
        return parsed.date().isoformat()
    except ValueError:
        return None


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _category_name(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    return str(value or "").strip()


def _map_account_type(value: Any) -> str:
    return {
        "DEPOSITORY": "everyday",
        "CREDIT CARD": "credit_card",
        "LOAN": "loan",
        "TERM DEPOSIT": "savings",
        "KIWISAVER": "savings",
    }.get(str(value or "").upper(), "other")


# Apply category and NZFCC mappings to the existing New Zealand servicing
# taxonomy. Broad/ambiguous signals are intentionally left for Agent review.
_NZFCC_TO_CATEGORY = {
    "supermarkets and grocery stores": "food_grocery_clothing_personal_care",
    "bakeries": "food_grocery_clothing_personal_care",
    "convenience stores": "food_grocery_clothing_personal_care",
    "clothing, shoes and personal care": "food_grocery_clothing_personal_care",
    "clothing, shoes & personal care": "food_grocery_clothing_personal_care",
    "fuel stations": "transport",
    "parking services": "transport",
    "bus and shuttle transport services": "transport",
    "taxi, rideshare, and on-demand transport services": "transport",
    "transport services (not elsewhere classified)": "transport",
    "gyms, fitness, aquatic facilities, yoga, pilates": "monthly_subscriptions",
    "media and entertainment streaming services": "monthly_subscriptions",
    "cafes and restaurants": "recreation_entertainment",
    "fast food stores": "recreation_entertainment",
    "liquor stores": "recreation_entertainment",
    "doctors and physicians": "medical",
    "pharmacies": "medical",
    "telecommunication services": "utilities",
    "salary or wages": "salary_wages",
    "self employed income": "business_receipts",
    "expense reimbursements": "reimbursement",
    "merchant refunds or rebates": "reimbursement",
    "tax refunds or credits": "reimbursement",
}

_SPENDING_TO_CATEGORY = {
    "food": "food_grocery_clothing_personal_care",
    "transport": "transport",
    "entertainment": "recreation_entertainment",
    "utilities": "utilities",
    "medical costs": "medical",
}

_AMBIGUOUS_NZFCC_INCOME = {
    "peer to peer", "cash withdrawals", "business software and cloud services",
    "insurance", "government services", "national government services",
    "tax payments", "real estate services", "general retail stores",
    "home furnishing and repair stores", "financial services",
    "foreign exchange and money transfer services", "primary and secondary schools",
    "sports equipment and supplies", "stationery and office supplies",
    "car, truck, and motorcycle dealers",
    "cigarette, vape, and other smoking products", "variety stores",
}


def _mapped_classification(txn: dict, direction: str) -> dict | None:
    nzfcc = _category_name(txn.get("nzfcc"))
    spending = _category_name(txn.get("spending_category"))
    income = _category_name(txn.get("income_category"))
    action = str(txn.get("action") or "").lower()
    category = _NZFCC_TO_CATEGORY.get(nzfcc.lower())
    utility_type = None
    insurance_type = None
    income_type = None
    frequency = None

    if action == "transfer":
        category = "internal_transfer"
    elif direction == "inflow":
        # Specific NZFCC labels take precedence over Akahu's broad income
        # category. In particular, reimbursements and self-employed receipts
        # must not become wages just because the income_category says
        # "Regular employment income".
        if category == "salary_wages":
            income_type = "salary_wages"
        elif category == "benefit":
            income_type = "benefit"
        elif category == "business_receipts":
            income_type = "business_receipts"
        elif category == "reimbursement":
            pass
        elif nzfcc.lower() in _AMBIGUOUS_NZFCC_INCOME:
            category = None
        elif income in {"Regular employment income", "Irregular employer income"}:
            # Use the broad income hint only when NZFCC does not contradict it.
            category, income_type = "salary_wages", "salary_wages"
            if income == "Irregular employer income":
                frequency = "irregular"
        elif income == "Government - standard":
            category, income_type = "benefit", "benefit"
        else:
            # Akahu's broad "Other" is not enough evidence to count a credit
            # as assessable income, rent, or internal transfer.
            category = None
    else:
        category = category or _SPENDING_TO_CATEGORY.get(spending.lower())

    # Broad utility/insurance labels lack the subtype this project's contract
    # requires. Use a safe explicit subtype only when the NZFCC is specific.
    if category == "utilities":
        utility_type = "phone_mobile" if "telecommunication" in nzfcc.lower() else "other_utility"
    if category == "insurance":
        insurance_type = "other_insurance"

    # Childcare & education, household, financial services, cash, person-to-
    # person inflows and business-like spend need applicant context.
    if action != "transfer" and nzfcc.lower() in _AMBIGUOUS_NZFCC_INCOME:
        category = None

    if not category:
        return None
    living = category in {
        "transport", "utilities", "insurance", "food_grocery_clothing_personal_care",
        "recreation_entertainment", "monthly_subscriptions", "education",
        "kiwisaver_savings_investments", "childcare_child_support", "donations_tithings",
        "rent_board_paid", "medical", "extracurricular", "other",
    }
    reason_parts = ["Akahu Apply category"]
    if nzfcc:
        reason_parts.append(f"NZFCC: {nzfcc}")
    if spending:
        reason_parts.append(f"spending category: {spending}")
    if income:
        reason_parts.append(f"income category: {income}")
    row = {
        "transaction_id": str(txn.get("_id") or ""),
        "category": category,
        "include_in_living_expenses": bool(living and direction == "outflow"),
        "confidence": 0.9 if nzfcc else 0.75,
        "reason": "; ".join(reason_parts)[:400],
    }
    if category == "insurance":
        row["insurance_type"] = insurance_type
    if category == "utilities":
        row["utility_type"] = utility_type
    if income_type:
        row["income_type"] = income_type
    if frequency:
        row["suggested_frequency"] = frequency
    if category == "business_receipts":
        row.update({"is_business": "yes", "business_reason": "Akahu NZFCC identifies self-employed income; gross receipts are not net profit"})
    return row


def _pending_worklist(transactions: list[dict], canonical_rows: list[dict], mapped_ids: set[str]) -> list[dict]:
    """One compact work item per unresolved merchant, matching the existing agent contract."""
    groups: dict[str, dict] = {}
    by_id = {row["transaction_id"]: row for row in canonical_rows}
    for txn in transactions:
        tid = str(txn.get("_id") or "")
        if tid in mapped_ids or tid not in by_id:
            continue
        row = by_id[tid]
        merchant = str(row.get("merchant_normalized") or row["description"] or "UNKNOWN").strip().upper()
        direction = str(row.get("direction") or "info")
        key = f"{merchant}\0{direction}"
        bucket = groups.setdefault(key, {"merchant": merchant, "direction": direction, "transaction_count": 0, "total_amount": 0.0, "example": row["description"][:100], "akahu_nzfcc": _category_name(txn.get("nzfcc")), "akahu_spending_category": _category_name(txn.get("spending_category")), "akahu_income_category": _category_name(txn.get("income_category"))})
        bucket["transaction_count"] += 1
        bucket["total_amount"] = round(bucket["total_amount"] + row["amount"], 2)
    return sorted(groups.values(), key=lambda item: (-item["transaction_count"], item["merchant"]))


def _convert_report(accounts: list[dict], transactions: list[dict], data_sources: list[dict],
                    assessment_date: str) -> tuple[dict, list[dict], dict]:
    account_by_id: dict[str, dict] = {}
    source_names = {str(item.get("_id")): str(item.get("name") or item.get("filename") or "Akahu statement") for item in data_sources if item.get("_id")}
    for account in accounts:
        periods = account.get("periods") or []
        starts = [_date(p.get("start")) for p in periods if _date(p.get("start"))]
        ends = [_date(p.get("end")) for p in periods if _date(p.get("end"))]
        if not starts or not ends:
            continue
        first = min(periods, key=lambda p: _date(p.get("start")) or "9999-99-99")
        last = max(periods, key=lambda p: _date(p.get("end")) or "0000-00-00")
        account_id = str(account.get("_id") or "")
        account_by_id[account_id] = account
        start, end = min(starts), max(ends)
        try:
            days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        except ValueError:
            days = 0
        source_file = ", ".join(dict.fromkeys(source_names.get(str(p.get("_source")), "Akahu PDF statement") for p in periods))
        account["_canonical"] = {
            "account_id": account_id,
            "institution": str((account.get("provider") or {}).get("name") or "Unknown bank"),
            "account_label": str(account.get("name") or "Account"),
            "account_type": _map_account_type(account.get("type")),
            "period_start": start,
            "period_end": end,
            "days_covered": days,
            "opening_balance": _number(first.get("opening_balance")),
            "closing_balance": _number(last.get("closing_balance")),
            "credit_limit": _number(last.get("limit")),
            "source_file": source_file,
            "is_statement": True,
            "reject_reason": None,
        }

    canonical_transactions = []
    classifications = []
    mapped_ids: set[str] = set()
    missing_fields = {"unknown_account": 0, "invalid_date": 0, "invalid_amount": 0, "unknown_action": 0}
    for txn in transactions:
        tid = str(txn.get("_id") or "")
        account_id = str(txn.get("_account") or "")
        tx_date = _date(txn.get("date"))
        amount = _number(txn.get("amount"))
        action = str(txn.get("action") or "").lower()
        if not tid or not tx_date or amount is None:
            missing_fields["invalid_date" if not tx_date else "invalid_amount"] += 1
            continue
        if account_id not in account_by_id:
            missing_fields["unknown_account"] += 1
        if action == "money_in":
            direction = "inflow"
        elif action == "money_out":
            direction = "outflow"
        elif action == "transfer":
            direction = "outflow" if amount < 0 else "inflow"
        else:
            direction = "outflow" if amount < 0 else "inflow" if amount > 0 else "info"
            missing_fields["unknown_action"] += 1
        source_file = source_names.get(str(txn.get("_source")), "Akahu PDF statement")
        merchant = txn.get("merchant")
        merchant_name = merchant.get("name") if isinstance(merchant, dict) else ""
        description = str(txn.get("description") or merchant_name or "(description missing)").strip()
        row = {
            "transaction_id": tid,
            "account_id": account_id,
            "date": tx_date,
            "process_date": None,
            "description": description,
            "merchant_normalized": normalize_merchant(str(merchant_name or description)),
            "amount": abs(amount),
            "direction": direction,
            "balance": _number(txn.get("balance")),
            "raw_amount_text": str(txn.get("amount")),
            "raw_anchor": description,
            "source_file": source_file,
            "akahu_action": action,
            "akahu_type": str(txn.get("type") or ""),
            "akahu_nzfcc": _category_name(txn.get("nzfcc")),
            "akahu_spending_category": _category_name(txn.get("spending_category")),
            "akahu_income_category": _category_name(txn.get("income_category")),
            "akahu_merchant_id": merchant.get("_id") if isinstance(merchant, dict) else None,
        }
        canonical_transactions.append(row)
        classification = _mapped_classification(txn, direction)
        if classification:
            classifications.append(classification)
            mapped_ids.add(tid)

    canonical_accounts = [a["_canonical"] for a in accounts if isinstance(a.get("_canonical"), dict)]
    holders = list(dict.fromkeys(
        str(account.get("holder") or "").strip()
        for account in accounts
        if str(account.get("holder") or "").strip()
    ))
    canonical = {
        "assessment_date": assessment_date,
        "applicant": {
            "Full Name(s)": "; ".join(holders) if holders else "Not provided in binder",
            "Age(s)": "Not provided in binder",
            "Dependants": "Not provided in binder",
            "Address and living situation": "Not provided in binder",
        },
        "accounts": canonical_accounts,
        "transactions": canonical_transactions,
        "document_index": [
            {
                "institution": account.get("institution"),
                "account_id": account.get("account_id"),
                "account_label": account.get("account_label") or "Not provided in binder",
                "account_type": account.get("account_type"),
                "period_start": account.get("period_start"),
                "period_end": account.get("period_end"),
                "days_covered": account.get("days_covered"),
                "source_file": account.get("source_file"),
            }
            for account in canonical_accounts
        ],
        "akahu_classifications": classifications,
        "akahu_audit": {
            "classification_mapping_version": "2",
            "transaction_count_from_akahu": len(transactions),
            "transaction_count_normalized": len(canonical_transactions),
            "transactions_auto_mapped": len(classifications),
            "transactions_for_agent_review": len(canonical_transactions) - len(mapped_ids),
            "field_gaps": missing_fields,
        },
    }
    return canonical, classifications, {"mapped_ids": mapped_ids, "field_gaps": missing_fields}


def run_akahu_assessment(
    binder: str | None,
    prefix: str | None,
    assessment_date: str,
    application_id: str | None = None,
    report_id: str | None = None,
) -> dict:
    """Upload a binder folder, or resume polling an existing Akahu application."""
    try:
        date.fromisoformat(assessment_date)
    except (TypeError, ValueError):
        raise AkahuInputError("assessment_date must be an ISO date (YYYY-MM-DD)")
    resuming = bool(application_id)
    document_ids = []
    if resuming:
        if not re.fullmatch(r"application_[a-z0-9]{24,27}", str(application_id)):
            raise AkahuInputError(
                "application_id must match Akahu's format application_[a-z0-9]{24,27}; "
                "copy the exact id from the original assess_with_akahu tool output"
            )
        app_id = str(application_id)
        if report_id and not re.fullmatch(r"report_[a-z0-9]{24,27}", str(report_id)):
            raise AkahuInputError("report_id is not a valid Akahu Apply report id")
        # Keep resumed status checks at least 20 seconds apart from the
        # preceding pending response. The previous invocation returns pending
        # only after its internal Akahu polling window has elapsed.
        time.sleep(RESUME_DELAY_SECONDS)
    else:
        clean_prefix = str(prefix or "").strip().strip("/")
        segments = clean_prefix.split("/")
        if not binder or not clean_prefix or any(segment in {"", ".", ".."} for segment in segments):
            raise AkahuInputError("binder and prefix must identify a case folder inside Blob storage")
        # A trailing slash makes this a folder boundary: `case-7/` cannot also
        # select blobs whose names merely begin with `case-7-old`.
        files = read_binder(str(binder), clean_prefix + "/")
        if not files:
            raise AkahuInputError("The Blob case folder contains no PDF statements")
        for filename, content in files:
            if not filename.lower().endswith(".pdf"):
                raise AkahuInputError(f"Akahu Apply direct upload accepts PDF only; unsupported file: {filename}")
            if len(content) > MAX_PDF_BYTES:
                raise AkahuInputError(f"{filename} is larger than Akahu's 50 MB per-PDF limit")

        reference = f"kiwi-servicing-{int(time.time())}-{os.urandom(4).hex()}"
        application = _request("/applications", method="POST", payload={"reference": reference})
        app_id = (application or {}).get("_id") if isinstance(application, dict) else None
        if not app_id:
            raise AkahuError("Akahu created no application id")

        for filename, content in files:
            created = _request(f"/applications/{app_id}/documents", method="POST", payload={"name": filename})
            document_id = (created or {}).get("_id") if isinstance(created, dict) else None
            upload_url = (created or {}).get("upload_url") if isinstance(created, dict) else None
            if not document_id or not upload_url:
                raise AkahuError(f"Akahu did not return an upload URL for {filename}")
            # Akahu returns a one-use, expiring upload URL; keep it in memory only.
            if urllib.parse.urlsplit(str(upload_url)).scheme != "https":
                raise AkahuError(f"Akahu returned a non-HTTPS upload URL for {filename}")
            _request(str(upload_url), method="PUT", data=content, content_type="application/pdf")
            document_ids.append(document_id)

    deadline = time.monotonic() + MAX_WAIT_SECONDS
    resources = []
    while time.monotonic() < deadline:
        resources = _list_all(f"/applications/{app_id}/resources")
        if resources and all(str(row.get("status") or "").lower() in {"completed", "failed"} for row in resources):
            break
        time.sleep(POLL_SECONDS)
    else:
        raise AkahuPendingError(app_id)

    failures = [row for row in resources if str(row.get("status") or "").lower() == "failed"]
    if failures:
        reasons = [str(row.get("failure_reason") or "document processing failed") for row in failures]
        raise AkahuError("Akahu failed to process one or more PDFs: " + "; ".join(reasons)[:1200])
    documents = _list_all(f"/applications/{app_id}/documents")
    processed_docs = [row for row in documents if not document_ids or row.get("_id") in set(document_ids)]
    if document_ids and len(processed_docs) < len(document_ids):
        raise AkahuError(f"Akahu resource list contains {len(processed_docs)} of {len(document_ids)} uploaded documents")

    if report_id:
        report = _request(f"/applications/{app_id}/reports/{report_id}")
    else:
        report = _request(f"/applications/{app_id}/reports", method="POST", payload={})
        report_id = (report or {}).get("_id") if isinstance(report, dict) else None
        if not report_id:
            raise AkahuError("Akahu did not return a report id")
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    while time.monotonic() < deadline:
        report = _request(f"/applications/{app_id}/reports/{report_id}")
        status = str((report or {}).get("status") or "").lower()
        if status == "completed":
            break
        if status == "failed":
            raise AkahuError("Akahu report failed: " + str((report or {}).get("failure_reason") or "no failure reason supplied"))
        time.sleep(POLL_SECONDS)
    else:
        raise AkahuPendingError(app_id, report_id)

    base = f"/applications/{app_id}/reports/{report_id}"
    transactions = _list_all(f"{base}/transactions")
    accounts = _list_all(f"{base}/accounts")
    data_sources = _list_all(f"{base}/data-sources")
    insights = _list_all(f"{base}/insights")
    canonical, classifications, conversion = _convert_report(
        accounts, transactions, data_sources, assessment_date
    )
    if not canonical["transactions"]:
        raise AkahuError("Akahu report completed but returned no usable transactions")

    # Archive the Akahu application after successful retrieval. Failures here
    # should be visible in the audit but must not discard the usable report.
    archive_error = None
    try:
        _request(f"/applications/{app_id}/archive", method="PUT", payload={})
    except Exception as exc:  # noqa: BLE001
        archive_error = type(exc).__name__
    canonical["akahu_audit"].update({
        "application_id": app_id,
        "report_id": report_id,
        "resource_count": len(resources),
        "document_count": len(document_ids) if document_ids else len(processed_docs),
        "account_count": len(accounts),
        "insight_count": len(insights),
        "archived": archive_error is None,
        "archive_error": archive_error,
        "page_count": sum(int((r.get("content_details") or {}).get("page_count") or 0) for r in processed_docs),
        "processed_page_count": sum(int((r.get("content_details") or {}).get("processed_count") or 0) for r in processed_docs),
        "skipped_page_count": sum(int((r.get("content_details") or {}).get("skipped_count") or 0) for r in processed_docs),
        "unprocessed_page_count": sum(int((r.get("content_details") or {}).get("unprocessed_count") or 0) for r in processed_docs),
    })
    canonical["classification_worklist"] = _pending_worklist(
        transactions, canonical["transactions"], conversion["mapped_ids"]
    )
    return canonical
