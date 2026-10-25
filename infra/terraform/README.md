# Terraform Infrastructure for Kiwi Knowledge Bill OCR

One-click Azure infrastructure deployment for the kiwi-knowledge-bill-ocr servicing assessment system.

## What This Creates

- **Resource Group** (or attaches to existing)
- **Storage Account** with configurable input containers (e.g., `vikas-samples`)
- **Application Insights** for monitoring
- **Linux App Service Plan** (Python 3.11 compatible)
- **Function App** (Python 3.11) with auto-wired settings
- **AI Foundry Hub/Project** (optional, preview feature)
- **Model Deployment** (optional, if Foundry resources created)

Note: The Function App also uses `vikas-reports` and `vikas-batches` containers by default (configurable).

## Prerequisites

1. **Azure CLI** authenticated with sufficient permissions:
   ```bash
   az login
   az account set --subscription "your-subscription-name-or-id"
   ```

2. **Terraform** >= 1.5.0:
   ```bash
   terraform --version
   ```

3. **Azure Functions Core Tools** (for code deployment):
   ```bash
   npm install -g azure-functions-core-tools@4
   # or: brew install azure-functions-core-tools@4
   ```

4. **PowerShell** (for Windows deployment script) or Bash

**Note:** The azurerm provider 4.x requires `subscription_id` to be explicitly set. The `deploy.ps1` script automatically exports `ARM_SUBSCRIPTION_ID` from `az account show` for you. If running Terraform commands manually, ensure `ARM_SUBSCRIPTION_ID` environment variable is set.

## Quick Start

### 1. Configure Variables

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your values
```

Key variables to customize:

- `project_name` - Base name for resources (default: `kiwi-ocr`)
- `unique_suffix` - Leave empty when using `deploy.ps1`; the script keeps the current stack suffix and chooses a different one after destroy or resource-group deletion.
- `location` - Azure region (default: `australiaeast`)
- `environment` - `dev`, `staging`, or `prod`
- `app_service_plan_sku` - Function App plan size (default: `B1`)

### 2. Deploy with the complete wrapper

**Use the wrapper for plan/apply so the Function code and OpenAPI file stay aligned with the infrastructure.** From `infra/terraform` in PowerShell:

```powershell
az login
.\deploy.ps1 -Action init
.\deploy.ps1 -Action validate
.\deploy.ps1 -Action plan
# Review the plan, then:
.\deploy.ps1 -Action apply
```

`apply` creates or updates Azure resources, publishes `function_app/` using the Python remote build, generates the suffix-specific OpenAPI file, verifies the expected HTTP routes, and prints outputs. It requires Azure Functions Core Tools. `unique_suffix` should remain empty; the wrapper preserves the active suffix and creates a different one after its `destroy` action or a portal-side resource-group deletion. The local suffix marker is stored under `.terraform/`, which is ignored by Git.

The remote state backend is disabled by default. See [Remote State Configuration](#remote-state-configuration) before shared or production use.

### 3. Configure AI Foundry Agent

**Manual step** (cannot be automated):

1. Go to [Azure AI Portal](https://ai.azure.com)
2. Create or open your Foundry project
3. Create an agent
4. Add OpenAPI tool:
   - Upload the generated `foundry/openapi-servicing-<suffix>.json` file created by `deploy.ps1 -Action apply`
   - Create PROJECT CONNECTION with Function key as `x-functions-key`
   - Select the connection for the tool (do not paste key into tool)
5. Paste agent instructions from `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt`

See [../../foundry/HOW_TO_HANG_TOOLS.md](../../foundry/HOW_TO_HANG_TOOLS.md) for detailed steps.

## Windows PowerShell Deployment Script

For Windows users, a PowerShell wrapper is provided:

```powershell
.\deploy.ps1 -Action plan
.\deploy.ps1 -Action apply
.\deploy.ps1 -Action destroy
```

`-Action apply` is the complete deployment step: it applies infrastructure, publishes the Python Function App, generates the environment-specific OpenAPI spec, checks that all expected routes are indexed, and prints outputs. It requires Azure Functions Core Tools. The Foundry agent and OpenAPI connection are configured once in the Foundry portal.

See [deploy.ps1](./deploy.ps1) for details.

## Function App Settings

### Platform/Deployment-Managed (6 settings, auto-wired by Terraform)

1. `APPLICATIONINSIGHTS_CONNECTION_STRING` - Application Insights telemetry
2. `AzureWebJobsStorage` - Functions runtime storage
3. `AzureWebJobsFeatureFlags` - Worker indexing flag (required for Python v2 programming model with `@app.route` decorators; without this, all HTTP routes return 404)
4. `FUNCTIONS_WORKER_RUNTIME` - Python runtime
5. `SCM_DO_BUILD_DURING_DEPLOYMENT` and `ENABLE_ORYX_BUILD` - Build Python dependencies remotely during Function App publishing

### Operator-Provided (3 settings)

Storage access is wired by Terraform. Add the Akahu credential as a protected
Function App setting or Key Vault reference:

6. `STATEMENTS_STORAGE_CONNECTION_STRING` - Storage account connection for statements/batches/reports
7. `EXTRACT_ALLOWED_BINDERS` - Comma-separated container names for input (e.g., "vikas-samples")
8. `AKAHU_APPLY_API_KEY` - Replace the `REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY` placeholder in Azure Portal before processing a case. Keep the real value out of Terraform variables and source control.

### Optional Overrides (2 settings, with defaults)

10. `REPORTS_CONTAINER` - Output reports container (default: `vikas-reports`)
11. `BATCHES_CONTAINER` - Canonical batch storage container (default: `vikas-batches`)

### Optional URL Allowlist (1 setting)

12. `EXTRACT_URL_ALLOWED_HOSTS` - SSRF protection (default: `.blob.core.windows.net`)

**Note:** The code reads these exact names from `function_app/akahu_apply.py` and the Blob helpers. Do not rename them without updating the Python code.

## AI Foundry Resources (Preview)

Azure AI Foundry provides a managed environment for building AI agents with tool calling. This Terraform configuration supports TWO deployment shapes:

1. **CLASSIC Hub/Project shape** (MachineLearningServices workspaces) - the original GA path
2. **NEW AIServices shape** (CognitiveServices accounts) - the nextgen portal path (ai.azure.com/nextgen)

Choose ONE path. They are mutually exclusive.

### NEW Microsoft Foundry Shape: AIServices + Project

The NEW shape creates resources visible in the **nextgen portal** (ai.azure.com/nextgen):

- **AIServices account** (`Microsoft.CognitiveServices/accounts` kind=AIServices) with `allowProjectManagement=true`
- **Project** (`Microsoft.CognitiveServices/accounts/projects`) as a child resource
- **Model deployments** (e.g., gpt-4o) under the AIServices account

**API Version:** 2025-06-01 for all resources in this path.

#### Enabling the NEW AIServices Path

Set in `terraform.tfvars`:

```hcl
create_foundry_aiservices = true

# Optional: Configure SKU and model version
foundry_aiservices_sku            = "Standard"      # or "GlobalStandard"
foundry_aiservices_model_version  = "2024-11-20"   # Standard SKU in australiaeast
foundry_aiservices_model_capacity = 10              # TPM in thousands
```

**Important constraints:**
- Region: `australiaeast` (default) supports gpt-4o version 2024-11-20 with Standard SKU
- For gpt-4o version 2024-05-13, use `GlobalStandard` SKU
- The NEW path does NOT require Application Insights (unlike the classic Hub path)
- Can coexist with `create_ai_foundry_resources` (classic path) - use `create_classic_foundry_hub` to control independently

#### What Gets Created

When `create_foundry_aiservices = true`, Terraform creates:

1. **AIServices Account** - Parent resource with system-assigned managed identity
   - Name: `{project_name}-aiservices-{suffix}`
   - Custom subdomain for endpoint access
   - `allowProjectManagement = true` enables project creation

2. **Project** - Child resource linked to the AIServices account
   - Name: `{project_name}-proj-{suffix}`
   - System-assigned managed identity
   - Visible in ai.azure.com/nextgen portal

3. **GPT-4o Deployment** - Model deployment under the AIServices account
   - Name: `gpt-4o`
   - Configurable SKU and version
   - Capacity in TPM (thousands of tokens per minute)

#### Outputs

The new path provides these outputs (use `terraform output`):

- `aiservices_account_id` - Full resource ID
- `aiservices_account_name` - Account name
- `aiservices_account_endpoint` - Endpoint URL (not a secret)
- `aiservices_project_id` - Project resource ID
- `aiservices_project_name` - Project name
- `aiservices_gpt4o_deployment_name` - Deployment name
- `aiservices_portal_url` - Direct link to the project in nextgen portal

**Security:** No keys or connection strings are exposed in outputs. Access via Azure RBAC and managed identities.

#### Migration Notes

The NEW AIServices shape is a different resource type than the classic Hub/Project:

- **Classic:** `Microsoft.MachineLearningServices/workspaces` (kind Hub/Project)
- **NEW:** `Microsoft.CognitiveServices/accounts` (kind AIServices) + child projects

Migrating existing classic resources to the new shape requires recreating them. Plan accordingly.

### CLASSIC AI Foundry Hub/Project Shape

The classic shape creates MachineLearningServices workspace resources (the original GA path).

#### Controlling Classic Hub/Project Creation

When `create_ai_foundry_resources = true`, the classic path is enabled. By default, this creates:
- Key Vault
- Application Insights
- Azure OpenAI Account and Deployment (if `foundry_model_name` is set)
- AI Foundry Hub (MachineLearningServices workspace)
- AI Foundry Project (MachineLearningServices workspace)

Use the `create_classic_foundry_hub` variable to control **only** the Hub and Project:

```hcl
create_ai_foundry_resources = true
create_classic_foundry_hub  = false  # Removes Hub/Project but keeps Key Vault, App Insights, OpenAI
```

This is useful when migrating from the classic Hub/Project shape to the NEW AIServices shape while preserving shared infrastructure (Key Vault, App Insights, Azure OpenAI).

**Options:**
- `create_classic_foundry_hub = null` (default) - Follow `create_ai_foundry_resources`
- `create_classic_foundry_hub = true` - Force Hub/Project creation
- `create_classic_foundry_hub = false` - Remove Hub/Project, keep supporting resources

### What Terraform Creates

When `create_ai_foundry_resources = true`:

```hcl
create_ai_foundry_resources = true
foundry_model_name          = "gpt-4o"
foundry_model_version       = "2024-05-13"
foundry_deployment_name     = "gpt-4o"
foundry_model_capacity      = 10  # TPM in thousands
```

Terraform will create:

1. **Key Vault** - Required by AI Foundry Hub for secrets management
2. **AI Foundry Hub** - Shared workspace infrastructure (ML workspace type: Hub)
3. **AI Foundry Project** - Project workspace linked to the Hub
4. **Azure OpenAI Account** - Cognitive Services account for AI models (if `foundry_model_name` is set)
5. **Model Deployment** - Deploys the specified model (e.g., gpt-4o, gpt-4, gpt-35-turbo)

### What Cannot Be Automated

The following must be configured **manually in the Azure AI Portal** after Terraform completes:

- ❌ **Agent creation** - No API/CLI support
- ❌ **OpenAPI tool attachment** - No API/CLI support  
- ❌ **Agent instructions** - Must be pasted in portal

### Deployment Steps

#### 1. Enable Foundry in terraform.tfvars

```hcl
create_ai_foundry_resources = true

# Optional: Deploy a model (leave empty to skip)
foundry_model_name       = "gpt-4o"              # or "gpt-4", "gpt-35-turbo"
foundry_model_version    = "2024-05-13"          # depends on model
foundry_deployment_name  = "gpt-4o"              # should match model name
foundry_model_capacity   = 10                    # TPM in thousands
```

**Region availability:** Not all regions support AI Foundry. Use `australiaeast`, `eastus2`, or `westeurope`.

#### 2. Apply the full deployment

```powershell
.\deploy.ps1 -Action init
.\deploy.ps1 -Action validate
.\deploy.ps1 -Action plan
# Review the plan, then:
.\deploy.ps1 -Action apply
```

This applies the infrastructure, publishes Function code, generates the environment-specific OpenAPI spec, and checks route indexing. It does **not** create the Foundry agent or attach its OpenAPI tool.

#### 3. Run Post-Configuration Helper (Optional)

The `configure-foundry.ps1` script automates what it can and provides a checklist for portal steps:

```powershell
.\configure-foundry.ps1
```

This script:
- ✅ Updates the OpenAPI spec with your Function App URL
- ✅ Retrieves the Function App key
- ✅ Displays portal configuration checklist
- ❌ Cannot create the agent or attach tools (manual)

#### 5. Manual Portal Configuration

Go to the Azure AI Portal (URL from `terraform output ai_foundry_portal_url`):

**a) Verify Connected Resources**

In your project, check that these are connected:
- Storage Account (auto-connected)
- Key Vault (auto-connected)
- Azure OpenAI (if model was deployed)

**b) Create an Agent**

1. Go to **Agents** → **Create new agent**
2. Name: "Kiwi Bill OCR Assistant" (or similar)
3. Model: Select your deployed model (e.g., `gpt-4o`)

**c) Attach OpenAPI Tool**

1. In agent settings, go to **Tools** → **Add tool** → **OpenAPI**
2. Upload: `foundry/openapi-servicing-<suffix>.json` (generated automatically by `deploy.ps1 -Action apply`)
3. Create **PROJECT CONNECTION**:
   - Name: `kiwi-ocr-function-key`
   - Type: API Key
   - Header: `x-functions-key`
   - Value: (paste Function App key from step 3)
4. **Important:** Select the connection for the tool. Do NOT paste the key into the tool itself.

**d) Paste Agent Instructions**

1. In agent settings, go to **Instructions**
2. Copy the full content from: `foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt`
3. Paste into the Instructions field and save

**e) Test the Agent**

1. Use the **Test** button in the agent interface
2. Try: "Extract and analyze a sample statement from vikas-samples"
3. Verify the agent can call the `assess_with_akahu` tool

### Troubleshooting

**Error: Region not available**

AI Foundry is in preview and not available in all regions. Change `location` in `terraform.tfvars` to:
- `australiaeast` (recommended for NZ)
- `eastus2`
- `westeurope`

**Error: Key Vault name already exists**

Key Vault names are globally unique. Keep `unique_suffix` empty and run `deploy.ps1 -Action plan` again after the previous resource group has been deleted; the wrapper rotates the suffix while preserving it for normal applies.

**Agent cannot call Function App**

1. Verify Function App is running: `az functionapp show -n $FUNC_APP_NAME -g $RG_NAME`
2. Check Function App logs: `func azure functionapp logstream $FUNC_APP_NAME`
3. Verify OpenAPI spec has correct URL: should match `terraform output function_api_base_url`
4. Verify PROJECT CONNECTION is selected in the tool (not pasted key)
5. Test Function App directly:
   ```bash
   curl -H "x-functions-key: YOUR_KEY" \
     "$(terraform output -raw function_api_base_url)/health"
   ```

**Model deployment fails**

- Check model availability in your region: https://learn.microsoft.com/azure/ai-services/openai/concepts/models
- Try a different model: `gpt-35-turbo` is widely available
- Verify quota: You may need to request quota increase for certain models

### Alternative: Create Foundry Resources Manually

If Terraform cannot create Foundry resources (region limitations, quota issues, etc.), set:

```hcl
create_ai_foundry_resources = false
```

Then create Foundry resources manually in the portal and follow the same agent/tool setup steps above.

## Remote State Configuration

**IMPORTANT:** Before production use, configure remote state in `main.tf`:

```hcl
terraform {
  backend "azurerm" {
    resource_group_name  = "terraform-state-rg"
    storage_account_name = "tfstateunique"
    container_name       = "tfstate"
    key                  = "kiwi-knowledge-bill-ocr.tfstate"
    use_azuread_auth     = true
  }
}
```

Create the state storage account:

```bash
# Create resource group for state
az group create --name terraform-state-rg --location australiaeast

# Create storage account (name must be globally unique)
az storage account create \
  --name tfstateunique \
  --resource-group terraform-state-rg \
  --location australiaeast \
  --sku Standard_LRS \
  --allow-blob-public-access false

# Create container
az storage container create \
  --name tfstate \
  --account-name tfstateunique \
  --auth-mode login
```

Grant team members "Storage Blob Data Contributor" role on the storage account.

Re-initialize Terraform:

```bash
terraform init -migrate-state
```

## Outputs

After deployment, view outputs:

```bash
# Non-sensitive outputs
terraform output

# All outputs including sensitive (connection strings, keys)
terraform output -json

# Specific output
terraform output function_api_base_url
terraform output -raw storage_connection_string
```

Key outputs:

- `function_api_base_url` - Use in OpenAPI spec
- `storage_containers` - Container names
- `next_steps` - Human-readable deployment summary
- `openapi_spec_path` - Where to update the Function URL
- `agent_instructions_path` - Foundry agent instructions file

## Cleaning Up

**WARNING:** This destroys all resources. Data in storage will be DELETED.

```powershell
.\deploy.ps1 -Action destroy
```

Use the wrapper destroy action so Terraform receives the current stack suffix. The next plan/apply then creates the stack with a new suffix.

## Validation Commands (No Real Deployment)

Validate the configuration without applying:

```bash
# Format check
terraform fmt -check

# Initialize (local state only)
terraform init -backend=false

# Validate syntax
terraform validate

# Plan (dry run)
terraform plan
```

These commands are safe to run and are included in the CI/test workflow.

## Security Considerations

### Secrets Management

- **Function keys:** Retrieve via Azure CLI, NEVER commit to Git
  ```bash
  func azure functionapp list-functions $FUNC_APP_NAME --show-keys
  ```
- **Connection strings:** Marked `sensitive = true` in outputs
- **State files:** May contain sensitive data - use remote encrypted state
- **tfvars:** Add `terraform.tfvars` to `.gitignore` (already included)

### Network Security

Consider adding (not included in this template):

- Virtual Network integration for Function App
- Private endpoints for Storage
- Network Security Groups
- Azure Firewall rules

### Identity and Access

- Use managed identity for Azure resources where supported
- Apply least-privilege RBAC roles
- Enable Azure AD authentication for Function App (add `auth_settings` block)

## Cost Estimation

Approximate monthly costs (australiaeast, as of 2024):

| Resource | SKU | Est. Cost (AUD/month) |
|----------|-----|------------------------|
| App Service Plan | B1 | ~$18 |
| Function App | Included in plan | $0 |
| Storage Account | Standard LRS | ~$0.50-5 (usage-based) |
| Application Insights | Basic | ~$2.88 (first 5GB free) |
| AI Foundry | Variable | Model-dependent |

**Total baseline:** ~$25-35/month + usage costs

Use [Azure Pricing Calculator](https://azure.microsoft.com/pricing/calculator/) for accurate estimates.

## Troubleshooting

### `terraform init` fails

- Check Azure CLI authentication: `az account show`
- Verify subscription access: `az account list`
- Check Terraform version: `terraform --version`

### A resource name is already taken

- Keep `unique_suffix` empty and run `deploy.ps1 -Action plan` again. The wrapper selects and saves a new suffix when the previous resource group no longer exists.
- If the resource group still exists, inspect the plan before applying; the wrapper intentionally keeps that stack's current names.

### Function deployment fails

- Ensure Functions Core Tools are installed: `func --version`
- Check Function App is running: `az functionapp show -n $FUNC_APP_NAME -g $RG_NAME`
- View logs: `func azure functionapp logstream $FUNC_APP_NAME`

### AI Foundry resources fail to create

- Foundry APIs are in preview and may not be available in all regions
- Check region support: https://learn.microsoft.com/azure/ai-studio/
- Fallback: Set `create_ai_foundry_resources = false` and configure manually

## Support

This Terraform configuration is designed for the [kiwi-knowledge-bill-ocr](../../README.md) project.

For issues:

1. Check [Azure Terraform Provider docs](https://registry.terraform.io/providers/hashicorp/azurerm/latest/docs)
2. Validate configuration: `terraform validate`
3. Review plan output: `terraform plan`
4. Check Azure Portal for resource status

## Files in This Directory

- `main.tf` - Main infrastructure resources
- `variables.tf` - Input variable definitions
- `outputs.tf` - Output values
- `terraform.tfvars.example` - Example configuration (copy to `terraform.tfvars`)
- `terraform.tfvars.foundry-example` - Example Foundry stack configuration
- `README.md` - This file
- `FOUNDRY_SETUP.md` - Detailed Foundry setup technical documentation
- `deploy.ps1` - Windows PowerShell deployment script
- `configure-foundry.ps1` - Post-deployment Foundry configuration helper
- `.terraform/` - Terraform cache (generated, not committed)
- `terraform.tfstate*` - State files (generated, not committed, sensitive)
- `tfplan` - Plan file (generated, not committed)

## Related Documentation

- **[FOUNDRY_SETUP.md](./FOUNDRY_SETUP.md)** - Detailed Foundry technical documentation (issues fixed, architecture, testing)
- [Azure Deployment Guide](../../docs/AZURE_DEPLOYMENT_GUIDE.md) - Manual deployment steps
- [How to Hang Tools](../../foundry/HOW_TO_HANG_TOOLS.md) - Foundry agent setup
- [Project README](../../README.md) - Project overview
- [Azure Functions docs](https://learn.microsoft.com/azure/azure-functions/)
- [Azure AI Foundry docs](https://learn.microsoft.com/azure/ai-studio/)
