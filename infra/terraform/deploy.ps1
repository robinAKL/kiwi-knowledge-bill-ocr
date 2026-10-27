#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Windows PowerShell deployment wrapper for kiwi-knowledge-bill-ocr Terraform infrastructure

.DESCRIPTION
    Automates Terraform init/validate/plan/apply workflow plus Function App code deployment
    and OpenAPI spec generation with environment-specific server URL.

    HARD CONSTRAINTS:
    - Plan/validate only by default
    - DO NOT run -Action apply against production Azure subscriptions
    - Never commits generated OpenAPI files to Git

.PARAMETER Action
    Deployment action to perform:
    - init: Initialize Terraform (local state)
    - validate: Validate Terraform configuration
    - fmt: Format check Terraform files
    - plan: Generate execution plan
    - apply: Apply infrastructure changes, publish Function code, generate OpenAPI, and verify routes (USE WITH CAUTION)
    - deploy-functions: Deploy Function App code
    - generate-openapi: Generate OpenAPI spec with Function URL
    - configure-foundry: Run post-deployment Foundry configuration helper
    - outputs: Show Terraform outputs
    - destroy: Destroy all resources (USE WITH EXTREME CAUTION)
    - all: One-click orchestration - runs init/validate/plan, then the complete apply and deployment pipeline (use -AutoApprove for fully unattended)

.PARAMETER VarFile
    Path to terraform.tfvars file (default: terraform.tfvars)

.PARAMETER AutoApprove
    Skip interactive approval for apply/destroy (USE WITH CAUTION)

.PARAMETER AllowDestroy
    Only meaningful with -Action all. Explicitly permit a plan that deletes/replaces resources.
    Without it, -Action all aborts on any planned destroy (and refuses outright under -AutoApprove).

.EXAMPLE
    .\deploy.ps1 -Action init
    .\deploy.ps1 -Action validate
    .\deploy.ps1 -Action plan
    .\deploy.ps1 -Action apply
    .\deploy.ps1 -Action deploy-functions
    .\deploy.ps1 -Action generate-openapi
    .\deploy.ps1 -Action configure-foundry
    .\deploy.ps1 -Action outputs
    .\deploy.ps1 -Action all
    .\deploy.ps1 -Action all -AutoApprove

.NOTES
    Author: Cursor Agent (Agent Room Task T-19)
    Version: 1.0
    Requires: Terraform >= 1.5.0, Azure CLI, Azure Functions Core Tools
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('init', 'validate', 'fmt', 'plan', 'apply', 'deploy-functions', 'generate-openapi', 'configure-foundry', 'outputs', 'destroy', 'all')]
    [string]$Action,

    [Parameter(Mandatory=$false)]
    [string]$VarFile = "terraform.tfvars",

    [Parameter(Mandatory=$false)]
    [switch]$AutoApprove,

    [Parameter(Mandatory=$false)]
    [switch]$AllowDestroy
)

# Set error action preference
$ErrorActionPreference = "Stop"

# Color output functions
function Write-Info {
    param([string]$Message)
    Write-Host "[INFO] $Message" -ForegroundColor Cyan
}

function Write-Success {
    param([string]$Message)
    Write-Host "[SUCCESS] $Message" -ForegroundColor Green
}

function Write-Warning {
    param([string]$Message)
    Write-Host "[WARN] $Message" -ForegroundColor Yellow
}

function Write-Error-Custom {
    param([string]$Message)
    Write-Host "[ERROR] $Message" -ForegroundColor Red
}

# Check prerequisites
function Test-Prerequisites {
    Write-Info "Checking prerequisites..."

    # Check Terraform
    try {
        $tfVersion = terraform version -json | ConvertFrom-Json
        Write-Success "Terraform $($tfVersion.terraform_version) found"
    }
    catch {
        Write-Error-Custom "Terraform not found. Install from https://www.terraform.io/downloads"
        exit 1
    }

    # Check Azure CLI
    try {
        $azVersion = az version --output json | ConvertFrom-Json
        Write-Success "Azure CLI $($azVersion.'azure-cli') found"
    }
    catch {
        Write-Error-Custom "Azure CLI not found. Install from https://aka.ms/installazurecliwindows"
        exit 1
    }

    # Check Azure CLI authentication
    try {
        $account = az account show --output json | ConvertFrom-Json
        Write-Success "Authenticated to Azure subscription: $($account.name)"
        
        # Export ARM_SUBSCRIPTION_ID for azurerm provider 4.x
        $env:ARM_SUBSCRIPTION_ID = $account.id
        $env:ARM_TENANT_ID = $account.tenantId
        Write-Info "Exported ARM_SUBSCRIPTION_ID=$($account.id)"
        Write-Info "Exported ARM_TENANT_ID=$($account.tenantId)"
    }
    catch {
        Write-Error-Custom "Not authenticated to Azure. Run: az login"
        exit 1
    }

    # Check Functions Core Tools (for deploy-functions and the all-in-one orchestration)
    if ($Action -in @('apply', 'deploy-functions', 'all')) {
        try {
            $funcVersion = func --version
            Write-Success "Azure Functions Core Tools $funcVersion found"
        }
        catch {
            Write-Error-Custom "Azure Functions Core Tools not found. Install: npm install -g azure-functions-core-tools@4"
            exit 1
        }
    }
}

# Terraform init
function Invoke-TerraformInit {
    Write-Info "Initializing Terraform (local state backend)..."
    terraform init -backend=false
    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Terraform init failed"
        exit $LASTEXITCODE
    }
    Write-Success "Terraform initialized"
}

# Terraform validate
function Invoke-TerraformValidate {
    Write-Info "Validating Terraform configuration..."
    terraform validate
    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Terraform validation failed"
        exit $LASTEXITCODE
    }
    Write-Success "Terraform configuration is valid"
}

# Terraform format check
function Invoke-TerraformFmt {
    Write-Info "Checking Terraform formatting..."
    terraform fmt -check -recursive
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Terraform files are not formatted. Run: terraform fmt -recursive"
        exit $LASTEXITCODE
    }
    Write-Success "Terraform files are properly formatted"
}

# Terraform plan
function Invoke-TerraformPlan {
    Write-Info "Generating Terraform execution plan..."

    $deploymentSuffix = Resolve-DeploymentSuffix
    Write-Info "Deployment suffix for this stack: $deploymentSuffix"
    
    $varFileArg = ""
    if (Test-Path $VarFile) {
        $varFileArg = "-var-file=$VarFile"
        Write-Info "Using var file: $VarFile"
    }
    else {
        Write-Warning "Var file not found: $VarFile (using defaults + variables.tf)"
    }

    if ($varFileArg) {
        terraform plan -out=tfplan $varFileArg "-var=unique_suffix=$deploymentSuffix"
    }
    else {
        terraform plan -out=tfplan "-var=unique_suffix=$deploymentSuffix"
    }

    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Terraform plan failed"
        exit $LASTEXITCODE
    }
    Write-Success "Terraform plan generated: tfplan"
    Write-Warning "Review the plan above before running -Action apply"
}

# Keep the current suffix outside Terraform state so a destroy (or a portal-side
# resource-group deletion) can be followed by a guaranteed different suffix.
# The marker lives in .terraform, which is already ignored by Git.
function Get-SuffixMarkerPath {
    $terraformDataDir = Join-Path $PSScriptRoot ".terraform"
    if (-not (Test-Path $terraformDataDir)) {
        New-Item -ItemType Directory -Path $terraformDataDir -Force | Out-Null
    }
    return Join-Path $terraformDataDir "deployment-suffix.json"
}

function Read-SuffixMarker {
    $path = Get-SuffixMarkerPath
    if (-not (Test-Path $path)) {
        return [pscustomobject]@{ current = ""; pending = "" }
    }
    try {
        $marker = Get-Content $path -Raw | ConvertFrom-Json
        return [pscustomobject]@{
            current = [string]$marker.current
            pending = [string]$marker.pending
        }
    }
    catch {
        Write-Error-Custom "Could not read deployment suffix marker: $path"
        exit 1
    }
}

function Write-SuffixMarker {
    param([string]$Current, [string]$Pending)
    $path = Get-SuffixMarkerPath
    $json = [pscustomobject]@{ current = $Current; pending = $Pending } | ConvertTo-Json
    [System.IO.File]::WriteAllText($path, $json, (New-Object System.Text.UTF8Encoding($false)))
}

function New-DeploymentSuffix {
    param([string]$Previous)
    $alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    do {
        $chars = for ($i = 0; $i -lt 6; $i++) {
            [string](Get-Random -InputObject $alphabet.ToCharArray())
        }
        $candidate = $chars -join ""
    } while ($candidate -eq $Previous)
    return $candidate
}

function Test-AzureResourceGroupExists {
    param([string]$Name)
    if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $result = & az group exists --name $Name --output tsv 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Error-Custom "Could not check whether resource group '$Name' exists. Confirm Azure CLI access and try again."
            exit $LASTEXITCODE
        }
        return ([string]$result).Trim().ToLowerInvariant() -eq "true"
    }
    finally {
        $ErrorActionPreference = $prev
    }
}

function Resolve-DeploymentSuffix {
    $marker = Read-SuffixMarker
    if (-not [string]::IsNullOrWhiteSpace($marker.pending)) {
        return $marker.pending
    }

    $stateSuffix = Get-TerraformOutputRaw -Name unique_suffix
    $resourceGroup = Get-TerraformOutputRaw -Name resource_group_name
    $previous = if (-not [string]::IsNullOrWhiteSpace($marker.current)) { $marker.current } else { $stateSuffix }

    # Reuse-existing configurations may point at resources owned outside this
    # deployment. Do not rotate their names automatically.
    if (Test-Path $VarFile) {
        $varContents = Get-Content $VarFile -Raw
        if ($varContents -match '(?m)^\s*use_existing_(backend|resource_group)\s*=\s*true\b') {
            if (-not [string]::IsNullOrWhiteSpace($stateSuffix)) { return $stateSuffix }
            if (-not [string]::IsNullOrWhiteSpace($marker.current)) { return $marker.current }
            if ($varContents -match '(?m)^\s*unique_suffix\s*=\s*"([a-z0-9]{4,8})"') { return $Matches[1] }
            return "foundry"
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($resourceGroup) -and (Test-AzureResourceGroupExists -Name $resourceGroup)) {
        if ([string]::IsNullOrWhiteSpace($previous)) { $previous = $stateSuffix }
        if (-not [string]::IsNullOrWhiteSpace($previous)) {
            Write-SuffixMarker -Current $previous -Pending ""
            return $previous
        }
    }

    $next = New-DeploymentSuffix -Previous $previous
    Write-SuffixMarker -Current $previous -Pending $next
    Write-Info "Resource group is absent; queued a new suffix that differs from the previous deployment."
    return $next
}

function Complete-DeploymentSuffix {
    $marker = Read-SuffixMarker
    $appliedSuffix = Get-TerraformOutputRaw -Name unique_suffix
    if ([string]::IsNullOrWhiteSpace($appliedSuffix)) {
        Write-Error-Custom "Terraform apply succeeded but the unique_suffix output is empty; cannot save the deployment suffix."
        exit 1
    }
    if (-not [string]::IsNullOrWhiteSpace($marker.pending) -and $marker.pending -ne $appliedSuffix) {
        Write-Error-Custom "Applied suffix '$appliedSuffix' differs from queued suffix '$($marker.pending)'. Check the Terraform plan before continuing."
        exit 1
    }
    Write-SuffixMarker -Current $appliedSuffix -Pending ""
}

# Inspect the saved plan for resources that will be deleted or replaced.
# Returns an array of resource addresses whose planned actions include 'delete'
# (a replacement shows both 'delete' and 'create', so this covers replacements too).
function Get-PlanDestroyAddresses {
    if (-not (Test-Path "tfplan")) {
        return @()
    }

    $planJsonRaw = terraform show -json tfplan
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($planJsonRaw)) {
        Write-Error-Custom "Failed to read plan JSON (terraform show -json tfplan)"
        exit 1
    }

    try {
        $plan = $planJsonRaw | ConvertFrom-Json
    }
    catch {
        Write-Error-Custom "Failed to parse plan JSON: $_"
        exit 1
    }

    $addresses = @()
    foreach ($rc in $plan.resource_changes) {
        if ($rc.change.actions -contains 'delete') {
            $addresses += $rc.address
        }
    }
    return ,$addresses
}

# Terraform apply
function Invoke-TerraformApply {
    param([switch]$SkipConfirm)

    Write-Warning "============================================"
    Write-Warning "CAUTION: This will create Azure resources"
    Write-Warning "DO NOT run against production subscriptions"
    Write-Warning "============================================"

    if (-not (Test-Path "tfplan")) {
        Write-Error-Custom "No plan file found. Run -Action plan first"
        exit 1
    }

    # Prevent applying a plan created before suffix resolution (or for a
    # different stack generation).
    $marker = Read-SuffixMarker
    $expectedSuffix = if (-not [string]::IsNullOrWhiteSpace($marker.pending)) { $marker.pending } else { $marker.current }
    if (-not [string]::IsNullOrWhiteSpace($expectedSuffix)) {
        $planJsonRaw = terraform show -json tfplan
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($planJsonRaw)) {
            Write-Error-Custom "Could not inspect tfplan to confirm its deployment suffix. Run -Action plan again."
            exit 1
        }
        try {
            $savedPlan = $planJsonRaw | ConvertFrom-Json
            $plannedSuffix = [string]$savedPlan.planned_values.outputs.unique_suffix.value
        }
        catch {
            Write-Error-Custom "Could not read the deployment suffix from tfplan. Run -Action plan again."
            exit 1
        }
        if ($plannedSuffix -ne $expectedSuffix) {
            Write-Error-Custom "tfplan suffix '$plannedSuffix' does not match the current deployment suffix '$expectedSuffix'. Run -Action plan again before applying."
            exit 1
        }
    }

    if (-not $AutoApprove -and -not $SkipConfirm) {
        $confirm = Read-Host "Type 'yes' to apply the plan"
        if ($confirm -ne 'yes') {
            Write-Info "Apply cancelled"
            exit 0
        }
    }

    Write-Info "Applying Terraform plan..."
    terraform apply tfplan
    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Terraform apply failed"
        exit $LASTEXITCODE
    }

    Write-Success "Infrastructure deployed successfully"
    Complete-DeploymentSuffix

    # An apply is the complete release operation: the Function package and the
    # environment-specific OpenAPI document must match the infrastructure.
    Invoke-DeployFunctions
    Invoke-GenerateOpenAPI
    Invoke-VerifyFunctions
    Show-Outputs
    Write-Info "The Foundry agent and its OpenAPI connection still require the documented portal setup."
}

# Deploy Function App code
function Invoke-DeployFunctions {
    Write-Info "Deploying Function App code..."

    # Get Function App name from Terraform output
    Write-Info "Retrieving Function App name from Terraform..."
    $funcAppName = terraform output -raw function_app_name 2>$null
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($funcAppName)) {
        Write-Error-Custom "Failed to get Function App name. Run -Action apply first"
        exit 1
    }

    Write-Info "Function App name: $funcAppName"

    $resourceGroup = Get-TerraformOutputRaw -Name resource_group_name
    if ([string]::IsNullOrWhiteSpace($resourceGroup)) {
        Write-Error-Custom "Failed to get resource group name. Run -Action apply first"
        exit 1
    }

    # Resolve from this script, not the caller's cwd. local.settings.json is gitignored,
    # so Core Tools cannot infer language - always pass --python.
    $functionAppPath = Join-Path $PSScriptRoot "..\..\function_app"
    if (-not (Test-Path $functionAppPath)) {
        Write-Error-Custom "Function app directory not found: $functionAppPath"
        exit 1
    }
    $functionAppPath = (Resolve-Path $functionAppPath).Path

    # Deploy
    Push-Location $functionAppPath
    try {
        Write-Info "Publishing functions to $funcAppName from $functionAppPath..."
        func azure functionapp publish $funcAppName --python
        if ($LASTEXITCODE -ne 0) {
            Write-Error-Custom "Function deployment failed"
            exit $LASTEXITCODE
        }
        Write-Success "Functions deployed successfully"
    }
    finally {
        Pop-Location
    }

    # func publish rewrites the build-related app settings (it adds BUILD_FLAGS,
    # ENABLE_ORYX_BUILD and XDG_CACHE_HOME). Express build leaves the artifact as
    # a zip in /home/data/SitePackages, which the host mounts only when
    # WEBSITE_RUN_FROM_PACKAGE is set, so re-assert it after every publish.
    Write-Info "Ensuring WEBSITE_RUN_FROM_PACKAGE=1 so the host mounts the built package..."
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & az functionapp config appsettings set --name $funcAppName --resource-group $resourceGroup --settings WEBSITE_RUN_FROM_PACKAGE=1 --output none 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning-Custom "Could not set WEBSITE_RUN_FROM_PACKAGE; routes may return 404 until it is set manually."
        }
    }
    finally {
        $ErrorActionPreference = $prev
    }

    # Restart so the host mounts the package that publish just uploaded. Setting
    # WEBSITE_RUN_FROM_PACKAGE is not enough on its own: when Terraform already
    # set it at create time the value does not change here, nothing recycles the
    # host, and it keeps serving the empty state it started with - every route
    # answers 404 while the artifact sits unread in /home/data/SitePackages.
    Write-Info "Restarting $funcAppName so the host mounts the new package..."
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & az functionapp restart --name $funcAppName --resource-group $resourceGroup --output none 2>$null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning-Custom "Restart failed; routes may return 404 until the app is restarted."
        }
    }
    finally {
        $ErrorActionPreference = $prev
    }

    Write-Info "Required Akahu credential setting: AKAHU_APPLY_API_KEY"
    Write-Info "Azure Portal: Function App '$funcAppName' -> Settings -> Environment variables -> App settings"
    Write-Info "If the value is REPLACE_WITH_YOUR_AKAHU_APPLY_API_KEY, replace it with your Akahu Apply API key and save."
    Write-Info "Do not put the API key in terraform.tfvars, this script, local .env, or the OpenAPI spec."

    Write-Info "The OpenAPI file is generated automatically by -Action apply."
}

# Native terraform writes to stderr; Windows PowerShell 5.1 + $ErrorActionPreference=Stop
# treats that as a terminating NativeCommandError even when the command succeeded.
function Get-TerraformOutputRaw {
    param([string]$Name)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $text = & terraform output -raw $Name 2>$null
        if ($LASTEXITCODE -ne 0) {
            return ""
        }
        return [string]$text
    }
    finally {
        $ErrorActionPreference = $prev
    }
}

# Confirm that the Functions host actually serves the expected routes.
function Invoke-VerifyFunctions {
    $apiBase = Get-TerraformOutputRaw -Name function_api_base_url
    if ([string]::IsNullOrWhiteSpace($apiBase)) {
        Write-Error-Custom "Could not read function_api_base_url output for deployment verification"
        exit 1
    }
    $apiBase = $apiBase.TrimEnd("/")

    # Probe the HTTP routes instead of "az functionapp function list". When the
    # app runs from a package the management API enumerates nothing, so that list
    # is empty even while every route is live. A 401 proves the route is
    # registered (the app is AuthLevel.FUNCTION); 404 means it is not indexed yet.
    # Indexing the Python v2 decorators has been observed to take ~2.5 minutes,
    # so allow for that rather than failing after one minute.
    $expected = @("assess_with_akahu", "compute_summary", "render_report")
    $missing = @()
    for ($attempt = 1; $attempt -le 12; $attempt++) {
        $missing = @()
        foreach ($route in $expected) {
            $status = 0
            try {
                $resp = Invoke-WebRequest -Uri "$apiBase/$route" -Method Post -Body "{}" -ContentType "application/json" -UseBasicParsing -TimeoutSec 60
                $status = [int]$resp.StatusCode
            }
            catch {
                if ($_.Exception.Response) {
                    $status = [int]$_.Exception.Response.StatusCode
                }
            }
            if ($status -eq 0 -or $status -eq 404) {
                $missing += "$route (HTTP $status)"
            }
        }
        if ($missing.Count -eq 0) {
            Write-Success "Function host serves all expected routes: $($expected -join ", ")"
            return
        }
        if ($attempt -lt 12) {
            Write-Info "Waiting for Functions host indexing (attempt $attempt of 12): $($missing -join ", ")"
            Start-Sleep -Seconds 15
        }
    }

    Write-Error-Custom "Function deployment verification failed. Routes still missing: $($missing -join ", "). Check the Function App logs, and that WEBSITE_RUN_FROM_PACKAGE is set so the built package is mounted."
    exit 1
}

# Generate OpenAPI spec with Function URL
function Invoke-GenerateOpenAPI {
    Write-Info "Generating OpenAPI spec with Function URL..."

    # Get API base URL from Terraform output
    $apiBaseUrl = Get-TerraformOutputRaw -Name function_api_base_url
    if ([string]::IsNullOrWhiteSpace($apiBaseUrl)) {
        Write-Error-Custom "Failed to get Function API URL. Run -Action apply first"
        exit 1
    }

    Write-Info "API Base URL: $apiBaseUrl"

    # Read template OpenAPI spec
    $openApiTemplatePath = Join-Path $PSScriptRoot "..\..\foundry\openapi-servicing.json"
    if (-not (Test-Path $openApiTemplatePath)) {
        Write-Error-Custom "OpenAPI template not found: $openApiTemplatePath"
        exit 1
    }
    $openApiTemplatePath = (Resolve-Path $openApiTemplatePath).Path

    # unique_suffix is not a terraform output. Prefer the Function App name tail.
    $funcAppName = Get-TerraformOutputRaw -Name function_app_name
    if ($funcAppName -match '-([a-z0-9]{4,8})$') {
        $suffix = $Matches[1]
    }
    else {
        $suffix = "deployed"
    }

    # Targeted URL replace keeps the rest of the spec intact (ConvertTo-Json would reshape it)
    $openApiText = Get-Content $openApiTemplatePath -Raw
    $openApiText = [regex]::Replace(
        $openApiText,
        '("servers"\s*:\s*\[\s*\{\s*"url"\s*:\s*")[^"]+(")',
        ('${1}' + $apiBaseUrl + '${2}'),
        1
    )

    # Write environment-specific OpenAPI spec (DO NOT commit this).
    # UTF-8 with no BOM: 'Set-Content -Encoding UTF8' adds one on PowerShell 5.1
    # and a leading BOM makes strict JSON parsers reject the spec.
    $outputPath = [System.IO.Path]::GetFullPath(
        [System.IO.Path]::Combine($PSScriptRoot, "..\..\foundry\openapi-servicing-$suffix.json")
    )
    [System.IO.File]::WriteAllText(
        $outputPath,
        $openApiText,
        (New-Object System.Text.UTF8Encoding($false))
    )

    Write-Success "Generated OpenAPI spec: $outputPath"
    Write-Warning "DO NOT commit this file to Git (contains environment-specific URL)"
    Write-Info "Use this file to configure your Foundry agent OpenAPI tool"

    # Display next steps
    Write-Info ""
    Write-Info "Next steps:"
    Write-Info "1. Go to https://ai.azure.com"
    Write-Info "2. Open your Foundry project"
    Write-Info "3. Add OpenAPI tool using: $outputPath"
    Write-Info "4. Create PROJECT CONNECTION with Function key (x-functions-key)"
    Write-Info "5. Paste agent instructions from: foundry/PASTE-THIS-INTO-FOUNDRY-AGENT-INSTRUCTIONS.txt"
}

# Show Terraform outputs
function Show-Outputs {
    Write-Info "Terraform outputs:"
    terraform output
    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Failed to retrieve outputs. Run -Action apply first"
        exit $LASTEXITCODE
    }

    Write-Info ""
    Write-Info "Sensitive Terraform outputs are redacted by Terraform. Retrieve credentials from Azure Portal or Key Vault as needed."
}

# Terraform destroy
function Invoke-TerraformDestroy {
    Write-Warning "============================================"
    Write-Warning "DANGER: This will DESTROY all resources"
    Write-Warning "All data in storage will be DELETED"
    Write-Warning "============================================"

    if (-not $AutoApprove) {
        $confirm = Read-Host "Type 'DELETE' to destroy all resources"
        if ($confirm -ne 'DELETE') {
            Write-Info "Destroy cancelled"
            exit 0
        }
    }

    Write-Info "Destroying infrastructure..."
    
    $varFileArg = ""
    if (Test-Path $VarFile) {
        $varFileArg = "-var-file=$VarFile"
    }
    $currentSuffix = (Read-SuffixMarker).current
    if ([string]::IsNullOrWhiteSpace($currentSuffix)) {
        $currentSuffix = Get-TerraformOutputRaw -Name unique_suffix
    }
    if (-not [string]::IsNullOrWhiteSpace($currentSuffix)) {
        $marker = Read-SuffixMarker
        if ([string]::IsNullOrWhiteSpace($marker.current)) {
            Write-SuffixMarker -Current $currentSuffix -Pending $marker.pending
        }
    }
    $terraformArgs = @()
    if ($AutoApprove) { $terraformArgs += "-auto-approve" }
    if ($varFileArg) { $terraformArgs += $varFileArg }
    if (-not [string]::IsNullOrWhiteSpace($currentSuffix)) { $terraformArgs += "-var=unique_suffix=$currentSuffix" }
    terraform destroy @terraformArgs

    if ($LASTEXITCODE -ne 0) {
        Write-Error-Custom "Terraform destroy failed"
        exit $LASTEXITCODE
    }

    Write-Success "All resources destroyed"
}

# One-click orchestration: run the whole pipeline with confirmation gates
function Invoke-All {
    Write-Info "============================================"
    Write-Info "ONE-CLICK ORCHESTRATION (-Action all)"
    Write-Info "Sequence: init -> validate -> plan -> [confirm] apply -> publish Function -> generate OpenAPI -> verify routes -> outputs"
    if ($AutoApprove) {
        Write-Warning "-AutoApprove is set: apply confirmation is skipped. This WILL create billable Azure resources."
    }
    Write-Info "============================================"

    # 1-3. Always-safe steps (no resources created)
    Invoke-TerraformInit
    Invoke-TerraformValidate
    Invoke-TerraformPlan

    # 4. Destroy guard: the plan must not delete/replace resources unless explicitly allowed.
    $destroyAddresses = Get-PlanDestroyAddresses
    if ($destroyAddresses.Count -gt 0) {
        Write-Error-Custom "This plan will DELETE or REPLACE $($destroyAddresses.Count) resource(s):"
        foreach ($addr in $destroyAddresses) {
            Write-Host "  - $addr" -ForegroundColor Red
        }
        if ($AutoApprove -and -not $AllowDestroy) {
            Write-Error-Custom "Refusing to apply a plan with destroys under -AutoApprove. Re-run with -AllowDestroy to explicitly permit these deletions."
            exit 1
        }
        if (-not $AllowDestroy) {
            $destroyConfirm = Read-Host "These resources will be DESTROYED. Type 'DESTROY' to proceed, anything else to abort"
            if ($destroyConfirm -ne 'DESTROY') {
                Write-Info "Aborted before apply due to planned destroys. No changes were applied."
                return
            }
        }
        else {
            Write-Warning "-AllowDestroy is set: proceeding with the deletions listed above."
        }
    }
    else {
        Write-Success "Destroy check: plan contains 0 resources to delete/replace."
    }

    # 5. Gate: apply and complete application deployment (creates billable resources)
    $doApply = $AutoApprove
    if (-not $AutoApprove) {
        Write-Warning "Target subscription: $env:ARM_SUBSCRIPTION_ID"
        Write-Warning "Review the plan above and confirm it targets the correct subscription."
        $ans = Read-Host "Apply this plan now? This CREATES billable Azure resources. Type 'yes' to apply, anything else to stop"
        $doApply = ($ans -eq 'yes')
    }
    if (-not $doApply) {
        Write-Info "Stopped before apply. No resources were created. Re-run '-Action all' (or '-Action apply') when ready."
        return
    }
    Invoke-TerraformApply -SkipConfirm

    Write-Success "One-click orchestration finished."
    Write-Info "Reminder: the Foundry agent + OpenAPI tool wiring is a manual step in https://ai.azure.com (cannot be automated by Terraform)."
}

# Main execution
Write-Info "Kiwi Knowledge Bill OCR - Terraform Deployment Script"
Write-Info "Action: $Action"
Write-Info ""

Test-Prerequisites

switch ($Action) {
    'init' {
        Invoke-TerraformInit
    }
    'validate' {
        Invoke-TerraformValidate
    }
    'fmt' {
        Invoke-TerraformFmt
    }
    'plan' {
        Invoke-TerraformInit
        Invoke-TerraformValidate
        Invoke-TerraformPlan
    }
    'apply' {
        Invoke-TerraformApply
    }
    'deploy-functions' {
        Invoke-DeployFunctions
    }
    'generate-openapi' {
        Invoke-GenerateOpenAPI
    }
    'configure-foundry' {
        Write-Info "Running Foundry configuration helper..."
        & "$PSScriptRoot\configure-foundry.ps1"
        if ($LASTEXITCODE -ne 0) {
            Write-Error-Custom "Foundry configuration helper failed"
            exit $LASTEXITCODE
        }
    }
    'outputs' {
        Show-Outputs
    }
    'destroy' {
        Invoke-TerraformDestroy
    }
    'all' {
        Invoke-All
    }
}

Write-Success "Action '$Action' completed successfully"
