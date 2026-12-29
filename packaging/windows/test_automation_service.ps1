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
        if ($attempt -eq 2) {
            $env:RESTART_AT = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds().ToString()
            Restart-Service $name
        }
        @'
import json, os, sqlite3, time
from datetime import datetime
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
                if state["heartbeat"] and datetime.fromisoformat(state["heartbeat"]).timestamp() * 1000 >= int(os.environ.get("RESTART_AT", 0)):
                    break
    time.sleep(1)
else:
    raise TimeoutError("No heartbeat in the service user's profile")
'@ | uv run --locked python -
        if ($LASTEXITCODE) { throw 'No service heartbeat.' }
    }
    $probe = Join-Path $env:ProgramFiles "VaultProbe-$user"
    uv run --isolated --locked --no-dev --python 3.12 --group build --group service pyinstaller `
        --onedir --exclude-module PySide6 --specpath build/fixture-spec --hidden-import win32timezone `
        --collect-all tzdata --copy-metadata shtrih-print-sync `
        --workpath build/fixture-work --distpath $probe packaging/windows/ci_vault_fixture.py
    if ($LASTEXITCODE) { throw 'Cannot build test credential writer.' }
    $diagnostic = Join-Path $env:RUNNER_TEMP 'vault-probe-stderr.log'
    $result = Start-Process -FilePath "$probe\ci_vault_fixture\ci_vault_fixture.exe" `
        -ArgumentList $created.SID.Value, "`"$env:TEST_AUTOMATION_DB`"" -WorkingDirectory $probe `
        -RedirectStandardError $diagnostic -Credential $credential -LoadUserProfile -Wait -PassThru
    if ($result.ExitCode -ne 0) {
        Get-Content -LiteralPath $diagnostic
        throw "Cannot seed disposable user vault (exit $($result.ExitCode))."
    }
    Restart-Service $name
    @'
import os, sys, time, tomllib
from pathlib import Path
from datetime import UTC, datetime, timedelta
sys.path[:0] = ["tests", "scripts"]
from check_udp import emulator
from test_multisource_e2e import SHOP_PRODUCT, odata_source, write_multisource_config
from shtrih_print_sync.domain.schedule import Schedule
from shtrih_print_sync.infrastructure.storage.automation import AutomationStore, fingerprint
from shtrih_print_sync.infrastructure.storage.files import write_json
from shtrih_print_sync.infrastructure.storage.config import load_settings
from shtrih_print_sync.infrastructure.scales.client import open_scale
from filelock import FileLock

directory = Path(os.environ["TEST_AUTOMATION_DB"]).parent
store = AutomationStore(directory)
with emulator() as port, odata_source([SHOP_PRODUCT], username="shop-user", password="shop-password") as shop:
    path = directory / "fixture.toml"
    write_multisource_config(path, shop=shop, warehouse=shop, emulator_port=port)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    write_json(directory / "settings.json", raw)
    with FileLock(directory / "exchange.lock", timeout=10):
        store.request("ci", Schedule("CI", "changes", scales=("counter",), minutes=1), fingerprint(raw))
        time.sleep(8)
        assert store.read().rules["ci"].phase == "test" and not shop.paths
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        rule = store.read().rules["ci"]
        if rule.phase != "test":
            break
        time.sleep(1)
    assert rule.phase == "ready", (rule.report, store.read().status)
    assert shop.paths
    store.activate("ci", rule.revision, fingerprint(raw), at=datetime.now(UTC) - timedelta(minutes=1))
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if any(d.synced for d in store.devices().values()):
                break
            time.sleep(1)
        else:
            raise RuntimeError(store.read().notices)
        with open_scale(load_settings(path).scales["counter"], "30") as client:
            assert client.read_extended_plu(71).price_minor == 12990
        assert (directory / "history.sqlite3").is_file()
    finally:
        store.disable("ci")
'@ | uv run --locked python -X utf8 -
    if ($LASTEXITCODE) { throw 'Service exchange failed.' }
} finally {
    if ($probe -and (Test-Path -LiteralPath $probe)) { Remove-Item -LiteralPath $probe -Recurse -Force }
    if (Get-Service $name -ErrorAction SilentlyContinue) {
        & "$PSScriptRoot/automation.ps1" -Action Remove
    }
    Remove-LocalUser -SID $created.SID
}
