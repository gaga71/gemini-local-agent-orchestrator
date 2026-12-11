<#
.SYNOPSIS
  Operator-only setup for the public (auth-required) mode of gemini-local-agent-orchestrator.

.DESCRIPTION
  Full initialization (default):
    - asks for the operator password via public_setup.py (hidden input; only the scrypt hash is kept)
    - generates a client secret (32 random bytes, base64url); only its SHA-256 is stored
    - uses a placeholder redirect URI on the official Google host until the real one is known
    - validates everything with "public_server.py --check-config" BEFORE saving
    - saves the whole config as JSON encrypted with Windows DPAPI (CurrentUser) under .private\
    - shows the client secret ONCE on this interactive terminal

  -SetRedirect <uri>:
    - keeps all existing secrets and replaces only the redirect URI (validated before saving)

  -RotateClientSecret:
    - generates a new client secret and replaces only its SHA-256 (all other fields are kept)
    - shows the new secret ONCE on this interactive terminal; the running server must be restarted

  Must be run in an interactive terminal. Plaintext secrets are never written to files or argv.
#>
[CmdletBinding(DefaultParameterSetName = 'Init')]
param(
    [Parameter(ParameterSetName = 'Redirect', Mandatory = $true)]
    [string] $SetRedirect,

    [Parameter(ParameterSetName = 'Rotate', Mandatory = $true)]
    [switch] $RotateClientSecret,

    [Parameter(ParameterSetName = 'Init')]
    [string] $BaseUrl = '',

    [Parameter(ParameterSetName = 'Init')]
    [string] $ClientId = 'gemini-local-agent-orchestrator'
)

$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$ServerScript = Join-Path $Root 'public_server.py'
$SetupScript = Join-Path $Root 'public_setup.py'
$StorePath = Join-Path $Root '.private\public-config.dpapi'
$PublicPort = '8766'
$McpEnvNames = @(
    'MCP_PUBLIC_BASE_URL', 'MCP_PUBLIC_PORT', 'MCP_OAUTH_CLIENT_ID', 'MCP_OAUTH_CLIENT_SECRET_SHA256',
    'MCP_OAUTH_REDIRECT_URIS', 'MCP_OPERATOR_PASSWORD_SCRYPT'
)

function New-RandomBytes([int] $Count) {
    $bytes = New-Object byte[] $Count
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return , $bytes
}

function ConvertTo-HexString([byte[]] $Data) {
    return -join ($Data | ForEach-Object { $_.ToString('x2') })
}

function Read-ProtectedConfig([string] $Path) {
    try {
        $secure = ConvertTo-SecureString -String ([System.IO.File]::ReadAllText($Path).Trim())
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try { $json = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        $config = $json | ConvertFrom-Json
    } catch {
        throw 'The saved config could not be decrypted or parsed (only the same Windows user on this PC can read it).'
    }
    if ($config.version -ne 1) { throw 'The saved config has an unsupported format.' }
    return $config
}

function Save-ProtectedConfig($Config, [string] $Path) {
    $dir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    # Build the SecureString char by char so the plaintext JSON is never passed as a cmdlet argument.
    $secure = New-Object System.Security.SecureString
    foreach ($ch in ($Config | ConvertTo-Json -Compress).ToCharArray()) { $secure.AppendChar($ch) }
    $encrypted = ConvertFrom-SecureString -SecureString $secure   # default = DPAPI CurrentUser
    $secure.Dispose()
    $tmp = "$Path.tmp-$PID"
    [System.IO.File]::WriteAllText($tmp, $encrypted, [System.Text.Encoding]::ASCII)
    try {
        if (Test-Path -LiteralPath $Path) { [System.IO.File]::Replace($tmp, $Path, [NullString]::Value) }
        else { [System.IO.File]::Move($tmp, $Path) }
    } finally {
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force }
    }
}

function Set-McpEnvironment($Config) {
    $values = [ordered]@{
        MCP_PUBLIC_BASE_URL            = $Config.base_url
        MCP_PUBLIC_PORT                = $PublicPort
        MCP_OAUTH_CLIENT_ID            = $Config.client_id
        MCP_OAUTH_CLIENT_SECRET_SHA256 = $Config.client_secret_sha256
        MCP_OAUTH_REDIRECT_URIS        = $Config.redirect_uris
        MCP_OPERATOR_PASSWORD_SCRYPT   = $Config.password_scrypt
    }
    foreach ($name in $values.Keys) {
        [Environment]::SetEnvironmentVariable($name, [string]$values[$name], 'Process')
    }
}

function Test-ConfigWithServer($Config) {
    # Values go to the child only through this process's environment (never argv); restored afterwards.
    $saved = @{}
    foreach ($name in $McpEnvNames) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
    try {
        Set-McpEnvironment $Config
        & $Python $ServerScript --check-config | Out-Host
        return ($LASTEXITCODE -eq 0)
    } finally {
        foreach ($name in $McpEnvNames) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
    }
}

# --- preconditions ----------------------------------------------------------
if ([Console]::IsInputRedirected -or [Console]::IsOutputRedirected) {
    throw 'setup-public.ps1 must be run in an interactive terminal (stdin/stdout must not be redirected).'
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Python venv not found (.venv\Scripts\python.exe). Create it and install requirements-public.txt first (see README).'
}

# --- replace redirect URI only ----------------------------------------------
if ($PSCmdlet.ParameterSetName -eq 'Redirect') {
    if (-not (Test-Path -LiteralPath $StorePath -PathType Leaf)) {
        throw 'No saved config. Run .\setup-public.ps1 without -SetRedirect first.'
    }
    $config = Read-ProtectedConfig $StorePath
    $config.redirect_uris = $SetRedirect.Trim()
    if (-not (Test-ConfigWithServer $config)) {
        throw 'Validation failed (see the messages above). Nothing was saved.'
    }
    Save-ProtectedConfig $config $StorePath
    Write-Host 'Redirect URI updated. All other secrets were kept.'
    Write-Host 'Restart .\start-public.ps1 (Ctrl+C, then run it again) to apply.'
    return
}

# --- rotate client secret only ----------------------------------------------
if ($PSCmdlet.ParameterSetName -eq 'Rotate') {
    if (-not (Test-Path -LiteralPath $StorePath -PathType Leaf)) {
        throw 'No saved config. Run .\setup-public.ps1 without options first.'
    }
    $config = Read-ProtectedConfig $StorePath
    $secretBytes = New-RandomBytes 32
    $clientSecret = [Convert]::ToBase64String($secretBytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    $sha256 = [System.Security.Cryptography.SHA256]::Create()
    try {
        $config.client_secret_sha256 = ConvertTo-HexString $sha256.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($clientSecret))
    } finally { $sha256.Dispose() }
    if (-not (Test-ConfigWithServer $config)) {
        throw 'Validation failed (see the messages above). Nothing was saved.'
    }
    Save-ProtectedConfig $config $StorePath

    Write-Host ''
    Write-Host 'Client secret rotated. Password, redirect URI and all other settings were kept.'
    Write-Host 'A running server still uses the OLD secret: restart .\start-public.ps1 (Ctrl+C, then run it again).' -ForegroundColor Yellow
    Write-Host ''
    Write-Host '=== SHOWN ONLY ONCE. Do not paste it into chats, tickets, screenshots or logs. ===' -ForegroundColor Yellow
    Write-Host "Client secret  : $clientSecret"
    Write-Host '  -> Enter it on the Gemini side (replace the old value).'
    Write-Host ''
    $null = Read-Host 'Press Enter after storing / entering the client secret (the screen is then cleared)'
    $clientSecret = $null
    Clear-Host
    return
}

# --- full initialization ----------------------------------------------------
if (Test-Path -LiteralPath $StorePath) {
    Write-Host 'A saved config already exists.' -ForegroundColor Yellow
    Write-Host 'Full re-initialization creates a NEW password hash and client secret.'
    Write-Host 'The Gemini registration must then be redone.'
    $answer = Read-Host "Type 'overwrite' to continue"
    if ($answer -cne 'overwrite') {
        Write-Host 'Cancelled. Nothing was changed.'
        return
    }
}

Write-Host 'Step 1/2: choose the operator password (input is hidden, at least 10 characters).'
$passwordHash = [string](& $Python $SetupScript password | Select-Object -Last 1)
if ($LASTEXITCODE -ne 0 -or -not $passwordHash) {
    throw 'Password setup was cancelled or failed. Nothing was saved.'
}

$secretBytes = New-RandomBytes 32
$clientSecret = [Convert]::ToBase64String($secretBytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    $clientSecretSha256 = ConvertTo-HexString $sha256.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($clientSecret))
} finally { $sha256.Dispose() }

$placeholderRedirect = 'https://oauth-redirect.googleusercontent.com/r/unregistered_placeholder_' +
    (ConvertTo-HexString (New-RandomBytes 8))

$config = [pscustomobject][ordered]@{
    version              = 1
    base_url             = $(if ([string]::IsNullOrWhiteSpace($BaseUrl)) { (Read-Host 'Public HTTPS base URL (e.g. https://your-pc.tailnet.ts.net)').Trim().TrimEnd('/') } else { $BaseUrl.Trim().TrimEnd('/') })
    client_id            = $ClientId
    client_secret_sha256 = $clientSecretSha256
    redirect_uris        = $placeholderRedirect
    password_scrypt      = $passwordHash
}

Write-Host 'Step 2/2: validating the configuration with public_server.py --check-config ...'
if (-not (Test-ConfigWithServer $config)) {
    throw 'Validation failed (see the messages above). Nothing was saved.'
}
Save-ProtectedConfig $config $StorePath

Write-Host ''
Write-Host 'Saved (encrypted for the current Windows user): .private\public-config.dpapi'
Write-Host ''
Write-Host '=== SHOWN ONLY ONCE. Do not paste these into chats, tickets, screenshots or logs. ===' -ForegroundColor Yellow
Write-Host "MCP server URL : $($config.base_url)/mcp"
Write-Host "Client ID      : $ClientId"
Write-Host "Client secret  : $clientSecret"
Write-Host '  -> Keep the client secret in your password manager until it is entered on the Gemini side.'
Write-Host ''
Write-Host 'The redirect URI is a placeholder. After the first connection attempt from Gemini, the bridge'
Write-Host 'error page shows the real redirect URI. Then run:  .\setup-public.ps1 -SetRedirect "<that URI>"'
Write-Host ''
$null = Read-Host 'Press Enter after storing the client secret (the screen is then cleared)'
$clientSecret = $null
Clear-Host
