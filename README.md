<div align="center">

<img src="docs/assets/banner.svg" alt="Kiwi Statement Assessor — NZ bank statements to a lender-ready servicing report" width="100%" />

# kiwi-knowledge-bill-ocr

**Turn New Zealand bank statements into a lender-ready servicing assessment.**
Upload bank CSV exports or text PDF statements to a small web app, review what each merchant is, let code compute every total, and produce Excel / HTML reports for an underwriter. No paid cloud service and no bank-data API: it runs on your own computer or on one small Fly.io machine.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-web%20app-009688?logo=fastapi&logoColor=white)
![Fly.io](https://img.shields.io/badge/deploy-Fly.io-8B5CF6)
![Synthetic data only](https://img.shields.io/badge/data-synthetic%20only-2EA44F)

[How it works](#how-it-works) · [Design rule](#the-one-design-rule) · [Run locally](#run-locally) · [Fly.io](#run-on-flyio) · [Tests](#tests)

</div>

---

## The problem

Mortgage and credit servicing in New Zealand means reading months of bank statements and answering: *what does this household really spend each month, what do they earn, and what do they already owe?* Doing it by hand is slow. Asking an LLM to do it end to end is worse — models are good at recognising "this is a power bill", and bad at adding up 400 transactions the same way twice.

This project splits the job along that line.

## The one design rule

> **Classification is a label. It never computes totals.**

Today the labels come from a person on the review page, pre-filled where merchant memory or a name pattern already knows the answer. A trained classifier can take over the same job later without touching the calc engine.

| Lives in **code** (deterministic, tested) | Lives in the **classification** (judgement) |
|---|---|
| Parsing statements into canonical rows | Which category a transaction belongs to |
| Exclusions (internal transfers, card / loan / mortgage repayments, interest, redraws, reimbursements) | Whether a line is one-off or recurring |
| Frequency detection & monthly equivalents | Applicant-specific context |
| Account-conduct flags per statement account | Part 5 assessor commentary |
| Every figure in Parts 1–4 of the report | — and it may not introduce new numbers |

Every number an underwriter reads was produced by Python and covered by a test. A classification is a JSON label, validated against a schema.

## How it works

```mermaid
flowchart LR
    IN([Bank CSV exports<br/>or text PDF statements]) --> X
    subgraph Web app - assessor/server.py
        X["extract_normalize<br/>CSV columns / PDF word positions"]
        W["review worklist<br/>one row per merchant"]
        C["compute_summary<br/>pure Python"]
        R["render_report / render_html"]
    end
    X --> ROWS[(Canonical transactions)]
    ROWS --> W
    MEM[(Merchant memory)] -. pre-fills .-> W
    W --> LAB[(Classifications<br/>JSON)]
    ROWS --> C
    LAB --> C
    C --> SUM[(Part 1–4<br/>figures)]
    SUM --> R
    R --> XLSX([lender-assessment.xlsx<br/>+ HTML report])
    R -. confirmed public brands .-> MEM
```

The page walks through four steps:

1. **Upload** CSV or PDF statements. Each file is read on the server; a scanned PDF or photo is rejected with that reason (there is no OCR, so nothing is guessed).
2. **Review** one row per merchant and direction, biggest money first. Memory and name patterns pre-fill what they know; you choose a category for the rest. The [classification guide](docs/classification-guide.md) has the rules.
3. **Compute** the Part 1–4 figures in code.
4. **Report**: Excel + HTML, with your commentary in Part 5. Optionally teach merchant memory the public brands you confirmed (people, employers and payers are never stored).

## The report

The output follows a lender expense-pack layout ([`templates/lender-assessment.md`](templates/lender-assessment.md)):

| Section | Contents |
|---|---|
| **1. Applicant profile** | Applicant details, linked-account inventory, document index and account-conduct summary |
| **1.4 Income verification** | Credits and binder income — placed before expenses so servicing has a numerator |
| **Part 1** | Applicant expense summary — monthly-equivalent totals per category |
| **Part 2** | Regular expenses — categorised line items with frequency assessment and calculation tables |
| **Part 3** | One-off expenses |
| **Part 4** | Existing liabilities |
| **Part 5** | Assessor commentary — written on the report step, may not introduce numbers absent from Parts 1–4 |

### Taxonomy

Exactly **15 living-expense categories** tuned for NZ servicing, not household budgeting ([`schemas/taxonomy.md`](schemas/taxonomy.md)):

Transport · Utilities · Insurance · Food, Grocery, Clothing & Personal Care · Recreation & Entertainment · Monthly Subscriptions · Education · KiwiSaver & Savings / Investments · Childcare & Child Support · Donations / Tithings · Rent / Board Paid · Medical · Extracurricular · Other · One-Off

with insurance and utility sub-types, explicit exclusions (never counted as living expenses), and council rates flagged for the underwriter rather than guessed.

## HTTP API

Served by `assessor/server.py` next to the page. Bulk data stays on the server; later steps name it by id.

| Route | Does |
|---|---|
| `POST /api/assessments` | Multipart upload (`files`, `assessment_date`) → canonical batch + review worklist |
| `GET /api/batches/{batch_id}` | The batch's accounts, warnings and worklist with saved decisions |
| `POST /api/batches/{batch_id}/classifications` | Save merchant decisions (last write wins) |
| `POST /api/batches/{batch_id}/summary` | Exclusions, frequency detection, monthly equivalents, conduct counts, Part 1 / 3 / 4 figures |
| `POST /api/summaries/{summary_id}/report` | `.xlsx` and `.html` download links; `commentary` goes into Part 5, `remember` updates merchant memory |
| `GET /healthz` | Liveness check |

## Repository layout

| Path | What it is |
|---|---|
| `assessor/` | The app: extraction, calc engine, report renderers and the FastAPI server |
| `web/` | The review page (one HTML file, no build step) |
| `pipeline/` | Tests for every module, the merchant-memory builder and the extract/normalise design note |
| `schemas/` | Canonical transaction + classification JSON Schemas, and the expense taxonomy |
| `templates/` | Report template and the Excel builder (`build_excel.py`) |
| `fixtures/` | Synthetic statement generator + notes on public NZ statement layouts |
| `docs/` | Classification guide for reviewers |
| `specs/` | The original assessment specification |

## Run locally

```bash
pip install -r requirements.txt
python assessor/server.py          # http://localhost:8080
```

`DATA_DIR` (default `./data`, git-ignored) holds batches, reports and the learned merchant memory. Set `PORT` / `HOST` to change where it listens.

## Run on Fly.io

The app is private: `fly.toml` has no public service, so the only way in is a tunnel from your own computer. Fly bills by usage: one `shared-cpu-1x` 512 MB machine plus a 1 GB volume costs a few US dollars a month while the machine runs; stop it when you are not using it.

```bash
fly auth login
fly apps create <app-name>                     # then set app = "<app-name>" in fly.toml
fly volumes create assessor_data --region syd --size 1 -a <app-name>
fly deploy                                     # builds the Dockerfile on Fly's builder
fly proxy 8080:8080 -a <app-name>              # leave running, open http://localhost:8080
```

Optional extra lock: `fly secrets set APP_PASSWORD=<something> -a <app-name>` turns on a browser login (user `assessor`).

Stop / start the machine to control cost: `fly machine list -a <app-name>`, then `fly machine stop <id>` / `fly machine start <id>`.

## Tests

```bash
pip install -r requirements-dev.txt
python fixtures/generate_fixtures.py   # sample PDFs used by the extraction tests
python -m pytest -q pipeline
```

Most `pipeline/test_*.py` files are also standalone harnesses (`python pipeline/test_extract_normalize.py`) that run the real modules and assert exact figures. `test_server.py` drives the web API from upload to downloaded report.

### Generated files (not committed)

```bash
python3 fixtures/generate_fixtures.py   # synthetic FAKE statement PDFs
python3 templates/build_excel.py        # lender-assessment template + gold .xlsx
```

## Data & privacy

**No real customer data and no statement PDFs from any bank are in this repository.** Every fixture is synthetic, generated by `fixtures/generate_fixtures.py`. Statement layouts were modelled on publicly documented formats ([`fixtures/SOURCES.md`](fixtures/SOURCES.md)).

This project produces an assessment *aid*. Figures should be reviewed by a qualified assessor before any lending decision.

---

If you work on lending, OCR or LLM-plus-code pipelines and this pattern is useful, a ⭐ helps others find it.
