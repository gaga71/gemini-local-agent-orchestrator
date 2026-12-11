<#
.SYNOPSIS
  Show one Windows toast notification for gemini-local-agent-orchestrator (used by jobs.make_toast_notifier).

.DESCRIPTION
  Windows PowerShell 5.1 only (the WinRT toast API is not available in PowerShell 7 without extra packages).
  Reads exactly one JSON object from stdin:
      {"title": "...", "body": "..."}
  The bridge sends it as ASCII (other characters as \uXXXX escapes), so the console code page does not matter.
  The text is inserted as XML text nodes of a Windows.Data.Xml.Dom.XmlDocument (never parsed as markup), and the
  toast is shown under Windows PowerShell's own AppUserModelID. Titles are cut to 200 and bodies to 500 characters.
  The bridge puts only the job state, engine / mode, label, the first 8 characters of the job_id, the reason code
  and the duration into a notification - never instructions, reports or paths.

  Exit codes: 0 shown, 1 the toast could not be shown, 2 bad input, 3 not Windows PowerShell 5.1.
  Started by the bridge as:
      %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive
          -ExecutionPolicy Bypass -File <bridge folder>\notify.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$AppId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$MaxInputChars = 16384
$MaxTitleChars = 200
$MaxBodyChars = 500

if ($PSVersionTable.PSEdition -ne 'Desktop' -or $PSVersionTable.PSVersion.Major -ne 5) {
    [Console]::Error.WriteLine('notify.ps1: requires Windows PowerShell 5.1 (powershell.exe)')
    exit 3
}

function Get-CleanText([object] $Value, [int] $Limit) {
    # Control characters other than tab / newline are dropped (XML 1.0 cannot carry most of them anyway).
    $text = [string] $Value
    $text = [regex]::Replace($text, '[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]', '')
    if ($text.Length -gt $Limit) { $text = $text.Substring(0, $Limit) }
    return $text
}

try {
    $raw = [Console]::In.ReadToEnd()
    if ($raw.Length -gt $MaxInputChars) { throw 'input too large' }
    $data = $raw | ConvertFrom-Json
    if ($null -eq $data) { throw 'empty input' }
    $title = Get-CleanText $data.title $MaxTitleChars
    $body = Get-CleanText $data.body $MaxBodyChars
    if (-not $title) { throw 'missing title' }
} catch {
    [Console]::Error.WriteLine('notify.ps1: bad input (expected {"title": "...", "body": "..."} on stdin)')
    exit 2
}

try {
    $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $null = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]

    # Fixed template; the title and body are added below as text nodes (escaped by the XML DOM, never parsed).
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text></text><text></text></binding></visual></toast>')
    $nodes = $xml.GetElementsByTagName('text')
    $null = $nodes.Item(0).AppendChild($xml.CreateTextNode($title))
    if ($body) {
        $null = $nodes.Item(1).AppendChild($xml.CreateTextNode($body))
    } else {
        $null = $nodes.Item(1).ParentNode.RemoveChild($nodes.Item(1))
    }

    $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId).Show($toast)
    exit 0
} catch {
    [Console]::Error.WriteLine('notify.ps1: the toast could not be shown (' + $_.Exception.GetType().FullName + ')')
    exit 1
}
