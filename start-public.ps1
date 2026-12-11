<#
.SYNOPSIS
  Start the public (auth-required) mode of gemini-local-agent-orchestrator with the DPAPI-protected config.

.DESCRIPTION
  Decrypts .private\public-config.dpapi (Windows DPAPI, CurrentUser), sets only the MCP_* variables
  in THIS process environment, runs public_server.py with the fixed venv Python, and restores the
  original MCP_* environment afterwards (also on Ctrl+C). Secrets are never written to argv or files.

  -CheckConfig  Validate only (public_server.py --check-config). Usable non-interactively; prints no secrets.
  -EnableJobs   Also enable the job tools (MCP_JOBS_ENABLED=1): job_submit / job_get / job_cancel / job_list
                on a copy of the fixed dummy project. Jobs still need local approval with job_admin.py.
                Without this switch MCP_JOBS_ENABLED=0 (read_sample only, as before).
  -WorkspaceRoot <folder>
                Direct-edit mode (MCP_WORKSPACE_ROOT=<folder>, jobs enabled). Adds workspace_list / _read /
                _search, and jobs start WITHOUT local approval in <folder>. The folder must already exist.
                Example: -WorkspaceRoot C:\workspace
                job_submit then also takes:
                  mode          "edit" (default): edits files in <folder> directly (no automatic rollback;
                                a diff against a snapshot is reported, and job_revert undoes a finished
                                edit job on request). "research": consultation / design /
                                investigation without changing files (Claude Code: Read tool only;
                                no snapshot or diff). Slots: 1 edit job + 2 research jobs at a time.
                  continue_from a finished job_id. Same engine: resumes that job's session.
                                Other engine: a new session gets the previous instruction, report and
                                changed files (handoff). A failed resume fails the job (resume_failed).
                  model         letters, digits, - . _ (1-64 chars, starting with a letter or digit).
                  effort        low / medium / high / xhigh / max.
                Defaults: claude edit = claude-opus-5-5 / xhigh, claude research = claude-fable-5-2 / high,
                gpt edit = gpt-6.1-sol / high, gpt research = gpt-6-luna / xhigh (models.json may override
                them). A continuation on the same engine keeps the previous job's model / effort unless they
                are given.
  -EnableGpt    Also allow job_submit engine="gpt" (MCP_GPT_ENABLED=1): GPT via the Codex CLI instead of
                Claude Code (user config ignored). Enables jobs too. Edit jobs run in a workspace-write
                sandbox without network; research jobs (direct-edit mode) run in a read-only sandbox with
                web search, and mode "research" without an engine uses GPT.
                Its sandbox can READ files outside the workspace, so GPT jobs (edit and research) need local
                approval with job_admin.py even in direct-edit mode, unless -GptAutoStart is also given.
  -GptAutoStart With -EnableGpt and -WorkspaceRoot: GPT jobs also start without approval (MCP_GPT_AUTO_START=1).
                Anyone holding a token could then have GPT read files outside the workspace (credentials too).
  -EnableAgy    Also allow job_submit engine="agy" (MCP_AGY_ENABLED=1): Gemini via the Antigravity CLI
                (agy --print, instruction on stdin, JSON result). Enables jobs too. Edit jobs run with
                --mode accept-edits --sandbox; research jobs (direct-edit mode) with --mode plan (no writes).
                continue_from on an agy job resumes it with --conversation <id>.
                Default model: gemini-4-neon / high (models.json may override it).
                The executable is MCP_AGY_PATH (absolute path, taken from your environment if set) or agy on PATH.
                agy jobs (edit and research) need local approval with job_admin.py even in direct-edit mode,
                unless -AgyAutoStart is also given.
  -AgyAutoStart With -EnableAgy and -WorkspaceRoot: agy jobs also start without approval (MCP_AGY_AUTO_START=1).
                The Antigravity CLI may read files outside the workspace, so anyone holding a token could then
                have it read other files your Windows user can read.
  -Notify       Windows toast notifications for jobs (MCP_NOTIFY_ENABLED=1; off by default; needs jobs, e.g.
                -WorkspaceRoot): when a job starts waiting for local approval, and when a job that took 30 s or
                more succeeds, fails or expires (not when it is cancelled or the server stops). A toast shows only
                the state, engine / mode, label, the first 8 characters of the job_id, the reason and the duration -
                never instructions, reports or paths. Shown by notify.ps1 with Windows PowerShell 5.1.
  -LogFile <file>
                Append the server's stderr (access log, job log, startup messages) to <file> in UTF-8
                (MCP_LOG_FILE) instead of the console. Rotated to <file>.1 at startup when larger than 5 MB.
                Used by autostart.ps1 (logs\public-server.log). Ignored with -CheckConfig.
#>
[CmdletBinding()]
param(
    [switch] $CheckConfig,
    [switch] $EnableJobs,
    [string] $WorkspaceRoot = '',
    [switch] $EnableGpt,
    [switch] $GptAutoStart,
    [switch] $EnableAgy,
    [switch] $AgyAutoStart,
    [switch] $Notify,
    [string] $LogFile = ''
)

$ErrorActionPreference = 'Stop'

if ($AgyAutoStart -and -not $EnableAgy) {
    throw '-AgyAutoStart requires -EnableAgy (for example: -WorkspaceRoot C:\workspace -EnableAgy -AgyAutoStart).'
}

$Root = $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$ServerScript = Join-Path $Root 'public_server.py'
$StorePath = Join-Path $Root '.private\public-config.dpapi'
$PublicPort = '8766'
$McpEnvNames = @(
    'MCP_PUBLIC_BASE_URL', 'MCP_PUBLIC_PORT', 'MCP_OAUTH_CLIENT_ID', 'MCP_OAUTH_CLIENT_SECRET_SHA256',
    'MCP_OAUTH_REDIRECT_URIS', 'MCP_OPERATOR_PASSWORD_SCRYPT', 'MCP_JOBS_ENABLED', 'MCP_WORKSPACE_ROOT',
    'MCP_GPT_ENABLED', 'MCP_GPT_AUTO_START', 'MCP_AGY_ENABLED', 'MCP_AGY_AUTO_START', 'MCP_NOTIFY_ENABLED',
    'MCP_LOG_FILE'
)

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

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Python venv not found (.venv\Scripts\python.exe). Create it and install requirements-public.txt first (see README).'
}
if (-not (Test-Path -LiteralPath $StorePath -PathType Leaf)) {
    throw 'No saved config (.private\public-config.dpapi). Run .\setup-public.ps1 first.'
}

$config = Read-ProtectedConfig $StorePath
$jobsFlag = if ($EnableJobs -or $WorkspaceRoot -or $EnableGpt -or $EnableAgy) { '1' } else { '0' }
$gptFlag = if ($EnableGpt) { '1' } else { '0' }
$gptAutoFlag = if ($GptAutoStart) { '1' } else { '0' }
$agyFlag = if ($EnableAgy) { '1' } else { '0' }
$agyAutoFlag = if ($AgyAutoStart) { '1' } else { '0' }
$notifyFlag = if ($Notify) { '1' } else { '0' }
$logPath = ''
if ($LogFile) {
    $logPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogFile)
    if (-not $CheckConfig) { Write-Host "Server log: $logPath" }
}
$values = [ordered]@{
    MCP_PUBLIC_BASE_URL            = $config.base_url
    MCP_PUBLIC_PORT                = $PublicPort
    MCP_OAUTH_CLIENT_ID            = $config.client_id
    MCP_OAUTH_CLIENT_SECRET_SHA256 = $config.client_secret_sha256
    MCP_OAUTH_REDIRECT_URIS        = $config.redirect_uris
    MCP_OPERATOR_PASSWORD_SCRYPT   = $config.password_scrypt
    MCP_JOBS_ENABLED               = $jobsFlag
    MCP_WORKSPACE_ROOT             = $WorkspaceRoot
    MCP_GPT_ENABLED                = $gptFlag
    MCP_GPT_AUTO_START             = $gptAutoFlag
    MCP_AGY_ENABLED                = $agyFlag
    MCP_AGY_AUTO_START             = $agyAutoFlag
    MCP_NOTIFY_ENABLED             = $notifyFlag
    MCP_LOG_FILE                   = $logPath
}
$config = $null

$saved = @{}
foreach ($name in $McpEnvNames) { $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }
$exitCode = 1
try {
    foreach ($name in $values.Keys) {
        [Environment]::SetEnvironmentVariable($name, [string]$values[$name], 'Process')
    }
    $values = $null
    if ($CheckConfig) {
        & $Python $ServerScript --check-config
    } else {
        & $Python $ServerScript
    }
    $exitCode = $LASTEXITCODE
} finally {
    foreach ($name in $McpEnvNames) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
}
exit $exitCode
