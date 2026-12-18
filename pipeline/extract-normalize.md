# Extract + normalize

`assessor/extract_normalize.py`. Runs on the server; no bank feed and no
third-party extraction service. Input is the files the reviewer uploads.

## Inputs

- **Bank CSV export** (ASB, ANZ, BNZ, Kiwibank, Westpac and similar). The
  header row is found by its column names (date, payee/details, amount or
  separate debit/credit columns, optional balance). Lines above it are kept
  for bank and account-type detection, and the file name counts too.
- **Text PDF statement** downloaded from internet banking. Words are read
  with their positions (pdfplumber); the ledger header fixes the columns and
  every later line is split into them.
- A scanned PDF or a photo has no text layer and is **rejected with that
  reason**. There is no OCR, so nothing is guessed.

## Binder triage

Reject non-statements before extraction (ANZ card-summary / Ts&Cs). Set `is_statement=false` and `reject_reason`.

## Extract

1. Read CSV columns by name, PDF columns by position under the ledger header.
2. Screenshot-only PDFs (Kiwibank how-to) have no text layer: rejected, ask for the CSV export.
3. Map tables to rows. Keep `raw_anchor` (page + snippet) for audit.

## Date

- Prefer **transaction date** over process date (Westpac two-column specimen).
- If the cell has no year (`03 Sept`), take year from `period_start`/`period_end`.
- December -> January across the period: increment year.

## Amount + direction

`amount` is always **positive**. `direction` carries the sign.

### Everyday / savings

- Withdrawal / debit column -> `outflow`
- Deposit / credit column -> `inflow`
- `POSREJ` -> `info`, amount 0, do not change balance

### Credit card

Opposite of household cash:

| Line | direction | Why |
|---|---|---|
| Purchase / cash advance / fee | `outflow` | Increases debt |
| Payment / refund / `CR` | `inflow` | Reduces debt |
| Interest | `outflow` then **exclude** in classify (`interest_charge`) | |

Unsigned amount + section header (`General Payments & Charges`) + `CR` suffix - that is the Westpac specimen.

Cards usually have **no running balance**. Do not fail the file for a missing balance column. Everyday files should reconcile opening + in - out = closing (within $0.02).

## Merchant key

Strip suburb / city / `NZL` / store street. Uppercase. Collapse spaces.
`Pak N Save Wairau Road Northshore NZL` -> `PAK N SAVE`.

## Output

JSON that validates against `schemas/canonical-transaction.schema.json`.
The review page and `compute_summary` consume `transaction_id` from this batch.
