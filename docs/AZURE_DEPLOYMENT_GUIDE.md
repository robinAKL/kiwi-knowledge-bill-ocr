# Install and deploy — Kiwi Knowledge Bill OCR

**Current deployment:** Azure Functions + private Blob Storage + Akahu Apply + Microsoft Foundry. This guide follows the current `deploy.ps1` workflow and the resumable Akahu assessment flow. It does not describe the retired Document Intelligence ingestion route.

The intended flow is:

```text
Private Blob case folder → Azure Function → Akahu Apply → canonical batch
                                             ↓
Foundry classifies unresolved merchants → Function computes totals → Excel + HTML
```

## Before you start

### Required tools

On Windows, install:

- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli-windows) — sign in and select the Azure subscription.
- [Terraform CLI](https://developer.hashicorp.com/terraform/install) — version 1.5 or later.
- [Azure Functions Core Tools v4](https://learn.microsoft.com/azure/azure-functions/functions-run-local) — required to publish the Python Function App. Microsoft documents the Windows npm install as `npm i -g azure-functions-core-tools@4 --unsafe-perm true`.
- PowerShell 7 (`pwsh`) and Git.
- An Azure subscription where your account can create the resources in the Terraform plan.
- Akahu Apply API access and a valid Akahu Apply API key.

Python 3.11 is the Function App runtime. Publishing uses Azure's remote build settings configured by Terraform; installing Python locally is only needed if you also want to run the Python test harnesses.

Open a **new PowerShell window** after installing tools and check:

```powershell
az version
terraform version
func --version
git --version
```

Core Tools must report version 4.x. If `func` resolves to an unexpected installation, run `where.exe func` and remove conflicting Core Tools installs before publishing.

### Two different keys — keep them separate

| Key | Used by | Where it belongs |
| --- | --- | --- |
| `AKAHU_APPLY_API_KEY` | The Function App authenticates to Akahu Apply | Function App → **Settings → Environment variables → App settings** |
| Function App **Host key** (`default`) | Foundry authenticates requests to the Function App | Foundry **Project connection**, HTTP header `x-functions-key` |

They are not interchangeable. Never put either key in Git, the OpenAPI file, `terraform.tfvars`, or a chat prompt.

## 1. Sign in to the right Azure subscription

In PowerShell:

```powershell
az login
az account list --output table
az account set --subscription "<subscription name or ID>"
az account show --query "{subscription:name,id:id,tenant:tenantId}" --output table
```

Before deploying, check the selected subscription and resource group carefully. Terraform creates billable Azure resources. Do not use `-AutoApprove` for a first deployment.

## 2. Prepare the Terraform settings

From the repository root, open the Terraform folder and make a local copy of the example:

```powershell
Set-Location .\infra\terraform
Copy-Item .\terraform.tfvars.example .\terraform.tfvars
notepad .\terraform.tfvars
```

Review at least these settings:

| Setting | Example/default | Guidance |
| --- | --- | --- |
| `project_name` | `kiwi-ocr` | Keep the lowercase project prefix unless you need a separate stack. |
| `unique_suffix` | `""` | Leave empty when using `deploy.ps1`; the script chooses and remembers a suffix for the stack. |
| `location` | `australiaeast` | Choose an Azure region available to your subscription and required services. |
| `storage_containers` | `["vikas-samples"]` | This is the private input container and becomes the Function's binder allow-list. |
| `create_foundry_aiservices` | `true` | Creates the current Foundry AIServices/project shape. |
| `create_classic_foundry_hub` | `false` | Leave off for the current next-generation Foundry path. |

Only uncomment and change other values when you know you need them. The Function App's storage connection, input allow-list, Python runtime settings and Akahu placeholder are configured by Terraform. **Do not add the real Akahu API key to this file.** `terraform.tfvars` is local and gitignored.

## 3. Plan, review, and deploy

Stay in `infra/terraform`. First create and review the plan:

```powershell
.\deploy.ps1 -Action plan
```

The command initializes Terraform, validates the configuration, resolves the stack suffix and writes `tfplan`. Read the plan output. Confirm it targets the intended subscription and resources; stop if it proposes unexpected deletions or replacements.

When the plan is correct, apply it:

```powershell
.\deploy.ps1 -Action apply
```

Type `yes` only after confirming the target and plan. This action applies the saved plan and then:

1. Publishes the Python Function App from `function_app/` using Azure Functions Core Tools and the configured remote build.
2. Generates the environment-specific OpenAPI file `foundry/openapi-servicing-<suffix>.json` with the deployed Function URL.
3. Checks that Azure has indexed the three functions: `assess_with_akahu`, `compute_summary_http`, and `render_report`.
4. Prints deployment outputs and the next Foundry setup steps.

For a guided one-command run, `.\deploy.ps1 -Action all` runs init, validate and plan before asking for approval, then runs the same deployment pipeline. It also stops if the plan would delete or replace resources unless that is explicitly allowed.

> The generated OpenAPI file contains an environment-specific URL. Use that generated file in Foundry; do not upload the repository template `foundry/openapi-servicing.json` and do not commit generated `openapi-servicing-*.json` files.

## 4. Set the Akahu Apply key in Azure Portal

This is a required one-time setup for each Function App. Terraform intentionally creates the placeholder `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY` and ignores later changes to this setting so it will not overwrite the key you enter in Azure.

1. In Azure Portal, open the deployed **Function App**. For the app shown in the screenshot, that is `kiwi-ocr-func-hsl1v0`; for another deployment, use the `function_app_name` printed by Terraform.
2. Open **Settings → Environment variables → App settings**.
3. Find `AKAHU_APPLY_API_KEY`. If it exists, edit that row. If it does not, select **Add** and use the exact name `AKAHU_APPLY_API_KEY`.
4. In **Value**, replace the placeholder with the real key issued for your Akahu Apply account.
5. Select **Apply/Save** in the portal and confirm the change. Wait for the Function App to finish restarting before testing.

![Azure Portal: Function App app settings showing the AKAHU_APPLY_API_KEY setting. The value remains hidden.](assets/azure-function-akahu-api-key.png)

*The supplied screenshot shows where the setting appears. Keep the value hidden; do not select “Show values” while capturing or sharing screenshots.*

The application returns an explicit error if this setting is missing or still contains a placeholder. New Terraform-created Function Apps also receive `STATEMENTS_STORAGE_CONNECTION_STRING` and `EXTRACT_ALLOWED_BINDERS` from Terraform. If you attach the code to an existing Function App, confirm both settings are already present.

## 5. Connect Microsoft Foundry to the Function App

The agent and its OpenAPI connection are portal steps; Terraform cannot create or attach them.

1. Open [Microsoft Foundry](https://ai.azure.com) and open the project created by this deployment (or the existing project you intend to use).
2. Create or open the assessment agent. Use a model deployment available to that project and compatible with OpenAPI tools. Turn **Code Interpreter off**, as required by the agent instructions.
3. Add an **OpenAPI 3.0** tool and upload the generated file from step 3: `foundry/openapi-servicing-<suffix>.json`.
4. Create a **Project connection** for Function App authentication. Use the Function App **Host key named `default`** and configure the header name as `x-functions-key`. Do not use the `_master` key, and do not paste the key into the OpenAPI file.
5. Select that Project connection on the OpenAPI tool.
6. Paste the full contents of `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt` into the agent's Instructions, then save/publish the agent version.
7. Start a **new Foundry chat** after changing the tool or instructions so it uses the current agent version.

To retrieve the Function Host key for the Project connection, either use **Function App → App keys → Host keys → default** in the portal, or run this from PowerShell after substituting the values printed by Terraform:

```powershell
az functionapp keys list `
  --name "<function-app-name>" `
  --resource-group "<resource-group-name>" `
  --query "functionKeys.default" `
  --output tsv
```

This command prints a secret. Paste it only into the Foundry Project connection; do not send it in chat, email, screenshots, or source control. This Function Host key is **different from** `AKAHU_APPLY_API_KEY`.

## 6. Upload a case and run an assessment

1. In the configured private Blob input container (normally `vikas-samples`), create a separate folder for one case, such as `case-2026-001/`.
2. Upload only that case's bank statement PDFs to the folder. The folder must be inside a container listed in `storage_containers` / `EXTRACT_ALLOWED_BINDERS`; do not make the container public.
3. In a **new Foundry chat**, provide the binder, case-specific prefix and actual assessment date. For example, replace the date with the date you want used:

   ```text
   Please assess the statements in binder vikas-samples, case folder case-2026-001. Use assessment_date YYYY-MM-DD. Return both the Excel workbook and HTML report.
   ```

The current flow uses `assess_with_akahu` to submit the case PDFs to Akahu Apply. If Akahu is still processing, the tool returns `status: processing` and an `application_id`. The agent waits 20 seconds and resumes the **same** application, using the same `application_id` and date and `report_id` if returned. It must not upload the PDFs again or start a second application. The agent makes at most six resume calls in one turn; if the report is still processing, ask it to resume later with that same application ID.

When the tool returns `ready_for_classification`, it stores the batch and returns a `batch_id` plus any unresolved merchant worklist. The agent classifies that worklist, calls `compute_summary`, then calls `render_report` with `format: "both"`. The final response contains the Excel and HTML report links.

**The current Akahu path does not use Azure AI Document Intelligence or AI Search.** Do not use the legacy `/api/extract_and_normalize` route; it is not part of the current Function App.

## 7. Confirm deployment and troubleshoot

The `apply` pipeline verifies the routes. You can also check them yourself by
calling each one without a key:

```powershell
$apiBase = terraform output -raw function_api_base_url
foreach ($route in "assess_with_akahu", "compute_summary", "render_report") {
  try { $code = (Invoke-WebRequest "$apiBase/$route" -Method Post -Body "{}" -ContentType "application/json" -UseBasicParsing).StatusCode }
  catch { $code = [int]$_.Exception.Response.StatusCode }
  "$route -> $code"
}
```

`401` is the healthy answer: the route exists and is asking for the key. `404`
means the host has not indexed it yet — wait and repeat, as indexing the Python
v2 decorators can take a couple of minutes.

Do **not** verify with `az functionapp function list`. The app runs from a
mounted package, so that management API enumerates nothing and returns an empty
list even when every route is live.

The function names are `assess_with_akahu`, `compute_summary_http` and
`render_report`; the public HTTP paths are `/api/assess_with_akahu`,
`/api/compute_summary` and `/api/render_report`.

| Message or symptom | What to check |
| --- | --- |
| `AKAHU_APPLY_API_KEY is not configured` | Add the exact app setting in step 4, save it, and wait for the restart. |
| `still contains the setup placeholder` | Replace `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY` with the real Akahu Apply key. |
| Every route returns 404 and `wwwroot` holds only `host.json` | Oryx express build leaves the artifact as a zip in `/home/data/SitePackages`. The host serves it only when `WEBSITE_RUN_FROM_PACKAGE` is `1` **and** the host has been restarted since the upload — the publish alone does not pick it up when the setting was already `1`, because nothing then changes to recycle the host. Check the setting, then `az functionapp restart`; routes answer 401 within about 20 seconds. |
| Deployment verification says an expected function is missing | Check the publish output and wait for host indexing; rerun the function list command. Check App Service logs and confirm Terraform's Python remote-build settings remain enabled. |
| Foundry gets 401/403 | Update the Project connection with the Function App Host `default` key in `x-functions-key`, then make sure the OpenAPI tool is actually using that connection. |
| Foundry gets 404 | Upload the generated OpenAPI file for this deployment, not the template; confirm its server URL ends in `/api` and the functions are indexed. |
| No statement PDFs found | Check the private container, exact case folder prefix, `.pdf` extensions, and `EXTRACT_ALLOWED_BINDERS`. |
| Akahu still reports processing | Wait the returned 20 seconds and resume using the same `application_id`; do not create another application. |

To inspect recent Function App logs:

```powershell
az functionapp log tail --name $functionApp --resource-group $resourceGroup
```

## 8. Updating the Function code later

If only the Python Function code changed and there is already a valid Terraform state and plan, publish it with:

```powershell
Set-Location .\infra\terraform
.\deploy.ps1 -Action deploy-functions
```

If the OpenAPI schema also changed, regenerate it and re-upload the generated file to the Foundry tool:

```powershell
.\deploy.ps1 -Action generate-openapi
```

If only the agent prompt changed, update the agent Instructions and start a new chat; publishing the Function App is not needed.

## Keep credentials and deployment files private

- Never put `AKAHU_APPLY_API_KEY` or the Function Host key in Git, OpenAPI JSON, `terraform.tfvars`, `.env`, or a chat prompt.
- Do not commit `terraform.tfvars`, Terraform state, `tfplan`, local settings, or generated environment-specific OpenAPI files. The repository `.gitignore` excludes these.
- Treat Terraform state as sensitive because it can contain Azure resource credentials and app settings.
- Keep applicant PDFs in private, access-controlled Blob containers. Do not commit statements, exported reports, or applicant data.

## Reference files

- [Terraform deployment wrapper](../infra/terraform/deploy.ps1)
- [Terraform settings example](../infra/terraform/terraform.tfvars.example)
- [Foundry OpenAPI template](../foundry/openapi-servicing.json) — template only; deploy generates the file to upload.
- [Foundry agent instructions](../foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt)
- [Foundry tool setup notes](../foundry/HOW_TO_HANG_TOOLS.md)
- [Azure CLI installation](https://learn.microsoft.com/cli/azure/install-azure-cli-windows)
- [Azure Functions Core Tools](https://learn.microsoft.com/azure/azure-functions/functions-run-local)
- [Terraform installation](https://developer.hashicorp.com/terraform/install)
