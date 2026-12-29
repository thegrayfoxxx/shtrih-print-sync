#requires -Version 7.0
#requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:AUTOMATION_RUNNER -ne 'github-hosted') {
    throw 'Use a disposable GitHub-hosted Windows runner only.'
}
$name = 'ShtrihPrintSyncAutomation'
$user = 'scale' + [guid]::NewGuid().ToString('N').Substring(0,10)
$password = ConvertTo-SecureString ('Aa1!' + [guid]::NewGuid().ToString('N')) -AsPlainText -Force
$credential = [PSCredential]::new("$env:COMPUTERNAME\$user", $password)
$created = New-LocalUser -Name $user -Password $password
try {
    Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $created
    $env:TEST_AUTOMATION_SID = $created.SID.Value
    @'
import os
import win32security as w
sid = w.ConvertStringSidToSid(os.environ["TEST_AUTOMATION_SID"])
policy = w.LsaOpenPolicy(None, w.POLICY_LOOKUP_NAMES | w.POLICY_CREATE_ACCOUNT)
w.LsaAddAccountRights(policy, sid, ("SeServiceLogonRight",))
'@ | uv run --isolated --locked --group service python -
    if ($LASTEXITCODE) { throw 'Cannot prepare test service account.' }
    & "$PSScriptRoot/automation.ps1" -Action Install -Credential $credential
    $cashierProfile = Get-CimInstance Win32_UserProfile -Filter "SID='$($created.SID.Value)'"
    $env:TEST_AUTOMATION_DB = Join-Path $cashierProfile.LocalPath 'AppData\Local\shtrih-print-sync\automation.sqlite3'
    foreach ($attempt in 1,2) {
        if ($attempt -eq 2) { Restart-Service $name }
        @'
import json, os, sqlite3, time
from pathlib import Path
path = Path(os.environ["TEST_AUTOMATION_DB"])
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if path.exists():
        with sqlite3.connect(path) as db:
            row = db.execute("SELECT body FROM records WHERE id='control'").fetchone()
            if row:
                state = json.loads(row[0])
                assert not state["rules"]
                if state["heartbeat"]:
                    break
    time.sleep(1)
else:
    raise TimeoutError("No heartbeat in the service user's profile")
'@ | uv run --locked python -
        if ($LASTEXITCODE) { throw 'No service heartbeat.' }
    }
} finally {
    if (Get-Service $name -ErrorAction SilentlyContinue) {
        & "$PSScriptRoot/automation.ps1" -Action Remove
    }
    Remove-LocalUser -SID $created.SID
}
