#requires -Version 5.1
#requires -RunAsAdministrator
param(
    [Parameter(Mandatory)][ValidateSet('Install','Remove','Start','Stop','Update')][string]$Action,
    [PSCredential]$Credential
)

$ErrorActionPreference = 'Stop'
$name = 'ShtrihPrintSyncAutomation'
$destination = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) $name
$exe = Join-Path $destination "$name.exe"
$source = Join-Path $PSScriptRoot $name
if ($Credential -and !(Test-Path -LiteralPath $source)) {
    $source = Join-Path $PSScriptRoot "../../dist/automation/$name"
}
$backup = "$destination.previous"
$staging = "$destination.new"
$service = $null

function Start-Worker {
    Start-Service $name
    (Get-Service $name).WaitForStatus('Running', [TimeSpan]::FromSeconds(60))
    Start-Sleep -Seconds 4
    if ((Get-Service $name).Status -ne 'Running') { throw 'Worker failed to start.' }
}

function Stop-Worker {
    Stop-Service -Name $name -ErrorAction Stop
    (Get-Service $name).WaitForStatus('Stopped', [TimeSpan]::FromMinutes(3))
}

function Remove-Worker {
    & "$env:SystemRoot\System32\sc.exe" delete $name
    if ($LASTEXITCODE) { throw 'Service removal failed.' }
}

if ($Action -ne 'Install') {
    $current = Get-CimInstance Win32_Service -Filter "Name='$name'"
    if (!$current -or $current.PathName -ne "`"$exe`"") {
        throw 'No matching automation service installation.'
    }
    if ($Action -eq 'Stop') { Stop-Worker; return }
    if ($Action -eq 'Start') { Start-Worker; return }
    if ($Action -eq 'Remove') {
        Stop-Worker
        Remove-Worker
        Remove-Item -LiteralPath $destination -Recurse -Force
        return
    }
    # Recover a power loss between the two directory renames.
    if (Test-Path -LiteralPath $backup) {
        Stop-Worker
        if (Test-Path -LiteralPath $destination) {
            Remove-Item -LiteralPath $destination -Recurse -Force
        }
        Move-Item -LiteralPath $backup -Destination $destination
    }
    if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
    Copy-Item -LiteralPath $source -Destination $staging -Recurse
    if (!(Test-Path -LiteralPath "$staging\$name.exe" -PathType Leaf)) { throw 'Incomplete worker.' }
    $running = $current.State -eq 'Running'
    Stop-Worker
    try {
        Move-Item -LiteralPath $destination -Destination $backup
        Move-Item -LiteralPath $staging -Destination $destination
        if ($running) { Start-Worker }
    } catch {
        if (Test-Path -LiteralPath $backup) {
            Stop-Worker
            if (Test-Path -LiteralPath $destination) {
                Remove-Item -LiteralPath $destination -Recurse -Force
            }
            Move-Item -LiteralPath $backup -Destination $destination
        }
        if ($running) { Start-Worker }
        throw
    }
    Remove-Item -LiteralPath $backup -Recurse -Force
    return
}

if ((Test-Path -LiteralPath $destination) -or (Get-Service $name -ErrorAction SilentlyContinue)) {
    throw 'Existing installation: pause schedules and remove the old service first.'
}
if (!(Test-Path -LiteralPath (Join-Path $source "$name.exe") -PathType Leaf)) {
    throw 'Build the automation service before installation.'
}
$owner = $null
if (!$Credential) {
    $owner = [Security.Principal.SecurityIdentifier]::new($env:SHTRIH_OWNER_SID)
    $login = $owner.Translate([Security.Principal.NTAccount]).Value
    $Credential = Get-Credential -UserName $login -Message 'Windows password for the cashier (not PIN)'
}
if (!$Credential -or $Credential.UserName -notmatch '^[^\\]+\\[^\\]+$') {
    throw 'Specify a standard Windows account as COMPUTER\user.'
}
$account = [Security.Principal.NTAccount]::new($Credential.UserName)
$sid = $account.Translate([Security.Principal.SecurityIdentifier])
if ($owner -and $sid.Value -ne $owner.Value) { throw 'Wrong cashier account.' }
if ($sid.Value -notlike 'S-1-5-21-*' -or $sid.Value -like '*-500') {
    throw 'System and built-in administrator accounts are prohibited.'
}
New-Item -ItemType Directory -Path $destination | Out-Null
try {
    Get-ChildItem -LiteralPath $source -Force | Copy-Item -Destination $destination -Recurse
    $service = New-Service -Name $name -DisplayName 'Shtrih Print Sync - Automation' `
        -BinaryPathName "`"$exe`"" -Credential $Credential -StartupType Automatic
    & $exe --grant-service-logon $sid.Value
    if ($LASTEXITCODE) { throw 'Cannot grant service logon.' }
    Start-Worker
} catch {
    if ($service) {
        Stop-Service $name
        Remove-Worker
    }
    Remove-Item -LiteralPath $destination -Force -Recurse
    throw
}
