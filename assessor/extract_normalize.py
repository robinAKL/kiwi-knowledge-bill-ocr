"""Statement extraction, normalization and local storage.

Uploaded bank CSV exports and text-based PDF statements are read on this
server (no third-party extraction service), turned into a neutral layout,
and normalized into canonical rows. Batches, classifications and reports are
kept on local disk under DATA_DIR.

Rules implemented here come from pipeline/extract-normalize.md. The important
ones, because each has already shipped as a bug at least once:

  * `amount` is always positive. The sign lives in `direction`.
  * A declined line (POSREJ etc.) is `direction="info"`, `amount=0`. The only
    number printed on such a row is the *unchanged running balance*, and
    reading it as spend is how a $3,522 grocery shop that never happened got
    into a lender report.
  * Opening / closing / brought forward rows are `direction="info"`, never
    transactions.
  * `balance` is its own field and is never merged into `amount`. Downstream
    QC compares the two to detect a misread balance column; merging them
    silently disables that check.
  * A date printed without a year (`03 Sept`) takes its year from the
    statement period, incrementing across a December -> January boundary.
  * Credit cards run opposite to a cash account: a purchase is an outflow, a
    payment or a `CR`-suffixed line is an inflow.

Nothing here invents a row. If a file cannot be read, it is reported as a
rejected account with a reason and contributes no transactions.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable

# --------------------------------------------------------------------------
# Neutral layout shape (used by offline normalization fixtures)
#
#   {
#     "source_file": "ANZ-....pdf",
#     "lines": ["SYNTHETIC ...", "Statement period: 1 July 2026 - 31 July 2026", ...],
#     "tables": [ {"page_number": 1, "rows": [["Date","Description",...], [...]]} ],
#   }
# --------------------------------------------------------------------------

MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

DECLINED_MARKERS = (
    "POSREJ", "DECLINED", "REVERSED", "REVERSAL", "NSF", "UNPAID",
    "DISHONOUR", "DISHONOURED", "INSUFFICIENT", "UNABLE TO PROCESS",
    "PAYMENT STOPPED",
)

# Matched as a substring: `Interest Brought Forward` is a balance-carrying line,
# not 23.40 of interest spent this period.
CARRIED_MARKERS = (
    "BROUGHT FORWARD", "CARRIED FORWARD", "BALANCE B/F", "BALANCE C/F",
    "BALANCE BROUGHT", "BALANCE CARRIED", "B/FWD", "C/FWD",
)

# Matched only at the start of the description, so a real merchant such as
# `TOTAL TOOLS` or `SUBWAY` is not mistaken for a summary row.
LEADING_NON_TRANSACTION = (
    "OPENING BALANCE", "CLOSING BALANCE", "TOTAL", "SUBTOTAL", "CONTINUED",
)

# Date cells that are clearly ledger chrome, not a posted day. Real NZ
# statements split `Totals at end of page` across the date/description
# columns; treating that as an unreadable posting date rejects the file.
_NON_DATE_LABELS = (
    "TOTAL", "PAGE", "BALANCE", "BROUGHT", "CARRIED", "OPENING", "CLOSING",
    "PERIOD", "DESCRIPTION",
)

# A card payment reduces debt. `PAYMENT FROM ASB ...`, `PAYMENT THANK YOU`,
# `DIRECT DEBIT PAYMENT`, a refund, or a reversal are all inflows on a card.
_CARD_PAYMENT_RE = re.compile(r"\bPAYMENT\b|\bREFUND\b|\bCREDIT VOUCHER\b|\bREBATE\b")
# ... but never the statement's own instruction lines.
_CARD_PAYMENT_EXCLUDE_RE = re.compile(r"MINIMUM PAYMENT|PAYMENT DUE|PAYMENT STOPPED")

# Grouped thousands first, then a plain run of digits. The plain form must take
# every digit: `3200.00` in a CSV export is 3200, not the `320` a 1-3 digit
# group would stop at.
_MONEY = re.compile(r"-?\$?\s*\d{1,3}(?:,\d{3})+(?:\.\d{2})?|-?\$?\s*\d+(?:\.\d{2})?")
_TRAILING_JUNK = re.compile(r"\s+(?:NZL|NZ)\b|\s+\d{2,}$")


class ExtractionError(RuntimeError):
    """Raised when a file cannot be read. Never swallowed into empty rows."""


# --------------------------------------------------------------------------
# Small pure helpers
# --------------------------------------------------------------------------


def parse_money(text: Any) -> float | None:
    """Return the numeric value of a money cell, or None if there is none.

    Rejects the mangled forms a broken text layer produces (`4,.00`, `$6,.00`)
    rather than silently reading them as 4 and 6 — a truncated amount is a
    wrong amount, not a small one.
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    if "(cid:" in s or re.search(r",\s*\.", s):
        raise ExtractionError(f"mangled numeric text {s!r}: digits lost in the text layer")
    negative = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    s = s.strip("()")
    m = _MONEY.search(s)
    if not m:
        return None
    value = float(m.group(0).replace("$", "").replace(",", "").replace(" ", "").lstrip("-"))
    return -value if negative else value


_RANGE_WORDS = re.compile(
    r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{2,4})\s*[-–—to]+\s*(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{2,4})",
    re.I,
)
_RANGE_NUMERIC = re.compile(
    r"(\d{1,2})/(\d{1,2})/(\d{2,4})\s*[-–—to]+\s*(\d{1,2})/(\d{1,2})/(\d{2,4})"
)


def _full_year(year: int) -> int:
    """`26` on a 2026 statement is 2026, not year 26."""
    if year < 100:
        return 2000 + year if year < 70 else 1900 + year
    return year


def _period_from_text(text: str) -> tuple[date | None, date | None]:
    m = _RANGE_WORDS.search(text)
    if m:
        d1, m1, y1, d2, m2, y2 = m.groups()
        start = _mk_date(int(d1), m1, _full_year(int(y1)))
        end = _mk_date(int(d2), m2, _full_year(int(y2)))
        if start and end:
            return start, end
    m = _RANGE_NUMERIC.search(text)
    if m:
        d1, mo1, y1, d2, mo2, y2 = m.groups()
        try:
            start = date(_full_year(int(y1)), int(mo1), int(d1))
            end = date(_full_year(int(y2)), int(mo2), int(d2))
        except ValueError:
            return None, None
        return start, end
    return None, None


def parse_period(lines: Iterable[str]) -> tuple[date | None, date | None]:
    """Find the printed statement window.

    Real NZ banks often split the label and the dates across two lines:

        Statement period
        20 Jun 2026 - 19 Aug 2026

    The fixture form (`Statement period: 1 July 2026 - 31 July 2026` on one
    line) still matches. The year is never taken from `assessment_date`.
    """
    rows = [str(line or "") for line in lines]
    for i, line in enumerate(rows):
        if "period" not in line.lower():
            continue
        start, end = _period_from_text(line)
        if start and end:
            return start, end
        for nxt in rows[i + 1 : i + 3]:
            start, end = _period_from_text(nxt)
            if start and end:
                return start, end
    # Masthead-only fallback: a bare `20 May 2026 to 19 August 2026` with no
    # "period" word. Do not scan the ledger — yearless txn rows would match.
    for line in rows[:80]:
        if "period" in line.lower():
            continue
        start, end = _period_from_text(line)
        if start and end:
            return start, end
    return None, None


def _mk_date(day: int, month_text: str, year: int) -> date | None:
    month = MONTHS.get(month_text.strip().lower()[:4]) or MONTHS.get(month_text.strip().lower()[:3])
    if not month:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def resolve_date(
    cell: Any,
    period_start: date | None,
    period_end: date | None,
) -> date | None:
    """Parse a statement date cell, supplying a missing year from the period.

    `03 Sept` inside a period of 8 June 2026 - 7 July 2026 is ambiguous on its
    face; the year comes from the period, and a December -> January period
    rolls the year forward.
    """
    if cell is None:
        return None
    s = str(cell).strip()
    if not s:
        return None

    m = re.match(r"(\d{1,2})[\s/-]+([A-Za-z]{3,9})[\s/-]+(\d{4})", s)
    if m:
        return _mk_date(int(m.group(1)), m.group(2), int(m.group(3)))

    m = re.match(r"(\d{4})-(\d{2})-(\d{2})$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    # Yearless: "03 Sept", "03 Sep"
    m = re.match(r"(\d{1,2})\s+([A-Za-z]{3,9})\b", s)
    if not m:
        return None
    day, month_text = int(m.group(1)), m.group(2)
    if period_start is None or period_end is None:
        return None

    month = MONTHS.get(month_text.lower()[:4]) or MONTHS.get(month_text.lower()[:3])
    if not month:
        return None

    for year in {period_start.year, period_end.year}:
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        # Allow a little slack: a card statement can post a few days either side.
        if period_start - timedelta(days=31) <= candidate <= period_end + timedelta(days=31):
            return candidate
    # Period crosses Dec -> Jan and the row is in January.
    if period_start.year != period_end.year and month <= 6:
        try:
            return date(period_end.year, month, day)
        except ValueError:
            return None
    # Outside the period in every candidate year. Do not invent a date.
    return None


# Card lines carry the bank's own furniture, not the merchant's name:
#   `FU MARKET 483561 ****** 7996 Orig date 27/06/2026`
# Left in, the masked PAN and `Orig date` become part of the merchant key, so
# `FU MARKET ****** ORIG DATE / /` is what downstream sees. That is ugly in
# Part 2 and it splits one shop into several keys - `DIDI_NZ` and
# `DIDI_NZ DIDINZ PENDING` were the same taxi company counted twice.
_CARD_PAN_RE = re.compile(r"\b\d{4,6}\s*\*{2,}\s*\d{2,4}\b")
_ORIG_DATE_RE = re.compile(r"\bORIG(?:INAL)?\s+DATE\b.*$")
# `pending` sits mid-line on Kiwibank card rows ("DIDI_NZ DidiNZ pending
# Auckland"), so anchoring this to the end would miss it.
_STATUS_WORD_RE = re.compile(r"\b(?:PENDING|APPROVED|DECLINED|COMPLETED)\b")
# A lone trailing C or D is the card-present / debit indicator, not a name.
_TRAILING_INDICATOR_RE = re.compile(r"\s+[CD]\s*$")
_BANK_PREFIX_RE = re.compile(
    r"^(?:(?:POS\s*W/?D|DIRECT\s+DEBIT|DIRECT\s+CREDIT|BILL\s+PAYMENT)(?:\s*-?\s+|\s*-)|PAY\s+)",
    re.I,
)
# After a prefix is removed, `Direct Debit -PARTNERS LIFE` must not become
# `-PARTNERS LIFE`. Only leading punct — never a hyphen mid-name.
_LEADING_PUNCT_RE = re.compile(r"^[\s\-_:./]+")
# Descriptor-drift collapse only. These keys never decide is_business —
# that judgement lives on the classification field.
_MERCHANT_ALIASES = (
    (re.compile(r"ANTHROPIC|CLAUDE\.?AI|CLAUDE SUB"), "ANTHROPIC / CLAUDE"),
    (re.compile(r"AGENT-?ROOM"), "AGENT-ROOM.COM"),
    (re.compile(r"AMAZON PRIME"), "AMAZON PRIME VIDEO"),
    (re.compile(r"GILMOURS"), "GILMOURS"),
    (re.compile(r"\bDIDI"), "DIDI_NZ"),
    (re.compile(r"WOOLWORTHS|COUNTDOWN"), "WOOLWORTHS"),
    (re.compile(r"CURSOR"), "CURSOR.COM"),
    (re.compile(r"GODADDY"), "GODADDY"),
    (re.compile(r"GOOGLE ADS?\b|GOOGLE ADS\d+"), "GOOGLE ADS"),
    (re.compile(r"GOOGLE ONE"), "GOOGLE ONE"),
    (re.compile(r"IWG NEW ZEALAND|\bIWG\b"), "IWG NEW ZEALAND"),
)


def vendor_provenance(merchant: str, description: str = "") -> tuple[str, None]:
    """Where a merchant name came from, for the report's Source column.

    The column is an audit trail, so it may only claim what actually
    happened. `_MERCHANT_ALIASES` is a real pattern library - a hit there
    means a maintained rule recognised this descriptor, which is `pattern`.
    Anything else got here by stripping bank furniture off the raw text,
    which identifies nobody, so it stays `unresolved` rather than borrowing
    credibility it has not earned.

    The URL is always None while we are offline. `companies_office`, `nzbn`
    and `web` stay in the schema's enum unused until someone decides that
    merchant tokens may leave the machine; the field is here so turning that
    on later adds a lookup rather than reshaping the contract.
    """
    blob = f"{merchant or ''} {description or ''}".upper()
    for pat, _canon in _MERCHANT_ALIASES:
        if pat.search(blob):
            return "pattern", None
    return "unresolved", None


def descriptor_core(description: str) -> str:
    """Bank prefix/suffix stripped. Used to spot the same charge extracted twice."""
    s = str(description or "").upper().strip()
    s = _BANK_PREFIX_RE.sub("", s)
    s = _LEADING_PUNCT_RE.sub("", s)
    s = re.sub(r"\b(?:NZL|AUS|SG|NL|NZ|CAUS)\s*$", "", s).strip()
    return re.sub(r"\s+", " ", s)


def collapse_merchant(key: str, description: str = "") -> str:
    """Collapse known descriptor-drift variants onto one stream key."""
    cleaned = _BANK_PREFIX_RE.sub("", (key or "").upper().strip())
    cleaned = _LEADING_PUNCT_RE.sub("", cleaned)
    cleaned = re.sub(r"\b(?:NZL|AUS|SG|NL|NZ|CAUS)\s*$", "", cleaned).strip()
    blob = f"{cleaned} {description}".upper()
    for pat, canon in _MERCHANT_ALIASES:
        if pat.search(blob):
            return canon
    return cleaned


def normalize_merchant(description: str) -> str:
    """`Pak N Save Wairau Road Northshore NZL` -> `PAK N SAVE`."""
    s = str(description or "").upper()
    s = _BANK_PREFIX_RE.sub("", s)
    s = _LEADING_PUNCT_RE.sub("", s)
    # Bank furniture first, before the digit rules below turn a masked PAN into
    # a row of orphaned asterisks that no later rule can recognise.
    s = _CARD_PAN_RE.sub(" ", s)
    s = _ORIG_DATE_RE.sub(" ", s)
    s = _STATUS_WORD_RE.sub(" ", s)
    s = re.sub(r"\*{2,}", " ", s)                  # leftover masking runs
    s = re.sub(r"\bNZL\b|\bAUS\b|\bSG\b|\bNL\b|\bNZ\b$", " ", s)
    s = re.sub(r"[\d,]+\.\d{2}", " ", s)          # stray amounts
    s = re.sub(r"\b\d{2,}\b", " ", s)              # store / card numbers
    s = re.sub(
        r"\b(WAIRAU|GLENFIELD|NORTHSHORE|ALBANY|NEWMARKET|NEW LYNN|KARORI|"
        r"AUCKLAND|WELLINGTON|CHRISTCHURCH|THORNDON|ROAD|RD|STREET|ST)\b",
        " ",
        s,
    )
    # Sweep up what the digit and suburb rules leave behind. `ATM W/D Wairau
    # Park A-20:49` loses `20`, `49` and `WAIRAU` above and would otherwise
    # reach the report as `ATM W/D PARK A- :` - punctuation still pointing at
    # a timestamp that is no longer there. The underwriter cannot tell which
    # shop that was. Drop separators with nothing left on either side, then
    # any dangling one-character fragment of the stripped token.
    s = re.sub(r"[-:/]+(?=\s|$)", " ", s)
    s = re.sub(r"(?<=\s)[-:/]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -:/")
    s = re.sub(r"\s+\w(?=\s|$)", "", s) if re.search(r"\s\w$", s) else s
    s = re.sub(r"\s+", " ", s).strip()
    s = _TRAILING_INDICATOR_RE.sub("", s).strip()
    for pat, canon in _MERCHANT_ALIASES:
        if pat.search(s) or pat.search(str(description or "").upper()):
            return canon
    return s


def is_declined(description: str) -> bool:
    up = str(description or "").upper()
    return any(marker in up for marker in DECLINED_MARKERS)


def is_non_transaction(description: str) -> bool:
    """Balance-carrying and summary lines, which move no money."""
    up = str(description or "").upper().strip()
    if any(marker in up for marker in CARRIED_MARKERS):
        return True
    if "OF PAGE" in up or "END OF PAGE" in up:
        return True
    return any(up.startswith(m) or up == m for m in LEADING_NON_TRANSACTION)


def _is_non_date_label(text: str) -> bool:
    """True when a date column holds ledger chrome, not a calendar day."""
    up = str(text or "").upper().strip()
    if not up:
        return False
    if not any(label in up for label in _NON_DATE_LABELS):
        return False
    # `22 Jun` / `03 Sept` always have a day numeral. `Totals at end` does not.
    return not re.search(r"\d", up)


# Only the statement masthead decides the account type. Transaction
# descriptions must never vote: an everyday account containing
# `TFR TO VISA 4567` is a cash account paying off a card, not a card.
# The masthead ends where the transaction table begins, so that is the
# boundary we use — not an arbitrary line count.
_COLUMN_HEADER_WORDS = {
    "date", "dates", "description", "descriptions", "details", "particulars",
    "withdrawal", "withdrawals", "deposit", "deposits", "debit", "debits",
    "credit", "credits", "balance", "amount", "amount $", "transaction",
    "txn date", "process date", "posting date", "narrative", "reference",
}


def masthead(lines: Iterable[str]) -> list[str]:
    """The lines above the transaction table.

    Document Intelligence emits each table header cell as its own line, so the
    first bare `Date` / `Description` / `Withdrawals` line marks where the
    statement's own text stops and the ledger starts.
    """
    head: list[str] = []
    for line in lines:
        text = str(line or "")
        flat = re.sub(r"[\s:]+", " ", text).strip().lower()
        if flat in _COLUMN_HEADER_WORDS:
            break
        # Second boundary, for statements whose header cells are not emitted as
        # their own lines: a line that opens with a posting date is a ledger row.
        if re.match(r"\s*\d{1,2}[\s/-]+(?:[A-Za-z]{3,9}|\d{1,2})\b", text):
            break
        head.append(text)
    return head


def detect_account_type(lines: Iterable[str]) -> str:
    header = " ".join(masthead(lines)).upper()
    if any(k in header for k in ("MASTERCARD", "VISA", "CREDIT CARD", "AMEX", "CREDIT LIMIT")):
        return "credit_card"
    if any(k in header for k in ("EVERYDAY", "TRANSACTION ACCOUNT", "CHEQUE")):
        return "everyday"
    if "SAVINGS" in header:
        return "savings"
    return "other"


def detect_institution(lines: Iterable[str]) -> str:
    blob = " ".join(lines).upper()
    for name in ("ANZ", "ASB", "WESTPAC", "BNZ", "KIWIBANK", "TSB", "CO-OPERATIVE", "HEARTLAND"):
        if re.search(rf"\b{re.escape(name)}\b", blob):
            return name.title() if name not in ("ANZ", "ASB", "BNZ", "TSB") else name
    return "Not provided in binder"


def _account_number(lines: Iterable[str]) -> str | None:
    for line in lines:
        m = re.search(r"\b\d{2}-\d{4}-\d{7}-\d{2}\b", line)
        if m:
            return m.group(0)
    return None


def _account_label(lines: Iterable[str], account_type: str) -> str:
    """Return a customer-facing identifier printed on the statement."""
    material = list(masthead(lines))
    number = _account_number(material)
    if number:
        return number
    for line in material:
        if account_type == "credit_card":
            match = re.search(r"\b(?:CARD|VISA|MASTERCARD)\D{0,12}(\d{4})\b", line, re.I)
            if match:
                return f"Card ending {match.group(1)}"
        match = re.search(r"\b(?:ACCOUNT|A/C)\s*(?:NO\.?\s*)?([*Xx\d -]{4,})\b", line, re.I)
        if match and re.search(r"\d", match.group(1)):
            return re.sub(r"\s+", " ", match.group(1)).strip()
    return "Not provided in binder"


def _labelled_field(line: str, label: str) -> str | None:
    match = re.search(rf"\b{label}\s*:\s*(.+)$", line, re.I)
    if not match:
        return None
    value = match.group(1).strip().rstrip(".")
    if not value or re.search(r"not provided in binder", value, re.I):
        return None
    return value


_NAME_STOPWORDS = re.compile(
    r"STATEMENT|ACCOUNT|BANK|VISA|MASTERCARD|EVERYDAY|SAVINGS|"
    r"PROCESS|DATE|DESCRIPTION|DETAILS|PARTICULARS|OPENING|CLOSING|"
    r"BALANCE|CREDIT|LIMIT|PAYMENT|TRANSACTION|AMOUNT|WITHDRAWAL|DEPOSIT|"
    r"SYNTHETIC|FIXTURE|SAMPLE|TEST|FAKE|DEMO|SPECIMEN|WATERMARK",
    re.I,
)

# Postal and corporate words. Without these, `Laurina Road`, `Private Bag` and
# `Po Box` all satisfied "two capitalised words" and one of them was printed in
# the applicant's legal-name field on a lending assessment. A wrong name is
# worse than a missing one: `Not provided in binder` tells an underwriter to go
# and look, while `LAURINA ROAD; Private Bag` invites them to believe it.
_NOT_A_PERSON = re.compile(
    r"\b(?:ROAD|RD|STREET|ST|AVENUE|AVE|LANE|LN|DRIVE|DRV|CRESCENT|CRES|"
    r"PLACE|TERRACE|HIGHWAY|HWY|PARADE|QUAY|COURT|CLOSE|WAY|"
    r"PRIVATE|BAG|BOX|PO|POBOX|POSTAL|CENTRE|CENTER|BRANCH|CITY|SUBURB|"
    r"LIMITED|LTD|COMPANY|TRUST|HOLDINGS|GROUP|SERVICES|PTY|INC|NZ|NEW ZEALAND|"
    r"ACCESS|NUMBER|CARD|HOLDER|CUSTOMER|REFERENCE|CODE|PAGE|SUMMARY|PERIOD|"
    r"TELLER|BANKING|INTERNET|MOBILE|ONLINE|TOTAL|CONTACT|PHONE|EMAIL|WEBSITE|"
    r"ENQUIRIES|HELPLINE|FREEPHONE|INTEREST|FEES|CHARGES|"
    r"PRODUCT|NAME|TYPE|STATUS|DETAIL|OPENED|ISSUED|EXPIRY|DUE|MINIMUM|"
    r"AVAILABLE|CURRENT|PREVIOUS|CLOSING|OVERDRAFT|FACILITY)\b",
    re.I,
)


_TITLES = frozenset({"MR", "MRS", "MS", "MISS", "DR", "PROF"})

# `MR A TAYLOR` is how a bank addresses an envelope: a title, an initial, a
# surname. Requiring every word to be two letters or more rejected exactly the
# line that carries the real name, which is why the extractor went looking for
# one in the address underneath it.
_PERSON_RE = re.compile(
    r"(?:(?:MR|MRS|MS|MISS|DR|PROF)\.?\s+)?"
    r"[A-Z][A-Za-z'’-]*(?:\s+[A-Z][A-Za-z'’-]*){1,3}",
    re.I,
)


def _looks_like_person_name(piece: str) -> bool:
    piece = piece.strip()
    if not _PERSON_RE.fullmatch(piece):
        return False
    if _NAME_STOPWORDS.search(piece) or _NOT_A_PERSON.search(piece):
        return False
    # At least one word of real length. `A B` is an abbreviation, not a name.
    words = [w for w in re.split(r"\s+", piece) if w.upper().rstrip(".") not in _TITLES]
    return any(len(w) >= 2 for w in words) and len(words) >= 2


# A payer name is a different problem from an applicant name, so it gets its
# own predicate rather than a looser `_looks_like_person_name`. Up there a
# false positive prints a wrong legal name on a lending assessment; here it
# miscategorises one row, and the row is already sitting in `unclear`. What
# makes it a different problem is the text: the masthead prints `MR A TAYLOR`,
# while a payment line prints `ZHANG,MENG`, `C ZHANG`, or `MRS YI LIU Yi Yi`.
# `_PERSON_RE` cannot match a comma at all, which is why it recognised only 27
# of the 94 payers in the 2026-09-17 run.
#
# The rule is: a payer carries one of three markers a bank actually prints -
# surname-first with a comma, a courtesy title, or an initial standing in for a
# given name. Requiring a marker is what keeps merchants out. `BIKES TAKA` and
# `AT INFRINGEMENTS` are two capitalised words like any two-word name, and
# nothing in their shape says otherwise; without the marker test they classify
# as people. Five real payers written as two plain words are missed for the
# same reason. That trade is deliberate: a missed payer stays `unclear` and an
# underwriter looks at it, while a merchant mislabelled `business_receipts`
# silently inflates side-business income.
_PAYER_COMMA = re.compile(r"^[A-Z][A-Za-z'’-]+\s*,\s*[A-Z]", re.I)
_PAYER_TITLE = re.compile(r"^(?:MR|MRS|MS|MISS|DR|PROF)\.?\s+[A-Z]", re.I)
# An initial stands in for a name, so something must follow it. A lone
# trailing letter is the statement's debit/credit indicator or a truncated
# branch: `Costco Whs Auckland C`, `PAK N SAVE W`, `WOOLWORTHS N` all read
# as `initial + surname` if the letter is allowed to come last.
_PAYER_INITIAL = re.compile(r"(?:^|\s)[A-Z]\.?\s+[A-Za-z]{2,}")
# `52C` in `ZHANG, YIHUA 52C` is what the payer typed in the reference field,
# not part of their name. Strip it before testing rather than rejecting the
# row for containing a digit.
_PAYER_REF_TAIL = re.compile(r"\s+[A-Za-z]*\d[A-Za-z0-9]*(?:\s+.*)?$")
# `Z Lakeside` is a Z Energy forecourt, and `Z` would otherwise read as an
# initial. It is the only single-letter brand common enough in NZ statements
# to be worth naming here.
_PAYER_Z_BRAND = re.compile(r"^Z\s", re.I)
_NOT_A_PAYER = re.compile(
    r"\b(?:LIMITED|LTD|LLC|INC|PTY|COMPANY|CO|TRUST|HOLDINGS|GROUP|SERVICES|"
    r"SERVICE|SOLUTIONS|ENTERPRISES|CORP|FOUNDATION|SOCIETY|CLUB|SCHOOL|"
    r"COLLEGE|ACADEMY|BOARD|COUNCIL|AGENCY|AUTHORITY|DEPARTMENT|MINISTRY|"
    r"BANK|INSURANCE|MOTORS|BIKES|MART|MARKET|STORE|SHOP|CAFE|RESTAURANT|"
    r"BAKERY|BUTCHER|PHARMACY|DAIRY|LIQUOR|FUEL|PARKING|TRANSPORT|RENTALS|"
    r"INFRINGEMENTS?|REVENUE|TAX|IRD|DATA|MEDIA|DIGITAL|STUDIO|SALON|CLINIC|"
    r"DENTAL|MEDICAL|LODGE|HOTEL|MOTEL|TRAVEL|TOURS|CATERING|TAKEAWAY|SUSHI|"
    r"NOODLE|DUMPLING|KITCHEN|GRILL|PIZZA|BURGER|SUPERMARKETS?|GROCER|"
    r"PAK|SAVE|WOOLWORTHS|COUNTDOWN|NEW WORLD|FOUR SQUARE|FRESH|FOODSTUFFS?|"
    r"NZ|NEW ZEALAND|AUCKLAND|"
    r"WELLINGTON|CHRISTCHURCH|COM)\b",
    re.I,
)


def looks_like_payer_name(raw: Any) -> bool:
    """True when a statement descriptor names a person rather than a business.

    Used on the inflow side to recognise side-business takings without
    knowing any particular name, so it works on a statement the engine has
    never seen. Direction is the caller's job: the same name on an outflow is
    a payment to somebody, not revenue.
    """
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not text or len(text) > 60:
        return False
    # `SMZ*W S FOODSTUFF` - a star is how a card processor prefixes the
    # merchant it settled for, so the text after it is a trading name.
    if _NOT_A_PAYER.search(text) or _PAYER_Z_BRAND.match(text):
        return False
    # A comma is a much stronger name marker than `*` is a merchant marker.
    # Some payer references end in `BAO*`; processor descriptors such as
    # `PAYPAL *SHOP` do not carry a surname/given-name comma.
    comma_name = bool(_PAYER_COMMA.search(text))
    if "*" in text and not comma_name:
        return False
    text = _TRAILING_INDICATOR_RE.sub("", text).strip()
    text = _PAYER_REF_TAIL.sub("", text).strip()
    if not text or any(ch.isdigit() for ch in text):
        return False
    if not (
        comma_name
        or _PAYER_TITLE.search(text)
        or _PAYER_INITIAL.search(text)
    ):
        return False
    return len(re.sub(r"[^A-Za-z]", "", text)) >= 3


# `PAY` and `Bill Payment` are themselves the marker a two-word name lacks.
# `PAY Xiuyuan zhang` and `Bill Payment ZHANG RUOYU` are people; `PAY Barfoot`
# is one word and stays a merchant. Do not use this on inflows: widening
# `looks_like_payer_name` would book plain shop names as side-business income.
_PERSON_PAY_PREFIX = re.compile(r"^(?:PAY|BILL\s+PAYMENT)\s+", re.I)


def looks_like_person_payee(raw: Any) -> bool:
    """True when an outflow descriptor is a payment to a person."""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    if looks_like_payer_name(text):
        return True
    stripped = _PERSON_PAY_PREFIX.sub("", text).strip()
    if not stripped or stripped == text:
        return False
    if looks_like_payer_name(stripped):
        return True
    if _NOT_A_PAYER.search(stripped) or any(ch.isdigit() for ch in stripped):
        return False
    words = re.findall(r"[A-Za-z'’-]+", stripped)
    return 2 <= len(words) <= 4 and all(len(w) >= 2 for w in words)


def _living_situation(line: str) -> str | None:
    if re.search(r"\brenting\b", line, re.I):
        return "Renting"
    if re.search(r"\bboarding\b", line, re.I):
        return "Boarding"
    if re.search(r"\bhomeowner\b|\bowner[- ]occupier\b", line, re.I):
        return "Homeowner"
    return None


def _applicant_evidence(lines: Iterable[str]) -> dict[str, str]:
    """Extract only high-confidence holder/address text printed on the statement.

    Never infer age from a date of birth, or dependants from spending. A field
    that is not printed stays `Not provided in binder`.
    """
    material = [str(x) for x in lines]
    # Do not use masthead() here: a `Process Date` column header would cut the
    # window off before the printed holder name. Stop only at a ledger date row.
    header_lines: list[str] = []
    for line in material:
        if re.match(r"\s*\d{1,2}[\s/-]+(?:[A-Za-z]{3,9}|\d{1,2})\b", line):
            break
        header_lines.append(line)
    full_name = "Not provided in binder"
    address = "Not provided in binder"
    age = "Not provided in binder"
    dependants = "Not provided in binder"
    living = "Not provided in binder"
    street_re = re.compile(
        r"\b\d{1,5}\s+[A-Za-z][A-Za-z .'-]*?\b(?:STREET|ST|ROAD|RD|AVENUE|AVE|LANE|LN|DRIVE|DR|CRESCENT|CRES)\b"
        r"(?:,\s*[A-Za-z][A-Za-z ]+\s+\d{4})?",
        re.I,
    )
    # The addressee block is the most reliable place a holder name appears: a
    # bank prints it directly above the postal address. Prefer it over anything
    # mined from elsewhere in the masthead, where form labels live and where
    # "Access Number" once got printed as the applicant's legal name.
    for i, line in enumerate(header_lines):
        if not street_re.search(line) and not re.search(r"\bPRIVATE BAG\b|\bPO BOX\b", line, re.I):
            continue
        for back in (1, 2):
            if i - back < 0:
                break
            candidate = header_lines[i - back].strip()
            if _looks_like_person_name(candidate):
                full_name = candidate
                break
        if full_name != "Not provided in binder":
            break

    for line in header_lines:
        pieces = [p.strip() for p in re.split(r"\s{2,}|\s+\|\s+", line) if p.strip()]
        if len(pieces) == 1:
            pieces = [line.strip(), *pieces]
        for piece in pieces:
            street = street_re.search(piece)
            if street:
                address = street.group(0)
            # Cut the address out of the piece before looking for a name.
            # Skipping the whole piece is wrong: DI often emits account, holder
            # and address as one unsplit line, and dropping it loses the name.
            # Leaving the address in is also wrong - that is how `12 Laurina
            # Road` produced "Laurina Road" as the account holder.
            if street:
                piece = piece.replace(street.group(0), " ").strip()
            if full_name == "Not provided in binder":
                if _looks_like_person_name(piece):
                    full_name = piece
                else:
                    for match in re.finditer(
                        r"\b([A-Z][A-Za-z'’-]+(?:\s+[A-Z][A-Za-z'’-]+){1,3})\b",
                        piece,
                    ):
                        if _looks_like_person_name(match.group(1)):
                            full_name = match.group(1)
                            break
    for line in material:
        labelled_age = _labelled_field(line, "Age(?:s)?")
        if labelled_age:
            age = labelled_age
        labelled_dependants = _labelled_field(line, "Dependants?")
        if labelled_dependants:
            dependants = labelled_dependants
        if re.search(r"living situation|renting|boarding|homeowner", line, re.I):
            found = _living_situation(line)
            if found:
                living = found
    address_out = address
    if living != "Not provided in binder":
        address_out = f"{address} ({living})" if address != "Not provided in binder" else living
    return {
        "Full Name(s)": full_name,
        "Age(s)": age,
        "Dependants": dependants,
        "Address and living situation": address_out,
    }


def _conduct_assessment(
    lines: Iterable[str], transactions: list[dict[str, Any]], account_type: str,
    credit_limit: float | None,
) -> dict[str, Any]:
    """Produce explicit, evidence-based conduct checks for one statement."""
    material = " ".join(str(x) for x in lines).upper()
    posted = [t for t in transactions if t.get("direction") != "info"]
    negative_balances = [t for t in posted if isinstance(t.get("balance"), (int, float)) and t["balance"] < 0]
    fee_markers = (
        "LATE PAYMENT", "DISHONOUR", "DISHONOURED", "UNARRANGED OVERDRAFT",
        "OVERDRAFT FEE", "UNPAID FEE",
    )
    fee_rows = [t for t in posted if any(m in str(t.get("description", "")).upper() for m in fee_markers)]
    declined_rows = [t for t in transactions if is_declined(str(t.get("description", "")))]
    balance_values = [abs(float(t["balance"])) for t in posted if isinstance(t.get("balance"), (int, float))]
    limit_excess = bool(account_type == "credit_card" and credit_limit and balance_values and max(balance_values) > credit_limit)
    arrears_text = bool(re.search(r"\b(?:ARREARS|PAST DUE|OVERDUE)\b", material))
    return {
        "arrears_or_overdrawn": {
            "identified": bool(arrears_text or negative_balances),
            "count": len(negative_balances) + int(arrears_text),
            "evidence": [t.get("raw_anchor") for t in negative_balances][:10],
        },
        "late_dishonour_unarranged_fees": {
            "identified": bool(fee_rows),
            "count": len(fee_rows),
            "evidence": [t.get("raw_anchor") for t in fee_rows][:10],
        },
        "limit_excess": {
            "identified": limit_excess,
            "count": int(limit_excess),
            "evidence": [f"observed balance exceeds credit limit {credit_limit:.2f}"] if limit_excess else [],
        },
        "irregular_activity": {
            "identified": bool(declined_rows),
            "count": len(declined_rows),
            "evidence": [t.get("raw_anchor") for t in declined_rows][:10],
        },
    }


# --------------------------------------------------------------------------
# Column mapping
# --------------------------------------------------------------------------

_HEADER_ALIASES = {
    "date": ("date", "transaction date", "txn date"),
    "process_date": ("process date", "processed", "posting date", "posted"),
    "description": ("description", "details", "particulars", "transaction", "narrative"),
    "withdrawal": ("withdrawal", "withdrawals", "debit", "debits", "payments", "money out"),
    "deposit": ("deposit", "deposits", "credit", "credits", "money in"),
    "amount": ("amount", "value"),
    "balance": ("balance", "running balance"),
}


def map_columns(header_row: list[Any]) -> dict[str, int]:
    """Map a table's header cells onto canonical column roles."""
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(header_row):
        text = re.sub(r"\s+", " ", str(cell or "")).strip().lower()
        if not text:
            continue
        for role, aliases in _HEADER_ALIASES.items():
            if role in mapping:
                continue
            if text in aliases or any(text.startswith(a) for a in aliases):
                mapping[role] = idx
                break
    return mapping


def _looks_like_header(row: list[Any]) -> bool:
    mapping = map_columns(row)
    return "description" in mapping and ("date" in mapping or "amount" in mapping)


# --------------------------------------------------------------------------
# Normalize
# --------------------------------------------------------------------------


def _txn_id(source_file: str, page: int, index: int, description: str) -> str:
    raw = f"{source_file}|{page}|{index}|{description}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def normalize(layout: dict[str, Any], assessment_date: str) -> dict[str, Any]:
    """Turn one file's layout into `{account, transactions}`.

    Raises ExtractionError when the file yields no usable transaction table;
    the caller records a rejected account rather than inventing rows.
    """
    source_file = layout["source_file"]
    lines = list(layout.get("lines") or [])
    tables = list(layout.get("tables") or [])

    period_start, period_end = parse_period(lines)
    account_type = detect_account_type(lines)
    institution = detect_institution(lines)
    account_number = _account_number(lines)
    account_id = hashlib.sha1(
        f"{institution}|{account_number or source_file}".encode("utf-8")
    ).hexdigest()[:12]

    assessed = datetime.strptime(assessment_date, "%Y-%m-%d").date()

    transactions: list[dict[str, Any]] = []
    for table in tables:
        page = int(table.get("page_number") or 1)
        rows = [r for r in (table.get("rows") or []) if any(str(c or "").strip() for c in r)]
        if not rows:
            continue
        header_idx = next((i for i, r in enumerate(rows) if _looks_like_header(r)), None)
        if header_idx is None:
            continue
        cols = map_columns(rows[header_idx])

        for offset, row in enumerate(rows[header_idx + 1:], start=1):
            txn = _row_to_transaction(
                row, cols, page, offset, source_file, account_id,
                account_type, period_start, period_end,
            )
            if txn is not None:
                transactions.append(txn)

    if not transactions:
        raise ExtractionError(
            f"{source_file}: no transaction table could be read from the layout result"
        )

    dates = [datetime.strptime(t["date"], "%Y-%m-%d").date() for t in transactions]
    start = period_start or min(dates)
    end = period_end or max(dates)

    account = {
        "account_id": account_id,
        "account_label": _account_label(lines, account_type),
        "institution": institution,
        "account_type": account_type,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "days_covered": (end - start).days + 1,
        "days_old": (assessed - end).days,
        "source_file": source_file,
        "is_statement": True,
        "reject_reason": None,
    }
    opening = _labelled_balance(lines, "opening")
    closing = _labelled_balance(lines, "closing")
    if opening is not None:
        account["opening_balance"] = opening
    if closing is not None:
        account["closing_balance"] = closing
    limit = _labelled_balance(lines, "credit limit")
    if limit is not None:
        account["credit_limit"] = limit

    attach_fx_merchants(transactions)

    account["applicant"] = _applicant_evidence(lines)
    account["conduct"] = _conduct_assessment(lines, transactions, account_type, limit)

    return {"account": account, "transactions": transactions}


# A foreign-currency card purchase prints across two rows. The money row
# carries the converted amount and the rate but no merchant; the row under it
# carries the fee and the merchant, and moves no money:
#
#   POS W/D 23.00USD @ 0.5922 conversion rate                        39.56
#   (INC. $0.72 INTERNATIONAL TRANSACTION FEE) OPENAI OPENAI.COM CA
#
# Zeroing the second row is right - it is not a posting. Discarding the only
# copy of the merchant name is not. Without this the classifier sees a bare
# exchange rate and can do nothing but call it unclear, which is how 31 rows
# of OpenAI, Anthropic, Vercel and GitHub ended up as unidentifiable spend.
_BARE_FX_RE = re.compile(r"^\s*(?:POS\s*W/?D\s+|REFUND\s+)?[\d.]+\s*USD\s*@\s*[\d.]+\s*conversion rate\s*$", re.I)
_FX_FEE_MERCHANT_RE = re.compile(
    r"^\(INC\.?\s*\$?[\d.]+\s*INTERNATIONAL TRANSACTION FEE\)\s*(?P<merchant>.+)$", re.I
)


def attach_fx_merchants(transactions: list[dict[str, Any]]) -> int:
    """Give each bare conversion-rate row the merchant printed beneath it.

    Only the row immediately below, only on the same date, and only when that
    row is an info row carrying the fee text - so a merchant that already
    named itself on the money row is never overwritten, and an unrelated
    posting is never borrowed from.
    """
    attached = 0
    for i, txn in enumerate(transactions):
        if not _BARE_FX_RE.match(str(txn.get("description") or "")):
            continue
        nxt = transactions[i + 1] if i + 1 < len(transactions) else None
        if not nxt or nxt.get("direction") != "info" or nxt.get("date") != txn.get("date"):
            continue
        match = _FX_FEE_MERCHANT_RE.match(str(nxt.get("description") or "").strip())
        if not match:
            continue
        merchant = " ".join(match.group("merchant").split())
        if not merchant:
            continue
        txn["description"] = f"{txn['description']} {merchant}"
        txn["merchant_normalized"] = normalize_merchant(merchant)
        txn["fx_merchant_source"] = "attached from the international transaction fee row"
        attached += 1
    return attached


def _labelled_balance(lines: Iterable[str], label: str) -> float | None:
    for line in lines:
        low = line.lower()
        if label in low:
            tail = line[low.index(label) + len(label):]
            try:
                return parse_money(tail)
            except ExtractionError:
                return None
    return None


def _row_to_transaction(
    row: list[Any],
    cols: dict[str, int],
    page: int,
    offset: int,
    source_file: str,
    account_id: str,
    account_type: str,
    period_start: date | None,
    period_end: date | None,
) -> dict[str, Any] | None:
    def cell(role: str) -> Any:
        idx = cols.get(role)
        return row[idx] if idx is not None and idx < len(row) else None

    description = re.sub(r"\s+", " ", str(cell("description") or "")).strip()
    if not description:
        return None

    raw_anchor = f"{source_file} p{page} :: " + " | ".join(
        str(c or "").strip() for c in row if str(c or "").strip()
    )[:300]

    balance = parse_money(cell("balance"))
    txn_date = resolve_date(cell("date"), period_start, period_end)
    process_date = resolve_date(cell("process_date"), period_start, period_end)
    # extract-normalize.md: prefer the transaction date over the process date.
    if txn_date is None:
        txn_date = process_date
        process_date = None
    if txn_date is None:
        raw_date = str(cell("date") or "")
        # Page footers (`Totals at end` / `of page`) are not postings.
        if _is_non_date_label(raw_date) or "OF PAGE" in description.upper():
            return None
        # A balance-carrying line may legitimately carry an out-of-period date
        # (the Westpac specimen dates its opening balance `03 Sept`). Anchor it
        # to the period rather than inventing a year.
        if is_non_transaction(description) and period_start is not None:
            txn_date = period_start
        elif is_non_transaction(description) or is_non_transaction(raw_date):
            return None
        else:
            # Never drop a money row silently: an unreadable date on a real
            # posting means the file was misread, and the caller must hear it.
            if parse_money(cell("withdrawal")) or parse_money(cell("deposit")) or parse_money(cell("amount")):
                raise ExtractionError(
                    f"{source_file} p{page}: posted row {description!r} has an unreadable date "
                    f"{cell('date')!r}; refusing to guess"
                )
            return None

    base = {
        "transaction_id": _txn_id(source_file, page, offset, description),
        "account_id": account_id,
        "date": txn_date.isoformat(),
        "description": description,
        "merchant_normalized": normalize_merchant(description),
        "balance": balance,
        "raw_anchor": raw_anchor,
        "source_file": source_file,
    }
    if process_date is not None:
        base["process_date"] = process_date.isoformat()

    # Balance-only and summary rows are not transactions.
    if is_non_transaction(description):
        return {**base, "amount": 0.0, "direction": "info", "raw_amount_text": ""}

    # A declined line moves no money. The only figure printed on it is the
    # unchanged running balance, which must never become an amount.
    if is_declined(description):
        return {**base, "amount": 0.0, "direction": "info", "raw_amount_text": str(cell("amount") or "")}

    withdrawal = parse_money(cell("withdrawal"))
    deposit = parse_money(cell("deposit"))
    amount_cell = cell("amount")
    amount = parse_money(amount_cell)

    if withdrawal:
        value, direction = withdrawal, "outflow"
        raw_text = str(cell("withdrawal"))
    elif deposit:
        value, direction = deposit, "inflow"
        raw_text = str(cell("deposit"))
    elif amount is not None:
        raw_text = str(amount_cell or "")
        value = abs(amount)
        direction = _direction_from_amount(amount, raw_text, description, account_type)
    else:
        # No money column resolved: a balance-carrying line with no posting.
        return {**base, "amount": 0.0, "direction": "info", "raw_amount_text": ""}

    if value == 0:
        return {**base, "amount": 0.0, "direction": "info", "raw_amount_text": raw_text}

    return {**base, "amount": abs(value), "direction": direction, "raw_amount_text": raw_text}


def _direction_from_amount(
    amount: float, raw_text: str, description: str, account_type: str
) -> str:
    """Single signed/unsigned amount column -> direction.

    Credit cards invert the household convention: a purchase increases debt and
    is an outflow for servicing, while a payment or a `CR`-marked line reduces
    it and is an inflow.
    """
    up = f"{raw_text} {description}".upper()
    marked_credit = bool(re.search(r"\bCR\b", up))
    reads_as_payment = bool(
        _CARD_PAYMENT_RE.search(up) and not _CARD_PAYMENT_EXCLUDE_RE.search(up)
    )

    if account_type == "credit_card":
        # A negative amount on a card is money coming off the balance.
        if amount < 0 or marked_credit or reads_as_payment:
            return "inflow"
        return "outflow"

    if marked_credit:
        return "inflow"
    if amount < 0:
        return "outflow"
    return "inflow" if amount > 0 and "DEPOSIT" in up else "outflow"


# --------------------------------------------------------------------------
# Local extraction: bank CSV exports and text-based PDF statements.
#
# Nothing leaves this server. Both formats are turned into the neutral layout
# shape at the top of this file and go through the same `normalize`, so every
# rule above (declined lines, balance rows, card sign convention, yearless
# dates) applies to them unchanged. A scanned PDF has no text layer; it is
# rejected with a reason instead of guessed at.
# --------------------------------------------------------------------------

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
STATEMENT_SUFFIXES = (".pdf", ".csv")

# Two words further apart than this are different cells, not one phrase.
_PDF_CELL_GAP = 6.0
_PDF_LINE_TOLERANCE = 3.0
_PDF_MONEY_RUN = re.compile(r"^\(?-?\$?\s?\d[\d,]*\.\d{2}\)?(?:\s?(?:CR|DR|-))?$", re.I)
_MONEY_ROLES = frozenset({"withdrawal", "deposit", "amount", "balance"})


def _pdf_lines(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group pdfplumber words into visual lines, left to right."""
    rows: list[tuple[float, list[dict[str, Any]]]] = []
    for word in sorted(words, key=lambda w: (w["top"], w["x0"])):
        for top, members in rows:
            if abs(top - word["top"]) <= _PDF_LINE_TOLERANCE:
                members.append(word)
                break
        else:
            rows.append((word["top"], [word]))
    rows.sort(key=lambda r: r[0])
    return [sorted(members, key=lambda w: w["x0"]) for _, members in rows]


def _pdf_runs(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join words that sit close together into one cell-sized run."""
    runs: list[dict[str, Any]] = []
    for word in words:
        if runs and word["x0"] - runs[-1]["x1"] <= _PDF_CELL_GAP:
            runs[-1]["text"] += " " + word["text"]
            runs[-1]["x1"] = word["x1"]
        else:
            runs.append({"text": word["text"], "x0": word["x0"], "x1": word["x1"]})
    return runs


def _pdf_column_for(run: dict[str, Any], cols: list[dict[str, Any]], roles: dict[int, str]) -> int:
    """Which header column a run belongs to.

    Amounts are matched to a money column by horizontal overlap, so both
    left-aligned and right-aligned figures land under their own header. Text
    is left-aligned: it belongs to the last column that starts at or before it,
    which keeps a long description from spilling into the withdrawals column.
    """
    if _PDF_MONEY_RUN.match(run["text"].strip()):
        best, best_key = None, None
        centre = (run["x0"] + run["x1"]) / 2
        for idx, col in enumerate(cols):
            if roles.get(idx) not in _MONEY_ROLES:
                continue
            overlap = min(run["x1"], col["x1"]) - max(run["x0"], col["x0"])
            distance = abs(centre - (col["x0"] + col["x1"]) / 2)
            key = (overlap > 0, overlap if overlap > 0 else -distance)
            if best_key is None or key > best_key:
                best, best_key = idx, key
        if best is not None:
            return best
    chosen = 0
    for idx, col in enumerate(cols):
        if col["x0"] <= run["x0"] + 2:
            chosen = idx
    return chosen


def pdf_layout(content: bytes, source_file: str) -> dict[str, Any]:
    """Read a text-based PDF statement into the neutral layout shape.

    The ledger header (`Date | Description | Withdrawals | ...`) fixes the
    columns; every later line on that page, and on following pages until a
    new header appears, is split into those columns by position.
    """
    import io

    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise ExtractionError("pdfplumber is not installed on this server") from exc

    lines: list[str] = []
    tables: list[dict[str, Any]] = []
    try:
        pdf = pdfplumber.open(io.BytesIO(content))
    except Exception as exc:  # noqa: BLE001 - a broken file is a rejected file
        raise ExtractionError(f"{source_file}: not a readable PDF ({type(exc).__name__})") from exc

    with pdf:
        cols: list[dict[str, Any]] | None = None
        roles: dict[int, str] = {}
        for page_number, page in enumerate(pdf.pages, start=1):
            rows: list[list[str]] = []
            for words in _pdf_lines(page.extract_words()):
                lines.append(" ".join(w["text"] for w in words))
                runs = _pdf_runs(words)
                texts = [r["text"] for r in runs]
                if _looks_like_header(texts):
                    cols = runs
                    roles = {idx: role for role, idx in map_columns(texts).items()}
                    rows.append(texts)
                    continue
                if cols is None:
                    continue
                cells: list[list[str]] = [[] for _ in cols]
                for run in runs:
                    cells[_pdf_column_for(run, cols, roles)].append(run["text"])
                rows.append([" ".join(cell) for cell in cells])
            if rows and cols is not None:
                if not _looks_like_header(rows[0]):
                    rows.insert(0, [c["text"] for c in cols])
                tables.append({"page_number": page_number, "rows": rows})

    if not any(line.strip() for line in lines):
        raise ExtractionError(
            f"{source_file}: the PDF has no text layer (probably a scan or photo). "
            "Upload the bank's CSV export or a downloaded (not scanned) PDF statement."
        )
    if not tables:
        raise ExtractionError(
            f"{source_file}: no transaction table header (Date / Description / Amount) was found"
        )
    return {"source_file": source_file, "lines": lines, "tables": tables}


# CSV header names seen in NZ internet-banking exports, matched exactly
# (lower-cased) so `Amount (credit)` is never mistaken for `Amount`.
_CSV_ROLES: dict[str, tuple[str, ...]] = {
    "date": ("date", "transaction date", "txn date", "posted date"),
    "payee": (
        "payee", "other party", "op name", "details", "description",
        "memo/description", "transaction details", "narrative", "memo",
    ),
    "particulars": ("particulars", "tp part", "op part"),
    "type": ("type", "tran type", "transaction type", "source code (payment type)"),
    "debit": (
        "debit", "debits", "withdrawal", "withdrawals", "money out",
        "amount (debit)", "paid out",
    ),
    "credit": (
        "credit", "credits", "deposit", "deposits", "money in",
        "amount (credit)", "paid in",
    ),
    "amount": ("amount",),
    "balance": ("balance", "running balance"),
}

_CSV_DATE_FORMATS = ("%d/%m/%Y", "%d/%m/%y", "%Y/%m/%d", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y", "%d %B %Y")

# Bank transaction types that change what a row is, written the way the
# merchant-key rules already expect to strip them again.
_CSV_TYPE_PREFIXES = (("atm", "ATM W/D {name}"),)
_CSV_TYPE_SUFFIXES = (
    ("direct debit", "{name} DIRECT DEBIT"),
    ("bill payment", "{name} BILL PAYMENT"),
    ("automatic payment", "{name} BILL PAYMENT"),
    ("direct credit", "{name} DIRECT CREDIT"),
)


# Short transaction codes used by bank exports, spelled out so the rules
# below read one vocabulary. Matched on the whole cell only.
_CSV_TYPE_CODES = {
    "D/C": "direct credit", "DC": "direct credit", "CR": "direct credit",
    "D/D": "direct debit", "DD": "direct debit",
    "BP": "bill payment", "BILLPAY": "bill payment",
    "AP": "automatic payment", "A/P": "automatic payment",
    "TFR": "transfer", "TFR IN": "transfer", "TFR OUT": "transfer", "FT": "transfer", "XFER": "transfer",
    "ATM": "atm", "ATM W/D": "atm",
}


def _csv_columns(row: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(row):
        text = re.sub(r"\s+", " ", str(cell or "")).strip().lower()
        for role, names in _CSV_ROLES.items():
            if role not in mapping and text in names:
                mapping[role] = idx
                break
    return mapping


def _csv_is_header(mapping: dict[str, int]) -> bool:
    has_money = "amount" in mapping or "debit" in mapping or "credit" in mapping
    return "date" in mapping and has_money and ("payee" in mapping or "particulars" in mapping)


def _csv_date(text: str) -> date | None:
    value = str(text or "").strip()
    for fmt in _CSV_DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _csv_description(cells: dict[str, str], outflow: bool) -> str:
    name = cells.get("payee") or cells.get("particulars") or cells.get("type") or ""
    name = re.sub(r"\s+", " ", name).strip()
    raw_kind = re.sub(r"\s+", " ", cells.get("type") or "").strip().upper()
    kind = _CSV_TYPE_CODES.get(raw_kind, raw_kind.lower())
    if not name:
        return ""
    if "transfer" in kind:
        return f"TFR {'TO' if outflow else 'FROM'} {name}"
    for marker, template in _CSV_TYPE_PREFIXES + _CSV_TYPE_SUFFIXES:
        if marker in kind:
            return template.format(name=name)
    return name


def csv_layout(content: bytes, source_file: str) -> dict[str, Any]:
    """Read a bank CSV export into the neutral layout shape.

    Signed amounts follow the common export convention: negative is money
    leaving the account. For a credit card the convention is read from the
    file's own payment rows, because card exports disagree on the sign of a
    purchase; with no payment row to tell, the default is used and flagged.
    """
    import csv
    import io

    text = None
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ExtractionError(f"{source_file}: CSV is not UTF-8 or Windows-1252 text")

    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    header_idx = next((i for i, r in enumerate(rows) if _csv_is_header(_csv_columns(r))), None)
    if header_idx is None:
        raise ExtractionError(
            f"{source_file}: no CSV header with a date, a payee/description and an amount column"
        )
    cols = _csv_columns(rows[header_idx])
    preamble = [", ".join(c.strip() for c in r if c.strip()) for r in rows[:header_idx]]
    lines = [f"Source file: {source_file}", *preamble]
    account_type = detect_account_type(lines)
    warnings: list[str] = []

    def cell(row: list[str], role: str) -> str:
        idx = cols.get(role)
        return row[idx].strip() if idx is not None and idx < len(row) else ""

    parsed: list[tuple[date, dict[str, str], float, str]] = []
    for row in rows[header_idx + 1:]:
        posted = _csv_date(cell(row, "date"))
        if posted is None:
            continue
        cells = {role: cell(row, role) for role in cols}
        debit = parse_money(cells.get("debit"))
        credit = parse_money(cells.get("credit"))
        if debit or credit:
            signed = abs(credit or 0) - abs(debit or 0)
        else:
            signed = parse_money(cells.get("amount")) or 0.0
        parsed.append((posted, cells, signed, cells.get("balance", "")))

    # Which sign is money out of the applicant's pocket?
    negative_is_out = True
    if account_type == "credit_card" and not ("debit" in cols or "credit" in cols):
        payment_signs = [
            signed for _, cells, signed, _ in parsed
            if signed and _CARD_PAYMENT_RE.search((cells.get("payee") or "").upper())
            and not _CARD_PAYMENT_EXCLUDE_RE.search((cells.get("payee") or "").upper())
        ]
        if payment_signs:
            # A card payment is money in for the card; purchases carry the other sign.
            negative_is_out = sum(1 for s in payment_signs if s > 0) >= len(payment_signs) / 2
        else:
            warnings.append(
                f"{source_file}: credit-card CSV has no payment row, so purchases were read "
                "as negative amounts. Check the totals against the statement."
            )

    table = [["Date", "Description", "Withdrawals", "Deposits", "Balance"]]
    for posted, cells, signed, balance in parsed:
        outflow = (signed < 0) if negative_is_out else (signed > 0)
        description = _csv_description(cells, outflow) or "Not printed"
        value = f"{abs(signed):.2f}" if signed else ""
        table.append([
            posted.isoformat(),
            description,
            value if outflow else "",
            "" if outflow else value,
            balance,
        ])
    if len(table) == 1:
        raise ExtractionError(f"{source_file}: the CSV header was found but no dated rows follow it")
    return {
        "source_file": source_file,
        "lines": lines,
        "tables": [{"page_number": 1, "rows": table}],
        "warnings": warnings,
    }


def analyze_layout(content: bytes, source_file: str) -> dict[str, Any]:
    """Dispatch one uploaded file to the local reader for its format."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise ExtractionError(f"{source_file}: larger than the {MAX_UPLOAD_BYTES} byte limit")
    if content.startswith(b"%PDF"):
        return pdf_layout(content, source_file)
    if source_file.lower().endswith(".csv"):
        return csv_layout(content, source_file)
    if content.startswith((b"\xff\xd8", b"\x89PNG")):
        raise ExtractionError(
            f"{source_file}: images are not read (no OCR). Upload the CSV export or a text PDF."
        )
    raise ExtractionError(
        f"{source_file}: unsupported file type; upload a bank CSV export or a PDF statement"
    )


def extract_and_normalize(
    files: list[tuple[str, bytes]] | None,
    assessment_date: str,
) -> dict[str, Any]:
    """Full pass over an uploaded binder. One rejected file never blocks the others.

    `files` is [(filename, content)] exactly as uploaded. A file that cannot be
    read becomes a rejected account carrying the reason; it never contributes
    invented rows, and the caller sees every error.
    """
    if not files:
        raise ExtractionError("no statement files were uploaded; extraction has nothing to read")

    accounts: list[dict[str, Any]] = []
    transactions: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []

    for name, content in files:
        name = os.path.basename(str(name or "unnamed")) or "unnamed"
        try:
            layout = analyze_layout(content, name)
            batch = normalize(layout, assessment_date)
        except ExtractionError as exc:
            errors.append(str(exc))
            accounts.append(
                {
                    "account_id": hashlib.sha1(name.encode()).hexdigest()[:12],
                    "institution": "Not provided in binder",
                    "account_type": "other",
                    "period_start": assessment_date,
                    "period_end": assessment_date,
                    "source_file": name,
                    "is_statement": False,
                    "reject_reason": str(exc),
                }
            )
            continue
        except Exception as exc:  # noqa: BLE001 - surfaced, never silently dropped
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        warnings.extend(layout.get("warnings") or [])
        accounts.append(batch["account"])
        transactions.extend(batch["transactions"])

    return {
        "assessment_date": assessment_date,
        "applicant": _merge_applicant_evidence(accounts),
        "accounts": accounts,
        "document_index": _document_index(accounts),
        "transactions": transactions,
        "errors": errors,
        "warnings": warnings,
    }


def _merge_applicant_evidence(accounts: list[dict[str, Any]]) -> dict[str, str]:
    fields = ("Full Name(s)", "Age(s)", "Dependants", "Address and living situation")
    merged: dict[str, str] = {}
    for field in fields:
        values = []
        for account in accounts:
            value = (account.get("applicant") or {}).get(field)
            if value and value != "Not provided in binder" and value not in values:
                values.append(value)
        merged[field] = "; ".join(values) if values else "Not provided in binder"
    return merged


def _document_index(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    accepted = [a for a in accounts if a.get("is_statement")]
    accepted.sort(key=lambda a: (a.get("account_label") or "", a.get("period_start") or "", a.get("source_file") or ""))
    return [
        {
            "institution": a.get("institution"),
            "account_id": a.get("account_id"),
            "account_label": a.get("account_label") or "Not provided in binder",
            "account_type": a.get("account_type"),
            "period_start": a.get("period_start"),
            "period_end": a.get("period_end"),
            "days_covered": a.get("days_covered"),
            "days_old": a.get("days_old"),
            "source_file": a.get("source_file"),
            "conduct": a.get("conduct"),
        }
        for a in accepted
    ]


# --------------------------------------------------------------------------
# Local storage
#
# Everything the server keeps lives under DATA_DIR: on Fly that is a mounted
# volume, locally it is ./data (git-ignored, because batches and reports carry
# applicant data). Three folders keep input, working state and deliverables
# apart, the same separation the cloud containers had.
# --------------------------------------------------------------------------


def data_dir() -> "Path":
    from pathlib import Path

    configured = os.environ.get("DATA_DIR")
    root = Path(configured) if configured else Path(__file__).resolve().parent.parent / "data"
    return root


def _store_dir(name: str) -> "Path":
    path = data_dir() / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _report_content_type(filename: str, content_type: str | None = None) -> str:
    if content_type:
        return content_type
    lower = filename.lower()
    if lower.endswith(".html"):
        return "text/html; charset=utf-8"
    if lower.endswith(".xlsx"):
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return "application/octet-stream"


_REPORT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z-[A-Za-z0-9._-]{1,120}$")


def publish_report(
    content: bytes,
    filename: str,
    content_type: str | None = None,
) -> dict[str, Any]:
    """Save a rendered report and return the link the web page downloads it from."""
    from datetime import timezone

    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", os.path.basename(filename)).strip("-.") or "report"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stored = f"{stamp}-{safe}"[:140]
    (_store_dir("reports") / stored).write_bytes(content)
    return {
        "filename": filename,
        "stored_as": stored,
        "download_url": f"/reports/{stored}",
        "content_type": _report_content_type(filename, content_type),
        "size_bytes": len(content),
    }


def report_path(stored_as: str) -> "Path":
    """Path of a published report, refusing anything that is not one."""
    name = str(stored_as or "")
    if not _REPORT_NAME_RE.match(name):
        raise ExtractionError(f"{name!r} is not a published report name")
    path = _store_dir("reports") / name
    if not path.is_file():
        raise BatchNotFound(f"no published report {name!r}")
    return path


# ---------------------------------------------------------------------------
# Canonical batch store
#
# The batch stays on the server and every later step names it by id, so bulk
# data never has to travel back through the browser or any caller.

# A batch id names a file, so it must not be able to name a different one.
# Traversal, slashes and leading dots are all excluded by construction.
_BATCH_ID_RE = re.compile(r"^[0-9a-f]{8}T[0-9a-f]{6}-[0-9a-f]{16}$")


class BatchNotFound(ExtractionError):
    """The id is well formed but no such batch is stored."""


def validate_batch_id(batch_id: str) -> str:
    text = str(batch_id or "").strip()
    if not _BATCH_ID_RE.match(text):
        raise ExtractionError(
            f"batch_id {text!r} is not a valid id; expected the value returned by "
            "extract_and_normalize, e.g. '68b6a1f0T0c3d5e-9f2c4a7b1d8e0f36'"
        )
    return text


def store_batch(batch: dict[str, Any]) -> str:
    """Persist a batch (or a summary) server-side and return its id."""
    from datetime import timezone

    stamp = f"{int(datetime.now(timezone.utc).timestamp()):08x}"
    batch_id = f"{stamp}T{os.urandom(3).hex()}-{os.urandom(8).hex()}"
    payload = json.dumps(batch, ensure_ascii=False).encode("utf-8")
    with open(_store_dir("batches") / f"{batch_id}.json", "xb") as handle:
        handle.write(payload)
    return batch_id


CLASSIFICATION_SUFFIX = ".classifications.json"


def _classification_key(row: dict[str, Any]) -> tuple[str, str]:
    """What makes two classifications the same decision.

    A transaction_id classification is about one row; a merchant one is about
    every row of that merchant. They are different keys on purpose, so a
    per-row correction can sit alongside the merchant rule it overrides.
    """
    txn_id = str(row.get("transaction_id") or "").strip()
    if txn_id:
        return ("txn", txn_id)
    merchant = str(row.get("merchant") or "").strip().upper()
    direction = str(row.get("direction") or "").strip().lower()
    return ("merchant", f"{merchant}\0{direction}" if direction else merchant)


def stored_classifications(batch_id: str) -> list[dict[str, Any]]:
    """Every classification saved so far for a batch, oldest first."""
    batch_id = validate_batch_id(batch_id)
    path = _store_dir("batches") / f"{batch_id}{CLASSIFICATION_SUFFIX}"
    if not path.is_file():
        return []
    stored = json.loads(path.read_text(encoding="utf-8"))
    return stored if isinstance(stored, list) else []


def merge_classifications(
    batch_id: str, rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Accumulate a batch's classifications across saves.

    Last write wins, so a correction is a resend of that one entry. Order is
    stable - previously stored entries keep their position, new ones append -
    so the same calls always produce the same list.
    """
    batch_id = validate_batch_id(batch_id)
    stored = stored_classifications(batch_id)

    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in stored:
        if isinstance(row, dict):
            merged[_classification_key(row)] = row
    known_before = len(merged)

    added = replaced = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = _classification_key(row)
        if key == ("merchant", ""):
            continue
        if key in merged:
            replaced += 1
        else:
            added += 1
        merged[key] = row

    out = list(merged.values())
    path = _store_dir("batches") / f"{batch_id}{CLASSIFICATION_SUFFIX}"
    path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out, {
        "known_before": known_before,
        "sent_this_call": len([r for r in (rows or []) if isinstance(r, dict)]),
        "added": added,
        "replaced": replaced,
        "total": len(out),
    }


def load_batch(batch_id: str) -> dict[str, Any]:
    """Read a stored batch back.

    A missing batch is reported as missing. Returning an empty batch instead
    would let the whole chain proceed and produce a workbook of zeroes.
    """
    batch_id = validate_batch_id(batch_id)
    path = _store_dir("batches") / f"{batch_id}.json"
    if not path.is_file():
        raise BatchNotFound(
            f"no stored batch {batch_id!r}. Upload the statements again and use the new batch_id."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def classification_worklist(batch: dict[str, Any], sample_chars: int = 60) -> list[dict[str, Any]]:
    """One entry per merchant that actually needs a human-level judgement.

    The model's job is to say what kind of spending something is. It does not
    need to see 611 rows to do that: `info` rows carry no money and are already
    settled by extraction, and the remaining rows are the same 238 merchants
    over and over. Sixteen visits to Fu Market are one question, not sixteen.

    Each entry is small on purpose - a merchant, how often, how much, a sample
    line to judge it by. That is the whole context needed to pick a category,
    and it is roughly a quarter of the tokens of an equivalent per-row batch.
    """
    from statistics import median

    groups: dict[str, list[dict[str, Any]]] = {}
    for txn in batch.get("transactions") or []:
        if (txn.get("direction") or "info") == "info":
            continue  # no money moved; extraction has already settled it
        key = str(txn.get("merchant_normalized") or "").upper().strip()
        if not key:
            key = str(txn.get("description") or "").upper().strip()[:sample_chars]
        groups.setdefault(key, []).append(txn)

    worklist = []
    for merchant, rows in groups.items():
        amounts = [abs(float(r.get("amount") or 0)) for r in rows]
        dates = sorted(str(r.get("date") or "") for r in rows)
        directions = sorted({r.get("direction") or "" for r in rows})
        worklist.append(
            {
                "merchant": merchant,
                "occurrences": len(rows),
                "total_amount": round(sum(amounts), 2),
                "median_amount": round(median(amounts), 2) if amounts else 0.0,
                "first_date": dates[0] if dates else None,
                "last_date": dates[-1] if dates else None,
                "direction": directions[0] if len(directions) == 1 else "mixed",
                "sample_description": str(rows[0].get("description") or "")[:sample_chars],
            }
        )
    # Biggest spend first: if the caller ever has to stop early, the money that
    # matters most to a servicing decision is already classified.
    worklist.sort(key=lambda e: -e["total_amount"])
    return worklist
