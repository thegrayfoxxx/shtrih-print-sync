[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Candidate,
    [Parameter(Mandatory)][string]$ExpectedVersion,
    [Parameter(Mandatory)][string]$Baseline
)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT' -or $env:GITHUB_ACTIONS -ne 'true' -or
    $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or !$env:RUNNER_TEMP) {
    throw 'The installer test requires a disposable GitHub-hosted Windows runner.'
}

$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{3A901018-B28A-4C92-B32E-A11CF8589181}_is1'
if (Test-Path -LiteralPath $key) {
    throw 'Refusing to run the test over an existing installation.'
}

$Candidate = (Resolve-Path -LiteralPath $Candidate).Path
$Baseline = (Resolve-Path -LiteralPath $Baseline).Path
$id = [guid]::NewGuid().ToString('N')
$root = Join-Path $env:RUNNER_TEMP "Shtrih Upgrade $id"
$install = Join-Path $root 'Programs\Shtrih Print Sync'
$logs = Join-Path $env:RUNNER_TEMP 'shtrih-upgrade-logs'
$env:LOCALAPPDATA = Join-Path $root 'AppData'
$env:QT_QPA_PLATFORM = 'offscreen'
$data = Join-Path $env:LOCALAPPDATA 'shtrih-print-sync'
New-Item -ItemType Directory -Path $data, $logs | Out-Null
$settings = Join-Path $data 'update-settings.json'
Set-Content -LiteralPath $settings -Value '{"background":false}' -Encoding ascii
$settingsHash = (Get-FileHash -LiteralPath $settings).Hash
$env:SHTRIH_TEST_JOURNAL = Join-Path $data 'history.sqlite3'
$exe = Join-Path $install 'ShtrihPrintSync.exe'
$installArgs = @("/DIR=`"$install`"", '/CURRENTUSER', '/SUPPRESSMSGBOXES', '/NORESTART')
$handoffArgs = $installArgs + @('/SILENT', '/SHTRIHUPDATE=1')

function Wait-Until([string]$Description, [scriptblock]$Condition) {
    $deadline = (Get-Date).AddSeconds(30)
    do {
        $result = & $Condition
        if ($result) { return $result }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    throw "Timed out: $Description."
}

function Assert-Installation([string]$Version) {
    $record = Get-ItemProperty -LiteralPath $key
    if ($record.DisplayVersion -ne $Version -or
        $record.InstallLocation.TrimEnd('\') -ne $install -or
        !(Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "Expected installed version $Version in '$install'."
    }
}

function Start-Setup([string]$Path, [string[]]$Arguments, [string]$Name) {
    $log = Join-Path $logs "$Name.log"
    Start-Process -FilePath $Path -ArgumentList ($Arguments + "/LOG=`"$log`"") -PassThru
}

function Wait-Setup([Diagnostics.Process]$Process, [bool]$ExpectSuccess) {
    if (!$Process.WaitForExit(90000)) {
        throw "Setup process $($Process.Id) did not finish."
    }
    if (($Process.ExitCode -eq 0) -ne $ExpectSuccess) {
        throw "Setup process $($Process.Id) exited with $($Process.ExitCode); expected success: $ExpectSuccess."
    }
}

function Get-TestAppProcess {
    Get-CimInstance Win32_Process -Filter "Name='ShtrihPrintSync.exe'" |
        Where-Object { $_.ExecutablePath -eq $exe }
}

$baselineSetup = Start-Setup $Baseline ($installArgs + '/VERYSILENT') 'baseline'
Wait-Setup $baselineSetup $true
Assert-Installation '0.2.7'
$baselineHash = (Get-FileHash -LiteralPath $exe).Hash

# A missing PID must reject the handoff without replacing the installed files.
$rejected = Start-Setup $Candidate $handoffArgs 'missing-pid'
Wait-Setup $rejected $false
Assert-Installation '0.2.7'
if ((Get-FileHash -LiteralPath $exe).Hash -ne $baselineHash) {
    throw 'A rejected handoff modified the installed executable.'
}

$app = Start-Process -FilePath $exe -PassThru
try {
    Wait-Until 'baseline journal initialization' {
        Test-Path -LiteralPath $env:SHTRIH_TEST_JOURNAL -PathType Leaf
    } | Out-Null
    $child = Wait-Until 'baseline PyInstaller child process' {
        Get-TestAppProcess |
            Where-Object { $_.ParentProcessId -eq $app.Id } |
            Select-Object -First 1
    }

    @'
import os
import sqlite3
from contextlib import closing

with closing(sqlite3.connect(os.environ["SHTRIH_TEST_JOURNAL"])) as database, database:
    database.execute(
        "INSERT INTO results (completed_at,target,name,action,ok,message) VALUES (?,?,?,?,?,?)",
        ("2026-01-01T00:00:00+00:00", "test", "test", "sync", 1, "upgrade-sentinel"),
    )
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) { throw 'Could not write the baseline journal record.' }

    $upgrade = Start-Setup $Candidate (
        $handoffArgs + "/UPDATEPID=$($child.ProcessId)" + "/UPDATEPARENTPID=$($app.Id)"
    ) 'upgrade'
    $upgradeLog = Join-Path $logs 'upgrade.log'
    Wait-Until 'installer waiting for the baseline application' {
        (Test-Path -LiteralPath $upgradeLog) -and
        (Select-String -LiteralPath $upgradeLog -SimpleMatch 'Update handoff: waiting for process' -Quiet)
    } | Out-Null
    if ($upgrade.HasExited -or $app.HasExited) {
        throw 'The application and installer must both be alive during the handoff.'
    }
    # End only the baseline process tree started by this test, after the installer began waiting.
    taskkill.exe /PID $app.Id /T /F | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Could not stop the baseline process tree.' }

    Wait-Setup $upgrade $true
    Assert-Installation $ExpectedVersion
    if ((Get-FileHash -LiteralPath $exe).Hash -eq $baselineHash) {
        throw 'The installed executable did not change.'
    }
    Wait-Until 'candidate restart' {
        Get-TestAppProcess | Where-Object { $_.ProcessId -ne $app.Id } | Select-Object -First 1
    } | Out-Null

    if ((Get-FileHash -LiteralPath $settings).Hash -ne $settingsHash) {
        throw 'The upgrade modified the saved settings.'
    }
    @'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

with closing(sqlite3.connect(Path(os.environ["SHTRIH_TEST_JOURNAL"]).as_uri() + "?mode=ro", uri=True)) as database:
    assert database.execute("SELECT COUNT(*) FROM results WHERE message = 'upgrade-sentinel'").fetchone() == (1,)
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) { throw 'The upgrade did not preserve the journal record.' }
    Write-Host "Installed upgrade 0.2.7 -> $ExpectedVersion passed."
}
finally {
    if (!$app.HasExited) {
        taskkill.exe /PID $app.Id /T /F | Out-Null
    }
    Get-TestAppProcess | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
}
