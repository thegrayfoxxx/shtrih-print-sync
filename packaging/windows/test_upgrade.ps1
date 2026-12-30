[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Candidate,
    [Parameter(Mandatory)][string]$ExpectedVersion,
    [Parameter(Mandatory)][string]$Baseline,
    [Parameter(Mandatory)][string]$BaselineVersion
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

# Synthetic local settings: no real credentials or secrets are written to disk.
$fixtureSettings = Join-Path $data 'settings.json'
# These releases keep the 0.11.0 settings and journal formats. Still install
# and verify the exact baseline executable for each upgrade and rollback.
$fixtureVersion = if ($BaselineVersion -in '0.11.1', '0.11.2', '0.12.0') { '0.11.0' } else { $BaselineVersion }
$fixtureShape = if ($fixtureVersion -in '0.6.0', '0.7.0', '0.8.0', '0.9.0', '0.10.0', '0.11.0') { '0.5.0' } else { $fixtureVersion }
switch ($fixtureShape) {
    '0.4.1' {
        # 0.4.1-era local settings: one legacy source, no credentials in the file.
        $fixtureSettingsJson = @'
{
  "source": {
    "url": "https://example.invalid/erp",
    "username_env": "upgrade_test_source_user",
    "password_env": "upgrade_test_source_password"
  },
  "profiles": {
    "synthetic": {
      "entity": "Catalog_Synthetic",
      "filter": "IsWeighted eq true",
      "plu": "PLU",
      "code": "Code",
      "name": "Description",
      "price": "Price",
      "title": "Synthetic assortment"
    }
  },
  "scales": {
    "synthetic_scale": {
      "name": "Synthetic scale",
      "host": "127.0.0.1",
      "port": 1111,
      "local_port": 0,
      "timeout": 1.0,
      "transport": "udp",
      "password_env": "upgrade_test_scale_password",
      "profile": "synthetic",
      "enabled": true
    }
  },
  "scale_groups": {}
}
'@
        $fixtureSecrets = [ordered]@{
            upgrade_test_source_user = 'synthetic-upgrade-user'
            upgrade_test_source_password = 'synthetic-upgrade-password'
            upgrade_test_scale_password = '2468'
        }
    }
    '0.5.0' {
        # Canonical 0.5.0 local settings: multiple sources and mappings with
        # explicit runtime associations, plus two scales and a scale group.
        $fixtureSettingsJson = @'
{
  "sources": {
    "north": {
      "title": "Synthetic North",
      "url": "https://example.invalid/north",
      "username_env": "upgrade_test_north_user",
      "password_env": "upgrade_test_north_password",
      "timezone": "Europe/Moscow"
    },
    "south": {
      "title": "Synthetic South",
      "url": "https://example.invalid/south",
      "username_env": "upgrade_test_south_user",
      "password_env": "upgrade_test_south_password",
      "timezone": "Asia/Yekaterinburg"
    }
  },
  "mappings": {
    "north_catalog": {
      "source": "north",
      "title": "North catalog map",
      "entity": "Catalog_NorthSynthetic",
      "plu": "PLU",
      "code": "Code",
      "name": "Description",
      "price": "Price"
    },
    "south_priced": {
      "source": "south",
      "title": "South priced map",
      "entity": "Catalog_SouthSynthetic",
      "plu": "PLU",
      "code": "Code",
      "name": "Description",
      "product_key": "Ref_Key",
      "prices": {
        "entity": "InformationRegister_PricesSynthetic",
        "product_key": "Nomenclature_Key",
        "value": "Price",
        "period": "Period"
      }
    }
  },
  "profiles": {
    "north_shop": {
      "source": "north",
      "mapping": "north_catalog",
      "filter": "IsWeighted eq true",
      "title": "North assortment",
      "missing_price": "zero",
      "price_kind_title": "North retail price"
    },
    "south_shop": {
      "source": "south",
      "mapping": "south_priced",
      "filter": "IsFolder eq false",
      "title": "South assortment",
      "missing_price": "skip",
      "prices": {
        "filter": "PriceType eq 'Retail'",
        "wrong_unit_price": "skip"
      }
    }
  },
  "scales": {
    "north_scale": {
      "name": "North scale",
      "host": "127.0.0.1",
      "port": 1111,
      "local_port": 0,
      "timeout": 1.0,
      "transport": "udp",
      "password_env": "upgrade_test_north_scale_password",
      "profile": "north_shop",
      "enabled": true
    },
    "south_scale": {
      "name": "South scale",
      "host": "127.0.0.2",
      "port": 1112,
      "local_port": 0,
      "timeout": 1.0,
      "transport": "udp",
      "password_env": "upgrade_test_south_scale_password",
      "profile": "south_shop",
      "enabled": true
    }
  },
  "scale_groups": {
    "synthetic_floor": {
      "name": "Synthetic floor",
      "members": [
        "north_scale",
        "south_scale"
      ]
    }
  }
}
'@
        $fixtureSecrets = [ordered]@{
            upgrade_test_north_user = 'synthetic-north-user'
            upgrade_test_north_password = 'synthetic-north-password'
            upgrade_test_south_user = 'synthetic-south-user'
            upgrade_test_south_password = 'synthetic-south-password'
            upgrade_test_north_scale_password = '1357'
            upgrade_test_south_scale_password = '2468'
        }
    }
    default {
        throw "No synthetic settings fixture is defined for baseline version '$BaselineVersion'."
    }
}
if ($fixtureVersion -in '0.6.0', '0.7.0', '0.8.0', '0.9.0', '0.10.0', '0.11.0') {
    $fixture = $fixtureSettingsJson | ConvertFrom-Json -AsHashtable
    $fixture.mappings.north_catalog.entity = 'Catalog_Номенклатура'
    $fixture.profiles.north_shop.excluded_products = @('00000000-0000-0000-0000-000000000001')
    $fixture.profiles.south_shop.allow_zero_price = $true
    if ($fixtureVersion -in '0.7.0', '0.8.0', '0.9.0', '0.10.0', '0.11.0') {
        $fixture.mappings.north_catalog.description_field = 'LabelText'
        $fixture.mappings.north_catalog.shelf_life_field = 'ShelfDays'
        $fixture.mappings.north_catalog.shelf_life_unit = 'days'
        $fixture.scales.north_scale.upload_shelf_life = $false
    }
        if ($fixtureVersion -in '0.8.0', '0.9.0', '0.10.0', '0.11.0') {
        $fixture.sources.north.Remove('timezone')
    }
    $fixtureSettingsJson = $fixture | ConvertTo-Json -Depth 10
}
[System.IO.File]::WriteAllText(
    $fixtureSettings,
    $fixtureSettingsJson,
    [System.Text.UTF8Encoding]::new($false)
)
$fixtureSettingsHash = (Get-FileHash -LiteralPath $fixtureSettings).Hash
$env:SHTRIH_TEST_DATA = $data
$env:SHTRIH_TEST_FIXTURE = $fixtureVersion
$env:SHTRIH_TEST_SECRETS = $fixtureSecrets | ConvertTo-Json -Compress
$env:SHTRIH_TEST_JOURNAL = Join-Path $data 'history.sqlite3'
$exe = Join-Path $install 'ShtrihPrintSync.exe'
$installArgs = @("/DIR=`"$install`"", '/CURRENTUSER', '/SUPPRESSMSGBOXES', '/NORESTART')
$handoffArgs = $installArgs + @('/SILENT', '/SHTRIHUPDATE=1')
$credentialsSeeded = $false
$app = $null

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

try {
    $credentialsSeeded = $true
    @'
import json
import os
from keyring.backends.Windows import WinVaultKeyring

values = json.loads(os.environ["SHTRIH_TEST_SECRETS"])
vault = WinVaultKeyring()
for ref, value in values.items():
    vault.set_password(f"shtrih-print-sync:{ref}", "local", value)
for ref, value in values.items():
    assert vault.get_password(f"shtrih-print-sync:{ref}", "local") == value
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not save synthetic credential references in Windows Credential Manager.'
    }
    $baselineSetup = Start-Setup $Baseline ($installArgs + '/VERYSILENT') 'baseline'
    Wait-Setup $baselineSetup $true
    Assert-Installation $BaselineVersion
    $baselineHash = (Get-FileHash -LiteralPath $exe).Hash

    # A missing PID must reject the handoff without replacing the installed files.
    $rejected = Start-Setup $Candidate $handoffArgs 'missing-pid'
    Wait-Setup $rejected $false
    Assert-Installation $BaselineVersion
    if ((Get-FileHash -LiteralPath $exe).Hash -ne $baselineHash) {
        throw 'A rejected handoff modified the installed executable.'
    }
    if ((Get-FileHash -LiteralPath $fixtureSettings).Hash -ne $fixtureSettingsHash) {
        throw 'A rejected handoff modified the settings fixture.'
    }

    $app = Start-Process -FilePath $exe -PassThru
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
if os.environ["SHTRIH_TEST_FIXTURE"] == "0.11.0":
    from pathlib import Path
    from shtrih_print_sync.domain.schedule import Schedule
    from shtrih_print_sync.infrastructure.storage.automation import AutomationStore, Rule

    store = AutomationStore(Path(os.environ["SHTRIH_TEST_JOURNAL"]).parent)
    with store.edit() as state:
        spec = Schedule("upgrade-test", "changes", scales=("front",), minutes=23)
        state.rules["sentinel"] = Rule(spec, "synthetic", phase="off")
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) { throw 'Could not write the baseline journal record.' }
    if ((Get-FileHash -LiteralPath $fixtureSettings).Hash -ne $fixtureSettingsHash) {
        throw 'Launching the baseline modified the settings fixture.'
    }

    if ($fixtureVersion -in '0.8.0', '0.9.0', '0.10.0', '0.11.0') {
        # Interrupt only this test's installer, while it waits for the old app.
        $interrupted = Start-Setup $Candidate (
            $handoffArgs + "/UPDATEPID=$($child.ProcessId)" + "/UPDATEPARENTPID=$($app.Id)"
        ) 'interrupted'
        $waitLog = Join-Path $logs 'interrupted.log'
        Wait-Until 'interruptible handoff' {
            (Test-Path -LiteralPath $waitLog) -and
            (Select-String -LiteralPath $waitLog -SimpleMatch 'Update handoff: waiting for process' -Quiet)
        } | Out-Null
        if ($interrupted.HasExited -or $app.HasExited) { throw 'Unexpected early exit.' }
        taskkill.exe /PID $interrupted.Id /T /F | Out-Null
        if ($LASTEXITCODE -ne 0 -or !$interrupted.WaitForExit(10000)) {
            throw 'Could not interrupt the test handoff.'
        }
        Assert-Installation $BaselineVersion
        if ($app.HasExited -or (Get-FileHash -LiteralPath $exe).Hash -ne $baselineHash) {
            throw 'Interrupted handoff changed the baseline.'
        }
        $backup = Join-Path $root 'backup'
        New-Item -ItemType Directory -Path $backup | Out-Null
        Copy-Item -LiteralPath $settings, $fixtureSettings -Destination $backup
        $env:SHTRIH_BACKUP_DB = Join-Path $backup 'history.sqlite3'
        @'
import os
import sqlite3
from contextlib import closing

with closing(sqlite3.connect(os.environ["SHTRIH_TEST_JOURNAL"])) as src, \
     closing(sqlite3.connect(os.environ["SHTRIH_BACKUP_DB"])) as dst:
    src.backup(dst)
    assert dst.execute("SELECT COUNT(*) FROM results WHERE message='upgrade-sentinel'").fetchone() == (1,)
if os.environ["SHTRIH_TEST_FIXTURE"] == "0.11.0":
    from pathlib import Path
    with closing(sqlite3.connect(Path(os.environ["SHTRIH_TEST_JOURNAL"]).with_name("automation.sqlite3"))) as src, \
         closing(sqlite3.connect(Path(os.environ["SHTRIH_BACKUP_DB"]).with_name("automation.sqlite3"))) as dst:
        src.backup(dst)
'@ | uv run --locked python -
        if ($LASTEXITCODE -ne 0) { throw 'Cannot back up the baseline journal.' }
    }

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
    $restarted = Wait-Until 'candidate PyInstaller child process' {
        $processes = @(Get-TestAppProcess | Where-Object { $_.ProcessId -ne $app.Id })
        $processes | Where-Object { $_.ParentProcessId -in $processes.ProcessId } |
            Select-Object -First 1
    }

    Wait-Until 'candidate journal migration' {
        @'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

with closing(sqlite3.connect(Path(os.environ["SHTRIH_TEST_JOURNAL"]).as_uri() + "?mode=ro", uri=True)) as db:
    print(int("sync_marker" in {row[1] for row in db.execute("PRAGMA table_info(results)")}))
'@ | uv run --locked python - | Where-Object { $_ -eq '1' }
    } | Out-Null
    if ((Get-FileHash -LiteralPath $settings).Hash -ne $settingsHash) {
        throw 'The upgrade modified the saved update settings.'
    }
    if ((Get-FileHash -LiteralPath $fixtureSettings).Hash -ne $fixtureSettingsHash) {
        throw 'The upgrade modified the settings fixture.'
    }
    @'
import json
import os
from pathlib import Path
from shtrih_print_sync.domain.settings import (
    UNF_CATALOG_ENTITY, UNF_DESCRIPTION_FIELD, UNF_SHELF_LIFE_FIELD,
    MissingPrice, MissingSku,
)
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.local import LocalSettings

storage = LocalSettings(Path(os.environ["SHTRIH_TEST_DATA"]))
raw = storage.read()
fixture = os.environ["SHTRIH_TEST_FIXTURE"]
expected_secrets = json.loads(os.environ["SHTRIH_TEST_SECRETS"])
for ref, value in expected_secrets.items():
    assert storage.get_secret(ref) == value

if fixture == "0.4.1":
    assert raw["source"]["username_env"] == "upgrade_test_source_user"
    assert raw["source"]["password_env"] == "upgrade_test_source_password"
    assert raw["scales"]["synthetic_scale"]["password_env"] == "upgrade_test_scale_password"

    settings = parse_settings(raw)
    assert set(settings.sources) == {"default"}
    source = settings.sources["default"]
    assert (source.server, source.publication) == ("https://example.invalid", "erp")
    assert source.username_env == "upgrade_test_source_user"
    assert source.password_env == "upgrade_test_source_password"
    assert source.timezone == "Europe/Moscow"
    assert settings.profiles["synthetic"].entity == "Catalog_Synthetic"
    assert settings.scales["synthetic_scale"].password_env == "upgrade_test_scale_password"
    assert settings.scales["synthetic_scale"].host == "127.0.0.1"

elif fixture in {"0.5.0", "0.6.0", "0.7.0", "0.8.0", "0.9.0", "0.10.0", "0.11.0"}:
    if fixture in {"0.8.0", "0.9.0", "0.10.0", "0.11.0"}:
        assert "timezone" not in raw["sources"]["north"]
    settings = parse_settings(raw)
    assert set(settings.sources) == {"north", "south"}
    north = settings.sources["north"]
    assert (north.server, north.publication) == ("https://example.invalid", "north")
    assert north.title == "Synthetic North"
    assert north.username_env == "upgrade_test_north_user"
    assert north.password_env == "upgrade_test_north_password"
    assert north.timezone == "Europe/Moscow"
    south = settings.sources["south"]
    assert (south.server, south.publication) == ("https://example.invalid", "south")
    assert south.title == "Synthetic South"
    assert south.username_env == "upgrade_test_south_user"
    assert south.password_env == "upgrade_test_south_password"
    assert south.timezone == "Asia/Yekaterinburg"

    north_profile = settings.profiles["north_shop"]
    assert north_profile.source_id == "north"
    assert north_profile.mapping_id == "north_catalog"
    if fixture in {"0.6.0", "0.7.0", "0.8.0", "0.9.0", "0.10.0", "0.11.0"}:
        assert north_profile.entity == UNF_CATALOG_ENTITY
        assert north_profile.excluded_products == ("00000000-0000-0000-0000-000000000001",)
        assert north_profile.missing_sku is MissingSku.STOP
        if fixture in {"0.7.0", "0.8.0", "0.9.0", "0.10.0", "0.11.0"}:
            assert north_profile.description_field == "LabelText"
            assert north_profile.shelf_life_field == "ShelfDays"
            assert north_profile.shelf_life_unit == "days"
            assert north_profile.description_field_required
            assert north_profile.shelf_life_field_required
        else:
            assert north_profile.description_field == UNF_DESCRIPTION_FIELD
            assert north_profile.shelf_life_field == UNF_SHELF_LIFE_FIELD
            assert not north_profile.description_field_required
            assert not north_profile.shelf_life_field_required
    else:
        assert north_profile.entity == "Catalog_NorthSynthetic"
    assert north_profile.filter == "IsWeighted eq true"
    assert north_profile.title == "North assortment"
    assert north_profile.price == "Price"
    assert north_profile.price_kind_title == "North retail price"
    assert north_profile.missing_price == MissingPrice.ZERO

    south_profile = settings.profiles["south_shop"]
    assert south_profile.source_id == "south"
    assert south_profile.mapping_id == "south_priced"
    assert south_profile.entity == "Catalog_SouthSynthetic"
    assert south_profile.filter == "IsFolder eq false"
    assert south_profile.title == "South assortment"
    assert south_profile.product_key == "Ref_Key"
    assert south_profile.price is None
    assert south_profile.missing_price == MissingPrice.SKIP
    assert south_profile.allow_zero_price is (fixture in {"0.6.0", "0.7.0", "0.8.0", "0.9.0", "0.10.0", "0.11.0"})
    assert south_profile.prices is not None
    assert (
        south_profile.prices.entity,
        south_profile.prices.product_key,
        south_profile.prices.value,
        south_profile.prices.period,
        south_profile.prices.filter,
        south_profile.prices.skip_wrong_unit,
    ) == (
        "InformationRegister_PricesSynthetic",
        "Nomenclature_Key",
        "Price",
        "Period",
        "PriceType eq 'Retail'",
        True,
    )

    north_scale = settings.scales["north_scale"]
    assert (
        north_scale.profile,
        north_scale.host,
        north_scale.port,
    ) == ("north_shop", "127.0.0.1", 1111)
    assert north_scale.password_env == "upgrade_test_north_scale_password"
    assert north_scale.upload_shelf_life is (fixture not in {"0.7.0", "0.8.0", "0.9.0", "0.10.0", "0.11.0"})
    south_scale = settings.scales["south_scale"]
    assert (
        south_scale.profile,
        south_scale.host,
        south_scale.port,
    ) == ("south_shop", "127.0.0.2", 1112)
    assert south_scale.password_env == "upgrade_test_south_scale_password"
    group = settings.scale_groups["synthetic_floor"]
    assert group.name == "Synthetic floor"
    assert group.members == ("north_scale", "south_scale")
else:
    raise AssertionError(f"Unexpected settings fixture: {fixture}")
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) {
        throw 'The candidate could not resolve the preserved settings, associations, and credential references.'
    }
    @'
import os
import sqlite3
from contextlib import closing
from pathlib import Path

with closing(sqlite3.connect(Path(os.environ["SHTRIH_TEST_JOURNAL"]).as_uri() + "?mode=ro", uri=True)) as database:
    assert database.execute("SELECT sync_marker FROM results WHERE message='upgrade-sentinel'").fetchone() == (0,)
    assert database.execute(
        "SELECT target,name,action,ok,message FROM results WHERE message = 'upgrade-sentinel'"
    ).fetchone() == ("test", "test", "sync", 1, "upgrade-sentinel")
if os.environ["SHTRIH_TEST_FIXTURE"] == "0.11.0":
    from shtrih_print_sync.infrastructure.storage.automation import AutomationStore
    rule = AutomationStore(Path(os.environ["SHTRIH_TEST_JOURNAL"]).parent).read().rules["sentinel"]
    assert (rule.spec.name, rule.spec.minutes, rule.phase) == ("upgrade-test", 23, "off")
'@ | uv run --locked python -
    if ($LASTEXITCODE -ne 0) { throw 'The upgrade did not preserve the journal record.' }
    if (-not (Get-Process -Id $restarted.ProcessId -ErrorAction SilentlyContinue)) {
        throw 'The restarted candidate application exited during the settings checks.'
    }
    Write-Host "Installed upgrade $BaselineVersion -> $ExpectedVersion passed."
    if ($fixtureVersion -in '0.8.0', '0.9.0', '0.10.0', '0.11.0') {
        $parent = Get-TestAppProcess | Where-Object { $_.ProcessId -eq $restarted.ParentProcessId }
        if (!$parent) { throw 'Missing test candidate parent.' }
        taskkill.exe /PID $parent.ProcessId /T /F | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Cannot stop the test candidate.' }
        Wait-Until 'candidate exit' { !(Get-TestAppProcess) } | Out-Null
        Move-Item -LiteralPath $data -Destination (Join-Path $root 'preserved-candidate')
        Copy-Item -LiteralPath $backup -Destination $data -Recurse
        $rollback = Start-Setup $Baseline ($installArgs + '/VERYSILENT') 'rollback'
        Wait-Setup $rollback $true
        Assert-Installation $BaselineVersion
        if ((Get-FileHash -LiteralPath $exe).Hash -ne $baselineHash) {
            throw 'Rollback did not restore the original executable.'
        }
        $app = Start-Process -FilePath $exe -PassThru
        Wait-Until 'restored application' {
            Get-TestAppProcess | Where-Object { $_.ParentProcessId -eq $app.Id }
        } | Out-Null
        @'
import json
import os
import sqlite3
from contextlib import closing
from keyring.backends.Windows import WinVaultKeyring

with closing(sqlite3.connect(os.environ["SHTRIH_TEST_JOURNAL"])) as db:
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert db.execute("SELECT COUNT(*) FROM results WHERE message='upgrade-sentinel'").fetchone() == (1,)
    columns = {row[1] for row in db.execute("PRAGMA table_info(results)")}
    if os.environ["SHTRIH_TEST_FIXTURE"] == "0.8.0":
        assert "sync_marker" not in columns
    else:
        assert os.environ["SHTRIH_TEST_FIXTURE"] in {"0.9.0", "0.10.0", "0.11.0"}
        assert "sync_marker" in columns
        assert db.execute("SELECT sync_marker FROM results WHERE message='upgrade-sentinel'").fetchone() == (0,)
if os.environ["SHTRIH_TEST_FIXTURE"] == "0.11.0":
    from pathlib import Path
    from shtrih_print_sync.infrastructure.storage.automation import AutomationStore
    rule = AutomationStore(Path(os.environ["SHTRIH_TEST_JOURNAL"]).parent).read().rules["sentinel"]
    assert (rule.spec.name, rule.spec.minutes, rule.phase) == ("upgrade-test", 23, "off")
vault = WinVaultKeyring()
for ref, value in json.loads(os.environ["SHTRIH_TEST_SECRETS"]).items():
    assert vault.get_password(f"shtrih-print-sync:{ref}", "local") == value
'@ | uv run --locked python -
        if ($LASTEXITCODE -ne 0 -or $app.HasExited -or
            (Get-FileHash -LiteralPath $settings).Hash -ne $settingsHash -or
            (Get-FileHash -LiteralPath $fixtureSettings).Hash -ne $fixtureSettingsHash) {
            throw 'Rollback verification failed.'
        }
        Write-Host 'Interrupted handoff, retry and rollback on a synthetic copy passed.'
    }
}
finally {
    if ($null -ne $app -and !$app.HasExited) {
        taskkill.exe /PID $app.Id /T /F | Out-Null
    }
    Get-TestAppProcess | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if ($credentialsSeeded) {
        try {
            @'
import json
import os
from keyring.backends.Windows import WinVaultKeyring

vault = WinVaultKeyring()
for ref in json.loads(os.environ["SHTRIH_TEST_SECRETS"]):
    try:
        vault.delete_password(f"shtrih-print-sync:{ref}", "local")
    except Exception:
        pass
'@ | uv run --locked python -
        }
        catch {
            Write-Warning "Could not remove synthetic upgrade credentials: $_"
        }
    }
}
