[CmdletBinding()]
param(
    [Parameter(Mandatory)] [guid] $SubscriptionId,
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [Parameter(Mandatory)] [string] $Location,
    [Parameter(Mandatory)] [ValidatePattern('^[a-z](?:(?:[a-z0-9]|-(?!-)){0,30}[a-z0-9])?$')] [string] $AppName,
    [switch] $PrepareOnly,
    [guid] $EntraClientId,
    [guid[]] $EditorObjectId,
    [securestring] $EntraClientSecret,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$')] [string] $ImageTag = (Get-Date -Format 'yyyyMMdd-HHmmss'),
    [switch] $BuildLocally
)

$ErrorActionPreference = 'Stop'
if ($AppName.Length -gt 32 -or $AppName -cmatch '[A-Z]') {
    throw 'AppName must contain only lowercase letters, numbers and single hyphens.'
}
if (-not $PrepareOnly -and (!$EntraClientId -or $EntraClientId -eq [guid]::Empty -or !$EditorObjectId)) {
    throw 'Supply EntraClientId and at least one EditorObjectId, or use PrepareOnly to get the redirect URI first.'
}
if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'Azure CLI is required. Install it and sign in with az login.'
}
if ($BuildLocally -and -not $PrepareOnly -and -not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'BuildLocally requires Docker. Azure Container Registry builds are the default.'
}

function Invoke-Az([string[]] $Arguments) {
    & az @Arguments --subscription $SubscriptionId --only-show-errors
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI failed running az $($Arguments[0..1] -join ' ') (exit $LASTEXITCODE)."
    }
}

Invoke-Az @('account', 'show', '--output', 'none')
if ((Invoke-Az @('group', 'exists', '--name', $ResourceGroup, '--output', 'tsv')) -ne 'true') {
    Invoke-Az @('group', 'create', '--name', $ResourceGroup, '--location', $Location, '--output', 'none')
}

$resources = Invoke-Az @('deployment', 'group', 'create', '--resource-group', $ResourceGroup,
    '--template-file', (Join-Path $PSScriptRoot 'resources.bicep'),
    '--parameters', "appName=$AppName", "location=$Location", '--query', 'properties.outputs', '--output', 'json') |
    ConvertFrom-Json
$baseUrl = "https://$($resources.hostname.value)"
Write-Host "Entra Web redirect URI: $baseUrl/.auth/login/aad/callback"
if ($PrepareOnly) { return }

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$image = "$($resources.registryServer.value)/annotation:${ImageTag}"
if ($BuildLocally) {
    Invoke-Az @('acr', 'login', '--name', $resources.registryName.value)
    & docker build --platform linux/amd64 --tag $image $repoRoot
    if ($LASTEXITCODE -ne 0) { throw 'Docker build failed.' }
    & docker push $image
    if ($LASTEXITCODE -ne 0) { throw 'Docker push failed.' }
} else {
    Invoke-Az @('acr', 'build', '--registry', $resources.registryName.value,
        '--platform', 'linux/amd64', '--file', 'Dockerfile', '--image', "annotation:${ImageTag}", $repoRoot)
}

if (!$EntraClientSecret) {
    $EntraClientSecret = Read-Host 'Entra app client secret value' -AsSecureString
}
if ($EntraClientSecret.Length -eq 0) { throw 'The Entra client secret is required.' }

# Bicep reads these directly from the process. The secret is never a command-line argument.
$parameterValues = @{
    MOVINGOUT_ANNOTATION_LOCATION = $Location
    MOVINGOUT_ANNOTATION_APP = $AppName
    MOVINGOUT_ANNOTATION_IMAGE = $image
    MOVINGOUT_ANNOTATION_REGISTRY = $resources.registryServer.value
    MOVINGOUT_ANNOTATION_PULL_IDENTITY = $resources.pullIdentityId.value
    MOVINGOUT_ANNOTATION_ENVIRONMENT = $resources.environmentId.value
    MOVINGOUT_ANNOTATION_ENTRA_CLIENT_ID = $EntraClientId.ToString()
    MOVINGOUT_ANNOTATION_ENTRA_CLIENT_SECRET = [pscredential]::new('annotation', $EntraClientSecret).GetNetworkCredential().Password
    MOVINGOUT_ANNOTATION_EDITORS = ($EditorObjectId -join ',')
}
$previousValues = @{}
try {
    foreach ($name in $parameterValues.Keys) {
        $previousValues[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $parameterValues[$name], 'Process')
    }
    Invoke-Az @('deployment', 'group', 'create', '--resource-group', $ResourceGroup,
        '--parameters', (Join-Path $PSScriptRoot 'annotation.bicepparam'), '--output', 'none')
} finally {
    foreach ($name in $previousValues.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previousValues[$name], 'Process')
    }
    $parameterValues.Clear()
}

# The app has internal ingress until the auth configuration above succeeds.
$auth = Invoke-Az @('resource', 'show', '--ids', "/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.App/containerApps/$AppName/authConfigs/current",
    '--api-version', '2024-03-01', '--query', 'properties', '--output', 'json') | ConvertFrom-Json
$entra = $auth.identityProviders.azureActiveDirectory
$allowedEditorIds = @($entra.validation.defaultAuthorizationPolicy.allowedPrincipals.identities | Sort-Object -Unique)
$requestedEditorIds = @($EditorObjectId | ForEach-Object { $_.ToString() } | Sort-Object -Unique)
if (-not $auth.platform.enabled -or -not $entra.enabled -or
    $auth.globalValidation.unauthenticatedClientAction -ne 'RedirectToLoginPage' -or
    $entra.registration.clientId -ne $EntraClientId.ToString() -or
    ($allowedEditorIds -join ',') -ne ($requestedEditorIds -join ',')) {
    throw 'Microsoft Entra authentication with the requested editors is not active. The app ingress is still internal.'
}
Invoke-Az @('containerapp', 'ingress', 'enable', '--resource-group', $ResourceGroup, '--name', $AppName,
    '--type', 'external', '--target-port', '8000', '--transport', 'auto', '--allow-insecure', 'false', '--output', 'none')
$fqdn = Invoke-Az @('containerapp', 'show', '--resource-group', $ResourceGroup, '--name', $AppName,
    '--query', 'properties.configuration.ingress.fqdn', '--output', 'tsv')
Write-Host "Annotation: https://$fqdn/?server=1"
