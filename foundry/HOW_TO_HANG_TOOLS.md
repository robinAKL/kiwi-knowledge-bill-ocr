# Connect the Akahu servicing flow to AI Foundry

The Agent uses one OpenAPI tool containing three operations: `assess_with_akahu`,
`compute_summary`, and `render_report`. PDFs stay in private Azure Blob storage;
the Agent sends only a container and a case folder. This flow does not use
Document Intelligence or AI Search.

| operationId | Purpose |
|---|---|
| `assess_with_akahu` | Read one Blob case folder and upload PDFs once. Resume with `application_id`, the same `assessment_date`, and `report_id` if returned; omit `binder` and `prefix`. The Function waits 20 seconds before a resumed check, then polls Akahu internally. |
| `compute_summary` | Merge Akahu's confident mappings with Agent review labels and calculate all servicing figures in Python. |
| `render_report` | Create the lender Excel and HTML reports and return short-lived download URLs. |

## 1. Prepare Azure and Akahu

1. Deploy the Function App and create/retain a private input container such as
   `vikas-samples`. `EXTRACT_ALLOWED_BINDERS` must include that container.
2. Upload each assessment's PDFs into a unique folder, for example:

   ```text
   vikas-samples/case-2026-001/anz.pdf
   vikas-samples/case-2026-001/kiwibank.pdf
   ```

3. Enable Akahu Apply API access for the organization and set the Function App
   application setting `AKAHU_APPLY_API_KEY` securely. New Terraform apps use
   the placeholder `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY`; replace it in
   **Function App → Settings → Environment variables → App settings** before
   running an assessment. Never put the real key in Terraform variables, `.env`,
   the OpenAPI file, prompt, Blob path, or chat.
4. Optional settings are `AKAHU_APPLY_BASE_URL`, `AKAHU_POLL_SECONDS` (default
4), and `AKAHU_MAX_WAIT_SECONDS` (default 45 per processing stage). A
`processing` response includes the Akahu application id; resume with that id,
the same assessment date, and `report_id` if present. The Function waits 20
seconds before each resumed status check and does not re-upload PDFs. The Agent
should make no more than 6 resume calls in one turn. Akahu allows PDF uploads up
   to 50 MB each.
5. Publish the Function App code so these routes respond:

   ```text
   POST https://<app>.azurewebsites.net/api/assess_with_akahu
   POST https://<app>.azurewebsites.net/api/compute_summary
   POST https://<app>.azurewebsites.net/api/render_report
   ```

The legacy `/extract_and_normalize` route has been removed from the Function
App. The Akahu route is the only PDF ingestion path.

## 2. Configure the Foundry Agent

1. Open the Foundry project and the `verify-transaction-agent` agent.
2. Under **Tools**, add an **OpenAPI 3.0 specified tool** and provide the
   environment-specific file `foundry/openapi-servicing-hsl1v0.json` for the
   current `kiwi-ocr-func-hsl1v0` deployment. If you deploy another Function
   App, regenerate the environment-specific file from the same schema and set
   `servers[0].url` to that app's `/api` URL.
3. Configure the Function App authentication connection with the
   `x-functions-key` header. Do not use Anonymous auth for a production app.
4. Confirm the tool contains the three operations listed above. Turn off Code
   Interpreter so arithmetic cannot bypass `compute_summary`.
5. Paste `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt` into the
   Agent instructions and save/publish the Agent version.

## 3. Run an assessment

In Foundry chat, send a request like:

```text
Assess the statements in binder vikas-samples, prefix case-2026-001.
assessment_date is 2026-10-25. Return both the Excel workbook and HTML report.
```

The Agent calls `assess_with_akahu`, classifies only its returned unresolved
worklist, sends those labels with `batch_id` to `compute_summary`, then calls
`render_report` with `format: "both"`. The user receives both report links and
the tool's audit counts. Never put account numbers, PDF bytes, or API keys in
the conversation.

## 4. Data and classification contract

The Akahu adapter stores its output in the project's
[`canonical-transaction.schema.json`](../schemas/canonical-transaction.schema.json)
shape. Akahu's specific NZFCC and lending categories are mapped where the signal
is suitable; broad categories and context-dependent rows are sent to the Agent.
The compute function merges the saved Akahu classifications with Agent labels.
Python remains authoritative for exclusions, frequency, monthly equivalents,
income totals, and report figures. Do not treat an Akahu category total or
insight as the project's servicing result.

## 5. Deployment notes

The OpenAPI connection and Agent instructions are configured manually in
Foundry; Terraform does not publish the Agent version. Use the generated
environment-specific OpenAPI file from the deployment workflow when available.
The source OpenAPI file must never contain the Akahu key or Function key.
