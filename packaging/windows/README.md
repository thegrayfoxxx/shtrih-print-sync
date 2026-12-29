# Windows installer

`ShtrihPrintSync.iss` is the Inno Setup source for the per-user x64 installer.
It installs only for the current Windows user, creates a Start menu shortcut
and an optional desktop shortcut, and leaves settings, history, diagnostics
and credentials untouched.

The installer includes `ShtrihPrintSync.exe`, `LICENSE.txt` and the optional
`ShtrihPrintSync-ServiceManager.exe`. Service management requests elevation.
The installer does not
install, replace or modify DrvLP / `AddIn.DrvLP`.

The Release workflow inspects the portable archive for the application theme,
icons, version metadata, Europe/Moscow time zone and the SDK's `_driver_host.ps1`.
It checks upgrades from 0.4.1, 0.5.0, 0.6.0, 0.7.0, 0.8.0, 0.9.0 and 0.10.0 on separate disposable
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
uv run --isolated --locked --no-dev --group build --group service python packaging/windows/notices.py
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
./packaging/windows/build_automation.ps1
ISCC.exe "/DAppVersion=$version" "packaging\windows\ServiceManager.iss"
if ($LASTEXITCODE -ne 0) { throw "Manager build failed: $LASTEXITCODE" }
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

# Пересборка с изменённой библиотекой Qt

Исходный код приложения доступен по тегу версии в этом репозитории.
Для локальной сборки портативной версии нужны Windows x64, PowerShell,
Python 3.12 x64 и uv. Ключ подписи, установщик и DrvLP не требуются.
Работайте в отдельной копии исходников в каталоге без рабочих данных.

1. Выберите тег приложения. Сверьте версии PySide6-Essentials и Shiboken
   с `uv.lock`. Исходные архивы для текущей сборки:
   [Qt 6.12.1](https://download.qt.io/archive/qt/6.12/6.12.1/single/qt-everywhere-src-6.12.1.zip),
   [PySide6 и Shiboken](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/pyside-setup-everywhere-src-6.12.1.zip).
2. Из корня проекта создайте новое окружение с отдельными копиями файлов.
   Остановитесь при ошибке любой команды.

   ```powershell
   $env:UV_PROJECT_ENVIRONMENT = 'build/qt-local'
   uv sync --locked --no-dev --group build --python 3.12 --link-mode copy
   $python = 'build/qt-local/Scripts/python.exe'
   $qt = 'build/qt-local/Lib/site-packages/PySide6'
   ```

3. Поместите свою совместимую сборку в `$qt` с сохранением имён DLL и
   структуры `plugins`. Например, для изменения только Qt SVG выполните
   `Copy-Item C:\custom-qt\bin\Qt6Svg.dll $qt -Force`. Используйте совместимые
   архитектуру, ABI, режим Release и набор экспортируемых функций. При смене
   версии обновите согласованно Qt, плагины, PySide6 и Shiboken, метаданные,
   ссылки и уведомления. Отдельная DLL из более старой версии может не
   загрузиться даже при успешной упаковке. Далее вызывайте Python напрямую:
   повторная синхронизация окружения может восстановить исходные пакеты.

4. Проверьте загрузку SVG и соберите EXE в отдельный каталог:

   ```powershell
   & $python -c "from PySide6.QtSvg import QSvgRenderer; assert QSvgRenderer('src/shtrih_print_sync/assets/icon.svg').isValid()"
   & $python packaging/windows/notices.py
   $notices = (Resolve-Path build/THIRD-PARTY.txt).Path
   $icon = (Resolve-Path src/shtrih_print_sync/assets/icon.ico).Path
   & $python -m PyInstaller --clean --onefile --windowed --name ShtrihPrintSyncLocal `
     --icon $icon --copy-metadata shtrih-print-sync `
     --add-data "${notices}:shtrih_print_sync" --collect-data shtrih_print_sync `
     --collect-data shtrih_print_sdk --collect-all tzdata --specpath build/qt-spec `
     --workpath build/qt-work --distpath dist/qt-local src/shtrih_print_sync/__main__.py
   & $python packaging/windows/audit_bundle.py dist/qt-local/ShtrihPrintSyncLocal.exe > build/qt-local.json
   Get-FileHash "$qt/Qt6Svg.dll"
   ```

5. Сравните SHA-256 изменённой библиотеки с записью `PySide6/Qt6Svg.dll`
   в JSON. В отдельной тестовой учётной записи проверьте запуск, значки и
   справку F1. Для возврата к официальной версии закройте тестовое окно и
   используйте исходный EXE. Не изменяйте установленный файл и временные
   каталоги распаковки.

## Уведомления и инвентаризация

`notices.py` собирает тексты для F1 без сетевых запросов. Источники
дополнительных файлов:

- `qt-6.12-notices.txt` — заголовки, ссылки и блоки уведомлений из
  [перечня Qt 6.12](https://doc.qt.io/qt-6.12/licenses-used-in-qt.html)
  для Qt Core, GUI, Network, Image Formats, Mesa и LLVM. Это перечень
  возможных компонентов. Наличие текста не доказывает включение в EXE.
- `OpenSSL-LICENSE.txt` — одинаковый текст для
  [3.0.16](https://github.com/openssl/openssl/blob/openssl-3.0.16/LICENSE.txt)
  и [3.5.9](https://github.com/openssl/openssl/blob/openssl-3.5.9/LICENSE.txt).
- `libffi-LICENSE.txt` — [libffi 3.4.4](https://github.com/libffi/libffi/blob/v3.4.4/LICENSE),
  версия из [сценария сборки CPython 3.12.10](https://github.com/python/cpython/blob/v3.12.10/PCbuild/get_externals.bat).

Перед выпуском сопоставьте фактическую версию Python и файлы из
`windows-native-components` с исходниками и уведомлениями. Для файлов без
версии используйте SHA-256 и сведения поставщика. Отдельно проверяйте
статически включённые компоненты, среду выполнения Microsoft и установщик:
перечень вложенных DLL, PYD и EXE их полностью не описывает.

### Архивы исходников для выпуска

Задание `sources` скачивает два ZIP с download.qt.io и проверяет их по
`qt-sources.sha256` до подписи. При обновлении Qt сверяйте контрольные
суммы с файлами `.zip.sha256` поставщика и версии с Windows-пакетами,
включая исправления поставщика. Обновляйте ссылки в документации,
`notices.py` и workflow вместе. При локальных исправлениях добавьте
соответствующие изменённые исходники и инструкции для их сборки.
После публикации сохраните доступ к архивам и описанию пересборки на весь
срок распространения программы. Не удаляйте эти сведения при правке релиза.

### Microsoft Runtime: проверка перед выпуском

Проверьте `native-components.json` для конкретного EXE. В 0.9.0 есть
`MSVCP140*.dll` и `VCRUNTIME140*.dll` из пакетов PySide6 и Shiboken,
две копии `VCRUNTIME140*.dll` в корне, `ucrtbase.dll` и `api-ms-win-*`.
Для каждой группы установите источник, версию и применимые права. Сверьте
[правила Microsoft](https://learn.microsoft.com/cpp/windows/redistributing-visual-cpp-files),
[перечень Visual Studio 2022](https://learn.microsoft.com/visualstudio/releases/2022/redistribution),
условия Windows SDK и раздел Microsoft Distributable Code в лицензии Python.
Наличие DLL в пакете не подтверждает права на её дальнейшее распространение.
До подтверждения условий владельцем отложите публикацию сборки с этими DLL.

Для проверки альтернативы на отдельной Windows x64 с установленным
[Microsoft Visual C++ Redistributable x64](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist)
выполните из корня проекта в PowerShell:

```powershell
uv run --isolated --locked --no-dev --group build python packaging/windows/notices.py
uv run --isolated --locked --no-dev --group build pyinstaller --workpath build/system-runtime --distpath dist/system-runtime packaging/windows/system-runtime.spec
uv run --isolated --locked --no-dev --group build python packaging/windows/audit_bundle.py --system-runtime dist/system-runtime/ShtrihPrintSyncSystem.exe
```

Это тестовый вариант вне основного процесса обновления. Он полагается
на системные DLL. Проверка отклоняет известные имена библиотек среды
выполнения и DLL с указанием Microsoft в поле компании. Она не выявляет
статически включённый код. Перед переходом на этот вариант проверьте
наличие среды выполнения на целевых кассах, поведение при её отсутствии
и обновление старых установок. Не заменяйте действующий EXE вручную.
