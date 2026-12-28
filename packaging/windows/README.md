# Windows installer

`ShtrihPrintSync.iss` is the Inno Setup source for the per-user x64 installer.
It installs only for the current Windows user, creates a Start menu shortcut
and an optional desktop shortcut, and leaves settings, history, diagnostics
and credentials untouched.

The installer installs only `ShtrihPrintSync.exe` and `LICENSE.txt`. It does not
install, replace or modify DrvLP / `AddIn.DrvLP`.

The Release workflow inspects the portable archive for the application theme,
icons, version metadata, Europe/Moscow time zone and the SDK's `_driver_host.ps1`.
It checks upgrades from 0.4.1, 0.5.0, 0.6.0, 0.7.0 and 0.8.0 on separate disposable
Windows runners. See the [upgrade checklist](../../docs/windows-upgrade-check.md).

## Icon

`src\shtrih_print_sync\assets\icon.ico` is the multi-size Windows icon
(16–256 px), based on `icon-small.svg` at 16–24 px and `icon.svg` above
that range. It is used in two places:

- PyInstaller embeds it into `ShtrihPrintSync.exe`, so Explorer, the taskbar,
  Start menu/desktop shortcuts and `UninstallDisplayIcon` all read the same
  mark from the executable;
- Inno Setup's `SetupIconFile` compiles it into the installer and uninstaller.

The ICO is a build input only; it is not copied into `{app}` as an extra file.
The icon path in `ShtrihPrintSync.iss` is relative to the script, so it works
from the repository root, from `packaging\windows`, and in GitHub Actions
regardless of `/DPortableExe`.

## Prerequisites

Build the portable executable first, from the repository root:

```powershell
uv sync --locked
$icon = (Resolve-Path 'src/shtrih_print_sync/assets/icon.ico').Path
uv run --isolated --locked --no-dev --group build python packaging/windows/notices.py
if ($LASTEXITCODE -ne 0) { throw 'Cannot collect license notices.' }
$notices = (Resolve-Path 'build/THIRD-PARTY.txt').Path
uv run --isolated --locked --no-dev --group build pyinstaller --onefile --windowed --name ShtrihPrintSync --icon $icon --copy-metadata shtrih-print-sync --add-data "${notices}:shtrih_print_sync" --collect-data shtrih_print_sync --collect-data shtrih_print_sdk --collect-all tzdata --specpath build --distpath dist/windows src/shtrih_print_sync/__main__.py
```

Requirements for the installer step:

- `dist\windows\ShtrihPrintSync.exe` exists;
- the repository root contains `LICENSE` (it is installed as `LICENSE.txt`);
- `src\shtrih_print_sync\assets\icon.ico` exists and contains the multi-size
  images (16, 20, 24, 32, 40, 48, 64, 128 and 256 px are recommended);
- Inno Setup 6.3 or newer is installed (required for
   `x64compatible`). For the command below, make `ISCC.exe` available on
   `PATH`. CI locates an existing installation or installs Inno Setup.

## Compile

ISCC parameter:

- `/DAppVersion=<X.Y.Z>` — installer/version resource version. Pass the same
  version as the stable tag and `pyproject.toml`.
- `/DPortableExe=<path>` — optional override for the input executable when
  building from a separate output directory.

Working directory: the repository root. Script path is relative to it, and the
script's `OutputDir` is relative to the script location.

```powershell
$version = (uv run --locked python -c "import tomllib; print(tomllib.load(open('pyproject.toml', 'rb'))['project']['version'])").Trim()
ISCC.exe "/DAppVersion=$version" "packaging\windows\ShtrihPrintSync.iss"
if ($LASTEXITCODE -ne 0) { throw "ISCC failed: $LASTEXITCODE" }
```

It is also valid to run from `packaging\windows` with
`ISCC.exe /DAppVersion=<version> ShtrihPrintSync.iss`; the output directory
stays `dist\installer`.

Output:

- `dist\installer\ShtrihPrintSync-Setup.exe` — the exact release asset name.

The portable asset remains `dist\windows\ShtrihPrintSync.exe` and must be
uploaded unchanged as `ShtrihPrintSync.exe`.

## Behavior contract

- `PrivilegesRequired=lowest`; no administrator rights, no elevation prompt.
- The default installation directory is in the current user's profile.
- Stable `AppId={{3A901018-B28A-4C92-B32E-A11CF8589181}`; do not change it.
- `CloseApplications=no` and `RestartApplications=no`; setup never force-closes
  the app. A self-update waits for the app to close and starts the new version
  after installation.
- No `[UninstallDelete]` entry for application data; uninstall removes only
  files installed into `{app}`.
- No `LicenseFile` page; MIT text is installed as `LICENSE.txt`, not used as a
  blocking acceptance step.
- Normal setup is interactive. The app uses `/SILENT` with `/SHTRIHUPDATE=1`
  for self-update so the installation progress remains visible.
- `SetupIconFile` points at `src\shtrih_print_sync\assets\icon.ico`; the
  shortcut `IconFilename`s point at the installed EXE, so the EXE resource and
  installer share one icon. Do not add the ICO to `[Files]`.
- The EXE files are not Authenticode-signed. The release workflow signs the
  self-update manifest after the Windows build and acceptance checks.

See the [Windows upgrade acceptance checklist](../../docs/windows-upgrade-check.md)
for the manual candidate workflow and the checks on installed builds.
