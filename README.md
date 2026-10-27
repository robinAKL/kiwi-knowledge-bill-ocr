<div align="center">

<img src="docs/assets/banner.svg" alt="Kiwi Statement Assessor — NZ bank statements to a lender-ready servicing report" width="100%" />

# kiwi-knowledge-bill-ocr

**Turn New Zealand bank statements into a lender-ready servicing assessment.**
Send PDFs from private Azure Blob storage to Akahu Apply, let AI review ambiguous transactions, let code compute every total, and produce Excel / HTML reports for an underwriter.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![Azure Functions](https://img.shields.io/badge/Azure-Functions-0062AD?logo=azurefunctions&logoColor=white)
![Akahu Apply](https://img.shields.io/badge/Bank%20data-Akahu%20Apply-536DFE)
![AI Foundry](https://img.shields.io/badge/Azure-AI%20Foundry-5E5ADB)
![Synthetic data only](https://img.shields.io/badge/data-synthetic%20only-2EA44F)

[How it works](#how-it-works) · [Design rule](#the-one-design-rule) · [API](#http-api) · [Deploy](#deploy) · [Tests](#tests)

</div>

---

## The problem

Mortgage and credit servicing in New Zealand means reading months of bank statements and answering: *what does this household really spend each month, what do they earn, and what do they already owe?* Doing it by hand is slow. Asking an LLM to do it end to end is worse — models are good at recognising "this is a power bill", and bad at adding up 400 transactions the same way twice.

This project splits the job along that line.

## The one design rule

> **The model classifies. It never computes totals.**

| Lives in **code** (deterministic, tested) | Lives in the **agent prompt** (judgement) |
|---|---|
| Parsing statements into canonical rows | Which category a transaction belongs to |
| Exclusions (internal transfers, card / loan / mortgage repayments, interest, redraws, reimbursements) | Whether a line is one-off or recurring |
| Frequency detection & monthly equivalents | Applicant-specific context |
| Account-conduct flags per statement account | Part 5 assessor commentary |
| Every figure in Parts 1–4 of the report | — and it may not introduce new numbers |

Every number an underwriter reads was produced by Python and covered by a test. The model's output is JSON labels, validated against a schema.

## How it works

```mermaid
flowchart LR
    PDF([Statement PDFs in private Azure Blob<br/>one case folder per assessment]) --> X
    subgraph Azure Function App
        X["assess_with_akahu<br/>Akahu Apply + canonical adapter"]
        C["compute_summary<br/>pure Python"]
        R["render_report<br/>openpyxl"]
    end
    X --> ROWS[(Canonical transactions<br/>+ confident Akahu mappings)]
    ROWS --> AG{{"AI Foundry agent<br/>reviews unresolved merchants"}}
    AG --> LAB[(Review classifications<br/>JSON)]
    ROWS --> C
    LAB --> C
    C --> SUM[(Part 1–4<br/>figures)]
    SUM --> R
    AG -. Part 5 commentary .-> R
    R --> XLSX([lender-assessment.xlsx<br/>+ HTML report])
```

```mermaid
sequenceDiagram
    autonumber
    participant U as Assessor
    participant A as Foundry agent
    participant F as Function App
    participant AK as Akahu Apply

    U->>F: upload PDFs to Blob case folder
    U->>A: name binder/prefix and request assessment
    A->>F: assess_with_akahu(binder, prefix, assessment_date)
    F->>AK: create application, upload PDFs, create report
    AK-->>F: report JSON (accounts, transactions, categories)
    F-->>A: batch_id + unresolved classification_worklist
    A->>A: classify unresolved merchants only
    A->>F: compute_summary(batch_id, classifications)
    F-->>A: Part 1–4 numbers (code-computed)
    A->>F: render_report(summary + Part 5 commentary)
    F-->>U: Excel + HTML download URLs
```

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
| **Part 5** | Assessor commentary — model-written, may not introduce numbers absent from Parts 1–4 |

### Taxonomy

Exactly **15 living-expense categories** tuned for NZ servicing, not household budgeting ([`schemas/taxonomy.md`](schemas/taxonomy.md)):

Transport · Utilities · Insurance · Food, Grocery, Clothing & Personal Care · Recreation & Entertainment · Monthly Subscriptions · Education · KiwiSaver & Savings / Investments · Childcare & Child Support · Donations / Tithings · Rent / Board Paid · Medical · Extracurricular · Other · One-Off

with insurance and utility sub-types, explicit exclusions (never counted as living expenses), and council rates flagged for the underwriter rather than guessed.

## HTTP API

Three routes on the Function App (`host.json` route prefix `api`), described for the agent by one OpenAPI spec, [`foundry/openapi-servicing.json`](foundry/openapi-servicing.json):

| Route | Does |
|---|---|
| `POST /api/assess_with_akahu` | Read one case folder from Blob → Akahu Apply → canonical rows and unresolved classification worklist. Primary path; no Document Intelligence. |
| `POST /api/compute_summary` | Exclusions, frequency detection, monthly equivalents, conduct counts, Part 1 / 3 / 4 figures |
| `POST /api/render_report` | Fills the lender-assessment template and returns the `.xlsx` and `.html` links (`format=both`) |

## Repository layout

| Path | What it is |
|---|---|
| `function_app/` | Azure Functions app (Python v2 model) — the deployed HTTP tools |
| `foundry/` | AI Foundry agent instructions, prompts, and the OpenAPI spec used to attach the tools ([how to attach them](foundry/HOW_TO_HANG_TOOLS.md)) |
| `pipeline/` | Test harness for the function modules, plus the extract/normalise design note |
| `schemas/` | Canonical transaction + classification JSON Schemas, and the expense taxonomy |
| `templates/` | Report template and the Excel builder (`build_excel.py`) |
| `fixtures/` | Synthetic statement generator + notes on public NZ statement layouts |
| `specs/` | The original assessment specification |

## Deploy

For the current Windows/Azure setup steps—including the Function App key screenshot—see [the Azure deployment guide](docs/AZURE_DEPLOYMENT_GUIDE.md) or its [HTML version](docs/AZURE_DEPLOYMENT_GUIDE.html).

1. Create an **Azure Function App** (Python 3.11+) and a private Azure Blob input container. Akahu Apply API access must be enabled for your organisation.
2. Publish the functions:

   ```bash
   cd function_app
   func azure functionapp publish <your-function-app-name> --python
   ```

   `--python` is not optional: `local.settings.json` is gitignored, so `func` has no
   `FUNCTIONS_WORKER_RUNTIME` to read and bails out with *"Can't determine project
   language from files"*. The flag also implies a remote build, so a local Python
   newer than 3.11 is only a warning.

3. In Azure Portal, open **Function App → Settings → Environment variables → App settings**. Set `AKAHU_APPLY_API_KEY` to your Akahu Apply API key. New Terraform apps start with the placeholder `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY`; replace it before the first assessment. The app also needs `STATEMENTS_STORAGE_CONNECTION_STRING` and `EXTRACT_ALLOWED_BINDERS`. Never put the real API key in `terraform.tfvars`, `.env`, source code, or OpenAPI JSON. Akahu direct PDF upload supports files up to 50 MB each.
4. In **AI Foundry**, create an agent, paste [`foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt`](foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt) into its instructions, and attach the OpenAPI tool from `foundry/openapi-servicing.json`. Step-by-step: [`foundry/HOW_TO_HANG_TOOLS.md`](foundry/HOW_TO_HANG_TOOLS.md).

## Tests

```bash
python3 pipeline/test_compute_summary.py
python3 pipeline/test_extract_normalize.py
python3 pipeline/test_render_report.py
python3 pipeline/test_openapi_spec.py
```

Each `pipeline/test_*.py` is a standalone harness that runs the real modules and asserts exact figures, rather than re-reading the code.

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
