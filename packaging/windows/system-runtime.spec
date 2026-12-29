"""Test build using the Microsoft runtime installed on the target machine."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

root = Path(SPECPATH).parents[1]
package = root / "src/shtrih_print_sync"
datas, binaries, hiddenimports = collect_all("tzdata")
datas += collect_data_files("shtrih_print_sync")
datas += collect_data_files("shtrih_print_sdk")
datas += copy_metadata("shtrih-print-sync")
datas.append((str(root / "build/THIRD-PARTY.txt"), "shtrih_print_sync"))
analysis = Analysis(
    [str(package / "__main__.py")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
)


def keep(entry):
    name = Path(entry[0]).name.lower()
    return not (
        name.endswith(".dll")
        and name.startswith(("api-ms-win-", "ucrtbase", "msvcp", "vcruntime", "concrt"))
    )


exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    list(filter(keep, analysis.binaries)),
    list(filter(keep, analysis.datas)),
    [],
    name="ShtrihPrintSyncSystem",
    console=False,
    upx=False,
    icon=[str(package / "assets/icon.ico")],
)
