"""Offline tests for the normalize layer of extract_and_normalize.

No Azure credentials and no network. The layouts below are hand-built to match
what prebuilt-layout returns for the four fixtures in fixtures/samples/, with
the amounts copied verbatim from the PDFs.

Every assertion here corresponds to a bug that has actually shipped:
the salary read as `4`, the declined POSREJ row booked as $3,522 of groceries,
the balance column mistaken for the amount, and `03 Sept` given the wrong year.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "assessor"))

from extract_normalize import (  # noqa: E402
    ExtractionError,
    normalize,
    normalize_merchant,
    parse_money,
    parse_period,
    resolve_date,
    _applicant_evidence,
    _looks_like_person_name,
)

ASSESSMENT = "2026-09-01"
FAILURES: list[str] = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  PASS  {label}: {got!r}")
    else:
        FAILURES.append(f"{label}: got {got!r}, want {want!r}")
        print(f"  FAIL  {label}: got {got!r}, want {want!r}")


def check_true(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {label}")
    else:
        FAILURES.append(f"{label}{': ' + detail if detail else ''}")
        print(f"  FAIL  {label} {detail}")


# ---------------------------------------------------------------- fixtures --

ANZ = {
    "source_file": "ANZ-everyday-FAKE-2026-07.pdf",
    "lines": [
        "ANZ (synthetic) Everyday Account Statement",
        "Account 01-0123-0456789-00   Alex Taylor   12 Example Street, Wellington 6011",
        "Statement period: 1 July 2026 – 31 July 2026",
        "Opening balance: $2,410.22    Closing balance: $3,186.47",
        "Applicant living situation (binder note): Renting. Age: Not provided in binder.",
    ],
    "tables": [
        {
            "page_number": 1,
            "rows": [
                ["Date", "Description", "Withdrawals", "Deposits", "Balance"],
                ["01 Jul 2026", "Opening balance", "", "", "2,410.22"],
                ["02 Jul 2026", "SALARY ACME NZ LTD", "", "4,820.00", "7,230.22"],
                ["04 Jul 2026", "RENT A. LANDLORD 12 EX ST", "2,400.00", "", "4,330.22"],
                ["05 Jul 2026", "Pak N Save Wairau Road Northshore NZL", "186.40", "", "4,143.82"],
                ["18 Jul 2026", "AA INSURANCE MOTOR ANNUAL", "1,200.00", "", "2,042.03"],
                ["31 Jul 2026", "Closing balance", "", "", "3,186.47"],
            ],
        }
    ],
}

KIWIBANK = {
    "source_file": "Kiwibank-everyday-FAKE-2026-06.pdf",
    "lines": [
        "Kiwibank (synthetic) Everyday Statement",
        "Statement period: 1 June 2026 – 30 June 2026",
        "Opening $1,102.00   Closing $1,548.10",
        "POSREJ = declined in-store; balance unchanged (Kiwibank help).",
    ],
    "tables": [
        {
            "page_number": 1,
            "rows": [
                ["Date", "Description", "Withdrawals", "Deposits", "Balance"],
                ["03 Jun 2026", "SALARY ACME LTD", "", "4,820.00", "5,922.00"],
                # Declined: no money column, only the unchanged running balance.
                ["06 Jun 2026", "POSREJ COUNTDOWN KARORI", "", "", "3,522.00"],
                ["10 Jun 2026", "RENT A. LANDLORD", "2,400.00", "", "3,522.00"],
            ],
        }
    ],
}

WESTPAC = {
    "source_file": "Westpac-mastercard-FAKE-2026-07.pdf",
    "lines": [
        "WESTPAC (SYNTHETIC) MASTERCARD STATEMENT",
        "Card •••• 4567   Alex Taylor   Credit limit $6,000.00",
        "Statement period: 8 June 2026 – 7 July 2026    Payment due: 1 August 2026",
        "Credit limit $6,000.00",
    ],
    "tables": [
        {
            "page_number": 1,
            "rows": [
                ["Date", "Process date", "Description", "Amount"],
                ["18 June", "19 June", "The Warehouse Glenfield Auckland NZL", "89.90"],
                ["22 June", "23 June", "Gull Albany Auckland NZL", "71.40"],
                ["05 July", "06 July", "PAYMENT THANK YOU", "200.00 CR"],
                ["03 July", "04 July", "Interest Purchases", "6.30"],
                # Balance-carrying, despite starting with "Interest".
                ["03 July", "04 July", "Interest Brought Forward", "23.40"],
                # The specimen dates its opening balance outside the period.
                ["03 Sept", "04 Sept", "Opening Balance", "47.24 CR"],
            ],
        }
    ],
}

ASB = {
    "source_file": "ASB-visa-FAKE-2026-05.pdf",
    "lines": [
        "ASB (synthetic) Visa Statement",
        "Card  2211   Alex Taylor   Limit $4,000.00",
        "Statement period: 1 May 2026 – 31 May 2026    Due: 25 June 2026",
        "Opening $210.00    Purchases $388.40    Payments $210.00    Closing $388.40",
    ],
    "tables": [
        {
            "page_number": 1,
            "rows": [
                ["Date", "Description", "Amount"],
                # Signed negative, and the wording is PAYMENT FROM - not
                # PAYMENT THANK YOU. Both signals must reach "inflow".
                ["02 May 2026", "PAYMENT FROM ASB 12-3456-7890123-00", "-210.00"],
                ["05 May 2026", "UBER EATS AUCKLAND", "34.50"],
                ["18 May 2026", "AIR NZ INTL SYDNEY  (one-off travel)", "289.00"],
            ],
        }
    ],
}

# A December -> January period, to prove the year rolls forward.
NEW_YEAR = {
    "source_file": "synthetic-newyear.pdf",
    "lines": [
        "BNZ (synthetic) Visa statement",
        "Statement period: 8 December 2025 – 7 January 2026",
        "Credit limit $3,000.00",
    ],
    "tables": [
        {
            "page_number": 1,
            "rows": [
                ["Date", "Description", "Amount"],
                ["20 Dec", "COUNTDOWN NEWMARKET", "88.20"],
                ["03 Jan", "SPOTIFY", "17.99"],
            ],
        }
    ],
}


def by_desc(txns, needle):
    return next(t for t in txns if needle.upper() in t["description"].upper())


# -------------------------------------------------------------------- tests --

print("== helpers ==")
check("parse_money 4,820.00", parse_money("4,820.00"), 4820.0)
check("parse_money $6,000.00", parse_money("$6,000.00"), 6000.0)
check("parse_money blank", parse_money(""), None)
check("parse_money 3200.00 without a comma", parse_money("3200.00"), 3200.0)
check("parse_money -1074.90", parse_money("-1074.90"), -1074.9)
check("parse_money 12", parse_money("12"), 12.0)
try:
    parse_money("4,.00")
    check_true("parse_money rejects mangled '4,.00'", False, "no error raised")
except ExtractionError:
    check_true("parse_money rejects mangled '4,.00'", True)
try:
    parse_money("(cid:127)(cid:127) 2211")
    check_true("parse_money rejects '(cid:' text", False, "no error raised")
except ExtractionError:
    check_true("parse_money rejects '(cid:' text", True)

check(
    "parse_period ANZ",
    parse_period(ANZ["lines"]),
    (__import__("datetime").date(2026, 7, 1), __import__("datetime").date(2026, 7, 31)),
)
check(
    "parse_period label on the next line",
    parse_period(["· Statement period", "20 Jun 2026 - 19 Aug 2026", "20 Jun", "Opening balance"]),
    (__import__("datetime").date(2026, 6, 20), __import__("datetime").date(2026, 8, 19)),
)
check(
    "parse_period 'to' and long month name",
    parse_period(["Statement Period:", "20 May 2026 to 19 August 2026"]),
    (__import__("datetime").date(2026, 5, 20), __import__("datetime").date(2026, 8, 19)),
)
check(
    "parse_period numeric NZ range",
    parse_period(["Statement period 20/05/2026 - 19/08/2026"]),
    (__import__("datetime").date(2026, 5, 20), __import__("datetime").date(2026, 8, 19)),
)
_split = parse_period(["Statement period", "20 Jun 2026 - 19 Aug 2026"])
check(
    "yearless '22 Jun' uses the printed period year",
    resolve_date("22 Jun", _split[0], _split[1]),
    __import__("datetime").date(2026, 6, 22),
)
_card = parse_period(["Statement Period:", "20 May 2026 to 19 August 2026"])
check(
    "yearless '20 May' uses the printed period year",
    resolve_date("20 May", _card[0], _card[1]),
    __import__("datetime").date(2026, 5, 20),
)
check("normalize_merchant supermarket", normalize_merchant("Pak N Save Wairau Road Northshore NZL"), "PAK N SAVE")
check(
    "normalize_merchant two suburbs collapse to one key",
    normalize_merchant("Pak N Save Glenfield Auckland NZL"),
    normalize_merchant("Pak N Save New Lynn Auckland NZL"),
)

print("\n== ANZ everyday ==")
anz = normalize(ANZ, ASSESSMENT)
salary = by_desc(anz["transactions"], "SALARY")
check("salary amount is 4820, not 4", salary["amount"], 4820.0)
check("salary direction", salary["direction"], "inflow")
check("salary balance kept separate", salary["balance"], 7230.22)
check_true(
    "salary amount != its own balance",
    salary["amount"] != salary["balance"],
    f'{salary["amount"]} vs {salary["balance"]}',
)
rent = by_desc(anz["transactions"], "RENT")
check("rent amount positive", rent["amount"], 2400.0)
check("rent direction", rent["direction"], "outflow")
opening = by_desc(anz["transactions"], "Opening balance")
check("opening balance direction", opening["direction"], "info")
check("opening balance amount zeroed", opening["amount"], 0.0)
closing = by_desc(anz["transactions"], "Closing balance")
check("closing balance direction", closing["direction"], "info")
check("account type", anz["account"]["account_type"], "everyday")
check("institution", anz["account"]["institution"], "ANZ")
check("period start", anz["account"]["period_start"], "2026-07-01")
check("days covered", anz["account"]["days_covered"], 31)
check("days old vs 2026-09-01", anz["account"]["days_old"], 32)
check_true(
    "every row carries a raw_anchor",
    all(t.get("raw_anchor") for t in anz["transactions"]),
)
check_true(
    "every amount is positive",
    all(t["amount"] >= 0 for t in anz["transactions"]),
)

print("\n== Kiwibank: the POSREJ trap ==")
kb = normalize(KIWIBANK, ASSESSMENT)
posrej = by_desc(kb["transactions"], "POSREJ")
check("POSREJ amount", posrej["amount"], 0.0)
check("POSREJ direction", posrej["direction"], "info")
check("POSREJ balance still recorded", posrej["balance"], 3522.0)
check_true(
    "3522 never appears as an amount anywhere",
    all(t["amount"] != 3522.0 for t in kb["transactions"]),
)

print("\n== Westpac mastercard: card sign convention ==")
wp = normalize(WESTPAC, ASSESSMENT)
check("account type", wp["account"]["account_type"], "credit_card")
purchase = by_desc(wp["transactions"], "Warehouse")
check("card purchase is an outflow", purchase["direction"], "outflow")
check("card purchase amount", purchase["amount"], 89.90)
payment = by_desc(wp["transactions"], "PAYMENT THANK YOU")
check("card payment (CR) is an inflow", payment["direction"], "inflow")
check("card payment amount", payment["amount"], 200.0)
interest = by_desc(wp["transactions"], "Interest")
check("card interest is an outflow", interest["direction"], "outflow")
check("yearless '18 June' resolves to 2026-06-18", purchase["date"], "2026-06-18")
check("yearless '05 July' resolves to 2026-07-05", payment["date"], "2026-07-05")
check_true(
    "transaction date preferred over process date",
    purchase["date"] == "2026-06-18" and purchase.get("process_date") == "2026-06-19",
    f'date={purchase["date"]} process={purchase.get("process_date")}',
)
check("credit limit captured on the account", wp["account"].get("credit_limit"), 6000.0)

print("\n== December -> January year roll ==")
ny = normalize(NEW_YEAR, ASSESSMENT)
check("20 Dec stays in 2025", by_desc(ny["transactions"], "COUNTDOWN")["date"], "2025-12-20")
check("03 Jan rolls to 2026", by_desc(ny["transactions"], "SPOTIFY")["date"], "2026-01-03")

print("\n== unreadable file fails cleanly, never invents rows ==")
try:
    normalize({"source_file": "empty.pdf", "lines": ["nothing here"], "tables": []}, ASSESSMENT)
    check_true("empty layout raises ExtractionError", False, "no error raised")
except ExtractionError as exc:
    check_true("empty layout raises ExtractionError", True)
    print(f"        -> {exc}")

print("\n== ASB visa: signed payment (Cursor blocker 1) ==")
asb = normalize(ASB, ASSESSMENT)
pay = by_desc(asb["transactions"], "PAYMENT FROM ASB")
check("card payment amount is positive", pay["amount"], 210.0)
check("PAYMENT FROM ... -210.00 is an inflow", pay["direction"], "inflow")
eats = by_desc(asb["transactions"], "UBER EATS")
check("card purchase stays an outflow", eats["direction"], "outflow")
check("ASB account type", asb["account"]["account_type"], "credit_card")
check_true("ASB yields transactions", len(asb["transactions"]) == 3, str(len(asb["transactions"])))

print("\n== Westpac: Interest Brought Forward (Cursor blocker 2) ==")
ibf = by_desc(wp["transactions"], "Interest Brought Forward")
check("Interest Brought Forward direction", ibf["direction"], "info")
check("Interest Brought Forward amount", ibf["amount"], 0.0)
ip = by_desc(wp["transactions"], "Interest Purchases")
check("Interest Purchases is still an outflow", ip["direction"], "outflow")
check("Interest Purchases amount", ip["amount"], 6.30)
ob = by_desc(wp["transactions"], "Opening Balance")
check("out-of-period Opening Balance is info", ob["direction"], "info")
check("out-of-period Opening Balance not dated 2026-09-03", ob["date"], "2026-06-08")

print("\n== applicant / account_label / conduct from printed text only ==")
anz = normalize(ANZ, ASSESSMENT)
check("ANZ printed name", anz["account"]["applicant"]["Full Name(s)"], "Alex Taylor")
check(
    "PROCESS DATE is not treated as a person name",
    _applicant_evidence(["PROCESS DATE", "Account 01-0123-0456789-00   Alex Taylor"])["Full Name(s)"],
    "Alex Taylor",
)
unsplitting = _applicant_evidence(
    [
        "Account 01-0123-0456789-00 Alex Taylor 12 Example Street, Wellington 6011",
        "Statement period: 8 June 2026 - 7 July 2026 Payment due: 1 August 2026",
        "Applicant living situation (binder note): Renting.",
    ]
)
check("name from an unsplitting DI line", unsplitting["Full Name(s)"], "Alex Taylor")
check(
    "synthetic fixture banner is not a person name",
    _applicant_evidence(["ANZ (synthetic) Everyday Account Statement", "SYNTHETIC TEST FIXTURE", "Alex Taylor"])["Full Name(s)"],
    "Alex Taylor",
)
check_true(
    "address is the street, not the statement-period line",
    unsplitting["Address and living situation"].startswith("12 Example Street")
    and "August" not in unsplitting["Address and living situation"]
    and "Renting" in unsplitting["Address and living situation"],
    unsplitting["Address and living situation"],
)
check("ANZ age stays unset when the statement says so", anz["account"]["applicant"]["Age(s)"], "Not provided in binder")
check_true(
    "ANZ address and living situation are printed",
    "12 Example Street" in anz["account"]["applicant"]["Address and living situation"]
    and "Renting" in anz["account"]["applicant"]["Address and living situation"],
    anz["account"]["applicant"]["Address and living situation"],
)
check("ANZ account_label is the printed number", anz["account"]["account_label"], "01-0123-0456789-00")
check("Westpac card label is masked last-4", wp["account"]["account_label"], "Card ending 4567")
kb = normalize(KIWIBANK, ASSESSMENT)
check_true(
    "POSREJ is recorded as irregular activity, not omitted",
    kb["account"]["conduct"]["irregular_activity"]["identified"] is True,
    str(kb["account"]["conduct"]["irregular_activity"]),
)
check_true(
    "clean fee check says none identified",
    kb["account"]["conduct"]["late_dishonour_unarranged_fees"]["identified"] is False,
    str(kb["account"]["conduct"]["late_dishonour_unarranged_fees"]),
)

print("\n== account type comes from the masthead, not transaction text ==")
# Found only by the first live Document Intelligence run: the ANZ everyday
# statement was typed as a credit card because a transaction line reads
# `TFR TO VISA 4567`. Cash accounts pay off cards; that does not make them one.
# Shaped the way Document Intelligence actually emitted this file on the first
# live run: header cells and ledger text both appear in page.lines.
ANZ_WITH_VISA_ROW = {
    **ANZ,
    "lines": ANZ["lines"] + [
        "Date", "Description", "Withdrawals", "Deposits", "Balance",
        "03 Jul 2026", "TFR TO VISA 4567", "500.00",
    ],
}
check(
    "everyday statement mentioning VISA in a transaction stays everyday",
    normalize(ANZ_WITH_VISA_ROW, ASSESSMENT)["account"]["account_type"],
    "everyday",
)
check("mastercard masthead still detected", normalize(WESTPAC, ASSESSMENT)["account"]["account_type"], "credit_card")
check("visa masthead still detected", normalize(ASB, ASSESSMENT)["account"]["account_type"], "credit_card")

print("\n== a posted row with an unreadable date is reported, never dropped ==")
BAD = {
    "source_file": "bad-date.pdf",
    "lines": ["Kiwibank (synthetic)", "Statement period: 1 June 2026 – 30 June 2026"],
    "tables": [{"page_number": 1, "rows": [
        ["Date", "Description", "Withdrawals", "Deposits", "Balance"],
        ["", "PAK N SAVE WAIRAU", "186.40", "", "3,000.00"],
    ]}],
}
try:
    normalize(BAD, ASSESSMENT)
    check_true("unreadable date on a posted row raises", False, "no error raised")
except ExtractionError as exc:
    check_true("unreadable date on a posted row raises", True)
    print(f"        -> {exc}")

print("\n== totals-at-end-of-page is chrome, not a posting ==")
TOTALS_PAGE = {
    "source_file": "kiwibank-realish.pdf",
    "lines": [
        "Kiwibank (synthetic)",
        "Statement period",
        "20 Jun 2026 - 19 Aug 2026",
    ],
    "tables": [{"page_number": 1, "rows": [
        ["Date", "Description", "Withdrawals", "Deposits", "Balance"],
        ["22 Jun", "COUNTDOWN ALBANY", "86.40", "", "1,200.00"],
        ["Totals at end", "of page", "86.40", "", "1,200.00"],
    ]}],
}
totals_batch = normalize(TOTALS_PAGE, ASSESSMENT)
check("totals row does not reject the file", totals_batch["account"]["is_statement"], True)
check("posted row still extracted", len([t for t in totals_batch["transactions"] if t["amount"] == 86.4]), 1)
check(
    "totals chrome is not a transaction",
    any("of page" in t["description"].lower() for t in totals_batch["transactions"]),
    False,
)

print("\n== local extraction: text PDFs from fixtures/samples ==")
from extract_normalize import analyze_layout, csv_layout, extract_and_normalize as run_batch  # noqa: E402

# The sample PDFs are generated (fixtures/generate_fixtures.py) and not
# committed; without them the PDF checks are skipped, not failed.
SAMPLES = ROOT / "fixtures" / "samples"
if not (SAMPLES / "ANZ-everyday-FAKE-2026-07.pdf").is_file():
    print("  SKIP  sample PDFs missing; run python fixtures/generate_fixtures.py")
_pdf = {
    p.name: run_batch([(p.name, p.read_bytes())], ASSESSMENT)
    for p in sorted(SAMPLES.glob("*.pdf"))
}
for name, result in _pdf.items():
    check_true(f"{name} reads with no errors", not result["errors"], result["errors"])
    check_true(f"{name} yields postings", any(t["direction"] != "info" for t in result["transactions"]))

if _pdf:
    _anz = _pdf["ANZ-everyday-FAKE-2026-07.pdf"]
    check("ANZ PDF institution", _anz["accounts"][0]["institution"], "ANZ")
    check("ANZ PDF opening balance", _anz["accounts"][0].get("opening_balance"), 2410.22)
    check("ANZ PDF closing balance", _anz["accounts"][0].get("closing_balance"), 3186.47)
    _anz_net = round(sum(
        t["amount"] if t["direction"] == "inflow" else -t["amount"]
        for t in _anz["transactions"] if t["direction"] != "info"
    ), 2)
    check("ANZ PDF postings reconcile opening to closing", _anz_net, round(3186.47 - 2410.22, 2))
    check("ASB PDF is a credit card", _pdf["ASB-visa-FAKE-2026-05.pdf"]["accounts"][0]["account_type"], "credit_card")
    check("Westpac PDF is a credit card", _pdf["Westpac-mastercard-FAKE-2026-07.pdf"]["accounts"][0]["account_type"], "credit_card")

# A PDF with pages but no text layer, which is what a scan looks like.
_BLANK_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)
try:
    analyze_layout(_BLANK_PDF, "scan.pdf")
    check_true("a PDF with no text layer is refused", False, "no error raised")
except ExtractionError as exc:
    check_true("a PDF with no text layer is refused", "no text layer" in str(exc), exc)
for content, name, label in [
    (b"\xff\xd8\xff\xe0 photo", "statement.jpg", "a photo"),
    (b"hello", "notes.txt", "a text file"),
]:
    try:
        analyze_layout(content, name)
        check_true(f"{label} is refused with a reason", False, "no error raised")
    except ExtractionError as exc:
        check_true(f"{label} is refused with a reason", True)
        print(f"        -> {exc}")

print("\n== local extraction: bank CSV exports ==")


def _csv(text: str, name: str):
    return run_batch([(name, text.encode("utf-8"))], ASSESSMENT)


asb_csv = _csv(
    "Created date / time : 02 September 2026 / 09:00:00\n"
    "Bank 12; Branch 3000; Account 0123456-50 (Streamline)\n"
    "From date 20260601\nTo date 20260630\n\n"
    "Date,Unique Id,Tran Type,Cheque Number,Payee,Memo,Amount\n"
    "2026/06/02,1,D/C,,ACME NZ LTD,SALARY,3200.00\n"
    "2026/06/03,2,EFTPOS,,PAK N SAVE GLENFIELD,4835-****-****-1234,-152.40\n"
    "2026/06/05,3,D/D,,MERIDIAN ENERGY,,-180.00\n"
    "2026/06/09,4,TFR OUT,,SAVINGS,,-500.00\n",
    "ASB-export-0123456.csv",
)
check_true("ASB CSV reads with no errors", not asb_csv["errors"], asb_csv["errors"])
check("ASB CSV institution from file name", asb_csv["accounts"][0]["institution"], "ASB")
_asb = {t["description"]: t for t in asb_csv["transactions"]}
check("salary is an inflow", _asb["ACME NZ LTD DIRECT CREDIT"]["direction"], "inflow")
check("salary amount", _asb["ACME NZ LTD DIRECT CREDIT"]["amount"], 3200.0)
check("supermarket is an outflow", _asb["PAK N SAVE GLENFIELD"]["direction"], "outflow")
check("direct debit keeps its marker", "MERIDIAN ENERGY DIRECT DEBIT" in _asb, True)
check("transfer written as the bank does", "TFR TO SAVINGS" in _asb, True)
check("dates are ISO", _asb["PAK N SAVE GLENFIELD"]["date"], "2026-06-03")

kb_csv = _csv(
    "Account number,Date,Memo/Description,Source Code (payment type),TP ref,TP part,TP code,"
    "OP ref,OP part,OP code,OP name,OP Bank Account Number,Amount (credit),Amount (debit),Amount,Balance\n"
    "38-9000-0123456-00,01-06-2026,COUNTDOWN PONSONBY ;,POS,,,,,,,,,,45.10,-45.10,954.90\n"
    "38-9000-0123456-00,02-06-2026,WINZ ;,DC,,,,,,,,,120.00,,120.00,1074.90\n",
    "Kiwibank-everyday.csv",
)
check_true("Kiwibank CSV reads with no errors", not kb_csv["errors"], kb_csv["errors"])
_kb = sorted(kb_csv["transactions"], key=lambda t: t["date"])
check("separate debit column is an outflow", (_kb[0]["direction"], _kb[0]["amount"]), ("outflow", 45.1))
check("separate credit column is an inflow", (_kb[1]["direction"], _kb[1]["amount"]), ("inflow", 120.0))
check("balance column carried", _kb[1].get("balance"), 1074.9)

card_csv = _csv(
    "Date,Amount,Other Party,Description,Reference,Particulars,Analysis Code\n"
    "03/07/2026,25.99,NETFLIX.COM,,,,\n"
    "10/07/2026,-400.00,PAYMENT THANK YOU,,,,\n"
    "12/07/2026,61.20,Z ENERGY TAKAPUNA,,,,\n",
    "Westpac-mastercard-export.csv",
)
check_true("card CSV reads with no errors", not card_csv["errors"], card_csv["errors"])
check("card CSV is a credit card", card_csv["accounts"][0]["account_type"], "credit_card")
_card = {t["description"]: t["direction"] for t in card_csv["transactions"]}
check("card purchase (positive here) is an outflow", _card["NETFLIX.COM"], "outflow")
check("card payment (negative here) is an inflow", _card["PAYMENT THANK YOU"], "inflow")

nosign = csv_layout(
    b"Date,Amount,Other Party\n03/07/2026,-25.99,NETFLIX.COM\n", "Westpac-mastercard-2.csv"
)
check_true("card CSV with no payment row says the sign was assumed", bool(nosign["warnings"]), nosign)

mixed = run_batch(
    [
        ("Kiwibank-everyday.csv", kb_csv and (
            b"Date,Payee,Amount\n01/06/2026,COUNTDOWN,-10.00\n"
        )),
        ("broken.csv", b"just,some,words\n"),
    ],
    ASSESSMENT,
)
check("one unreadable file does not block the other", len(mixed["transactions"]), 1)
check_true("the unreadable file is reported", any("broken.csv" in e for e in mixed["errors"]), mixed["errors"])
_rejected = [a for a in mixed["accounts"] if a.get("is_statement") is False]
check("the unreadable file is a rejected account", [a["source_file"] for a in _rejected], ["broken.csv"])
try:
    run_batch([], ASSESSMENT)
    check_true("no files is an error", False, "no error raised")
except ExtractionError as exc:
    check_true("no files is an error", True)
    print(f"        -> {exc}")

print("\n== schema conformance ==")
REQUIRED_TXN = {"transaction_id", "account_id", "date", "description", "amount", "direction", "source_file"}
ALLOWED_TXN = REQUIRED_TXN | {"process_date", "merchant_normalized", "balance", "raw_amount_text", "raw_anchor"}
REQUIRED_ACC = {"account_id", "institution", "account_type", "period_start", "period_end", "source_file"}
ALLOWED_ACC = REQUIRED_ACC | {
    "account_label", "days_covered", "days_old", "opening_balance",
    "closing_balance", "credit_limit", "is_statement", "reject_reason",
    "applicant", "conduct",
}
DIRECTIONS = {"inflow", "outflow", "info"}
TYPES = {"everyday", "savings", "credit_card", "loan", "other"}

all_batches = [anz, kb, wp, ny, asb]
bad = []
ids = set()
for b in all_batches:
    acc = b["account"]
    if not REQUIRED_ACC <= set(acc) or not set(acc) <= ALLOWED_ACC:
        bad.append(f"account keys off for {acc['source_file']}: {sorted(set(acc) ^ ALLOWED_ACC)}")
    if acc["account_type"] not in TYPES:
        bad.append(f"bad account_type {acc['account_type']}")
    for t in b["transactions"]:
        if not REQUIRED_TXN <= set(t) or not set(t) <= ALLOWED_TXN:
            bad.append(f"txn keys off: {sorted(set(t) - ALLOWED_TXN)}")
        if t["direction"] not in DIRECTIONS:
            bad.append(f"bad direction {t['direction']}")
        if t["amount"] < 0:
            bad.append(f"negative amount {t['amount']}")
        ids.add(t["transaction_id"])

total = sum(len(b["transactions"]) for b in all_batches)
check_true("no unexpected / missing schema fields", not bad, "; ".join(bad[:3]))
check("transaction_ids are unique", len(ids), total)

print("\n" + "=" * 62)
if FAILURES:
    print(f"{len(FAILURES)} check(s) failed so far; continuing with regression checks.")
else:
    print(f"Core checks passed. {total} transactions across {len(all_batches)} synthetic layouts.")


print("== the applicant name field must not be filled from an address ==")
# Shape taken from a real NZ statement header. Before this guard, the holder
# name came out as "LAURINA ROAD; Private Bag" on a lending assessment.
_addr_header = [
    "ANZ Bank New Zealand Limited",
    "MR A TAYLOR",
    "12 Laurina Road",
    "Private Bag 92046",
    "Auckland 1142",
]
_got = _applicant_evidence(_addr_header)["Full Name(s)"]
check_true("a street name is not offered as the account holder", "LAURINA" not in _got.upper(), _got)
check_true("a postal address is not offered either", "PRIVATE BAG" not in _got.upper(), _got)
check("a titled initial and surname is kept as the printed holder name", _got, "MR A TAYLOR")

for _bad in ["Laurina Road", "Private Bag", "Po Box", "Barfoot Limited", "Smales Trust"]:
    check_true(f"{_bad!r} is not a person", not _looks_like_person_name(_bad), _bad)
for _good in ["Alex Taylor", "Wei Zhang", "Mary-Jane O'Brien"]:
    check_true(f"{_good!r} still reads as a person", _looks_like_person_name(_good), _good)

# Regression: a holder name sharing one unsplit DI line with an address must
# still be found. Cutting the whole line lost it; cutting only the address span
# keeps it.
check("a holder name beside an address is still extracted",
      _applicant_evidence(["Account 01-0123-0456789-00 Alex Taylor 12 Example Street, Wellington 6011"])
      ["Full Name(s)"], "Alex Taylor")

# A foreign-currency purchase prints its converted amount on one row and its
# merchant on the fee row beneath. Zeroing that second row is right; throwing
# away the only copy of the merchant name is not - 31 rows of OpenAI,
# Anthropic, Vercel and GitHub reached the classifier as a bare exchange rate.
from extract_normalize import attach_fx_merchants  # noqa: E402


def _fx_rows():
    return [
        {"transaction_id": "a", "date": "2026-05-21", "amount": 35.03, "direction": "outflow",
         "description": "POS W/D 20.00USD @ 0.5816 conversion rate",
         "merchant_normalized": "20.00USD @ 0.5816 CONVERSION RATE"},
        {"transaction_id": "b", "date": "2026-05-21", "amount": 0.0, "direction": "info",
         "description": "(INC. $0.64 INTERNATIONAL TRANSACTION FEE) VERCEL INC. VERCEL.COM CA",
         "merchant_normalized": ""},
    ]


_rows = _fx_rows()
_before = [(r["amount"], r["direction"]) for r in _rows]
check_true("one bare conversion row takes the merchant beneath it", attach_fx_merchants(_rows) == 1)
check_true("the merchant is now on the money row", "VERCEL" in _rows[0]["description"], _rows[0]["description"])
check_true("merchant_normalized is rebuilt from the name, not the rate",
           "VERCEL" in _rows[0]["merchant_normalized"], _rows[0]["merchant_normalized"])
check_true("no amount or direction moved", [(r["amount"], r["direction"]) for r in _rows] == _before)
check_true("the fee row still moves no money", _rows[1]["amount"] == 0.0)

# A row that already names its merchant must not have another one appended.
_named = [
    {"transaction_id": "c", "date": "2026-05-28", "amount": 25.73, "direction": "outflow",
     "description": "POS W/D AGENT-ROOM.COM AUCKLAND NZ 15.00USD @ 0.5830 conversion rate",
     "merchant_normalized": "AGENT-ROOM.COM"},
    {"transaction_id": "d", "date": "2026-05-28", "amount": 0.0, "direction": "info",
     "description": "(INC. $0.44 INTERNATIONAL TRANSACTION FEE) SOMETHING ELSE",
     "merchant_normalized": ""},
]
check_true("a row that already named its merchant is left alone", attach_fx_merchants(_named) == 0)
check("the named row is unchanged", _named[0]["merchant_normalized"], "AGENT-ROOM.COM")

# Never borrow from an unrelated posting: only the fee row, only same day.
_unrelated = _fx_rows()
_unrelated[1] = {"transaction_id": "e", "date": "2026-05-21", "amount": 6.41, "direction": "outflow",
                 "description": "SMALES FARM PARKING AUCKLAND", "merchant_normalized": "SMALES FARM PARKING"}
check_true("an ordinary posting underneath is not borrowed from", attach_fx_merchants(_unrelated) == 0)

_next_day = _fx_rows()
_next_day[1]["date"] = "2026-05-22"
check_true("a fee row dated differently is not attached", attach_fx_merchants(_next_day) == 0)

_last = [_fx_rows()[0]]
check_true("a conversion row with nothing beneath it is left as it is", attach_fx_merchants(_last) == 0)

print("\n" + "=" * 62)
if FAILURES:
    print(f"FAILED ({len(FAILURES)}):")
    for failure in FAILURES:
        print("  -", failure)
    sys.exit(1)
print(f"All checks passed. {total} transactions across {len(all_batches)} synthetic layouts.")
