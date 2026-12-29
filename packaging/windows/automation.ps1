#requires -Version 7.0
#requires -RunAsAdministrator
param(
    [Parameter(Mandatory)][ValidateSet('Install','Remove')][string]$Action,
    [PSCredential]$Credential
)

$ErrorActionPreference = 'Stop'
$name = 'ShtrihPrintSyncAutomation'
$destination = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) $name
$exe = Join-Path $destination "$name.exe"
$source = Join-Path $PSScriptRoot "../../dist/automation/$name"

if ($Action -eq 'Remove') {
    $current = Get-CimInstance Win32_Service -Filter "Name='$name'"
    if (!$current -or $current.PathName -ne "`"$exe`"") {
        throw 'No matching automation service installation.'
    }
    Stop-Service -Name $name -ErrorAction Stop
    (Get-Service $name).WaitForStatus('Stopped', [TimeSpan]::FromMinutes(3))
    Remove-Service -Name $name
    Remove-Item -LiteralPath $destination -Recurse -Force
    return
}

if ((Test-Path -LiteralPath $destination) -or (Get-Service $name -ErrorAction SilentlyContinue)) {
    throw 'Existing installation: pause schedules and remove the old service first.'
}
if (!(Test-Path -LiteralPath (Join-Path $source "$name.exe") -PathType Leaf)) {
    throw 'Build the automation service before installation.'
}
if (!$Credential) {
    $Credential = Get-Credential -Message 'Standard cashier account with Log on as a service (COMPUTER\user)'
}
if (!$Credential -or $Credential.UserName -notmatch '^[^\\]+\\[^\\]+$') {
    throw 'Specify a standard Windows account as COMPUTER\user.'
}
$account = [Security.Principal.NTAccount]::new($Credential.UserName)
$sid = $account.Translate([Security.Principal.SecurityIdentifier])
if ($sid.Value -notlike 'S-1-5-21-*' -or $sid.Value -like '*-500') {
    throw 'System and built-in administrator accounts are prohibited.'
}
New-Item -ItemType Directory -Path $destination | Out-Null
try {
    Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $destination -Recurse
    $service = New-Service -Name $name -DisplayName 'Shtrih Print Sync - Automation' `
        -BinaryPathName "`"$exe`"" -Credential $Credential -StartupType Automatic
    Start-Service $name
    $service.WaitForStatus('Running', [TimeSpan]::FromSeconds(60))
} catch {
    if ($service) {
        Stop-Service $name
        Remove-Service -Name $name
    }
    Remove-Item -LiteralPath $destination -Force -Recurse
    throw
}
