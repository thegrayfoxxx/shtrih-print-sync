$ErrorActionPreference = 'Stop'
uv run --isolated --locked --no-dev --python 3.12 --group build --group service `
    pyinstaller --noconfirm --onedir --name ShtrihPrintSyncAutomation --exclude-module PySide6 `
    --collect-all tzdata --copy-metadata shtrih-print-sync --collect-data shtrih_print_sdk `
    --hidden-import win32timezone --specpath build/automation-spec `
    --workpath build/automation-work --distpath dist/automation `
    packaging/windows/automation_service.py
if ($LASTEXITCODE -ne 0) { throw 'Automation build failed.' }
& 'dist/automation/ShtrihPrintSyncAutomation/ShtrihPrintSyncAutomation.exe' --self-test
if ($LASTEXITCODE -ne 0) { throw 'Automation self-test failed.' }
