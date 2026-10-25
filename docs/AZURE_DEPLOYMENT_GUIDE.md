# Azure deployment guide — Akahu Apply

This is the current deployment path for bank statement assessment. PDFs stay in a private Azure Blob Storage case folder. The Function App submits them to Akahu Apply, normalizes the returned data, computes the assessment, and creates Excel and HTML reports. The live flow does not use Azure AI Document Intelligence or AI Search.

## Prerequisites

- Azure CLI, Terraform, Azure Functions Core Tools, and Python 3.11.
- An Azure subscription with permission to create or update the resources in the selected resource group.
- Akahu Apply API access and an API key.
- A private Blob container listed in `EXTRACT_ALLOWED_BINDERS` (the default Terraform example uses `vikas-samples`).

## Deploy or update

1. Copy `infra/terraform/terraform.tfvars.example` to `infra/terraform/terraform.tfvars` and set the subscription, region, resource group, and container values. `terraform.tfvars` is local and gitignored.
2. Sign in and deploy infrastructure:

   ```powershell
   az login
   cd infra/terraform
   .\deploy.ps1 -Action init
   .\deploy.ps1 -Action validate
   .\deploy.ps1 -Action plan
   .\deploy.ps1 -Action apply
   ```

   Review the Terraform plan before applying it. The `apply` action also publishes the Function App code, generates the environment-specific OpenAPI file, verifies the three Function routes, and prints the deployment outputs. Keep `unique_suffix` empty. The script reuses the suffix while the resource group exists and creates a different suffix after `-Action destroy` or when the resource group has been removed in Azure Portal. The suffix marker is stored under `.terraform/` and stays out of Git.

3. Set the Akahu credential in Azure Portal after apply. Open **Function App → Settings → Environment variables → App settings** and set:

   | Name | Value |
   | --- | --- |
   | `AKAHU_APPLY_API_KEY` | `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY` |

   Replace the placeholder with the real Akahu Apply API key, save, then restart the Function App if Azure prompts you. New Terraform-created apps receive the placeholder; Terraform ignores later changes to this setting so it does not overwrite the portal value. The app also needs `STATEMENTS_STORAGE_CONNECTION_STRING` and `EXTRACT_ALLOWED_BINDERS`, which Terraform configures.

4. In the Foundry project, add the generated `foundry/openapi-servicing-<suffix>.json` file as an OpenAPI tool and configure the Function App key as the `x-functions-key` connection value. Paste instructions from `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt`. Keep generated OpenAPI files out of source control. The agent and its tool connection remain a one-time portal setup.

## Upload a case and run an assessment

1. Upload each statement PDF to the configured private Blob container, under a case prefix, for example `case-2026-001/statement.pdf`.
2. In the Foundry agent chat, provide the container name, case prefix, and assessment date, for example:

   ```text
   Assess the bank statements in binder vikas-samples, prefix case-2026-001. Use assessment_date 2026-10-25. Return both the Excel workbook and HTML report.
   ```

3. The agent calls `assess_with_akahu`; the Function returns report links and unresolved classification items. The remaining API operations are `compute_summary` and `render_report` for the follow-up workflow defined in the OpenAPI spec.

## Current Function API

- `POST /api/assess_with_akahu`: reads PDFs from the allowed Blob binder/prefix, waits for Akahu Apply extraction, normalizes account and transaction data, and returns a canonical batch plus unresolved merchant worklist.
- `POST /api/compute_summary`: computes assessment totals from canonical rows and classifications.
- `POST /api/render_report`: creates the Excel workbook and HTML report.

The removed legacy `/api/extract_and_normalize` endpoint is not part of this deployment. Keep the Foundry tool schema and agent instructions aligned with `foundry/openapi-servicing.json` and `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt`.

## Credential and source control rules

- Never put the Akahu API key in `.env`, `terraform.tfvars`, source code, OpenAPI JSON, or chat prompts.
- Keep `.env`, `.env.*`, `local.settings.json`, Terraform state, and Terraform variable files out of GitHub. The repository `.gitignore` excludes them; do not force-add ignored files.
- Terraform state can contain Azure credentials and app settings. Treat it as a secret and use a protected remote backend for shared deployments.
- The Function App deployment ignore file excludes local configuration and development files from the published package.

## Troubleshooting

- **`AKAHU_APPLY_API_KEY is not configured`**: set the key in the Function App's App settings, save, and restart the app.
- **`still contains the setup placeholder`**: replace `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY` with the real key in Azure Portal.
- **No statement files found**: verify the Blob container, prefix, `.pdf` file extension, and `EXTRACT_ALLOWED_BINDERS` value.
- **Function authentication failure from Foundry**: update the OpenAPI connection's `x-functions-key` with the current Function App key.
- **Akahu request failure**: check Akahu Apply access, API key validity, file size (Akahu accepts up to 50 MB per PDF), and Function App logs.
