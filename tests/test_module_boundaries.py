"""Проверки импортов в новом процессе, без модулей из других тестов."""

import subprocess
import sys
from pathlib import Path


def test_exchange_rules_load_without_qt_network_or_storage(tmp_path: Path):
    root = Path(__file__).resolve().parents[1] / "src/shtrih_print_sync"
    imports = [
        f"import shtrih_print_sync.{layer}.{module.stem}"
        for layer in ("domain", "application")
        for module in sorted((root / layer).glob("*.py"))
        if module.stem != "__init__"
    ]
    program = (
        "\n".join(imports)
        + """
import sys
for module in ("PySide6", "python_1c_odata", "aiohttp", "shtrih_print_sdk", "keyring",
               "sqlite3", "shtrih_print_sync.infrastructure", "shtrih_print_sync.ui"):
    assert module not in sys.modules, module
"""
    )
    subprocess.run([sys.executable, "-c", program], check=True, cwd=tmp_path)


def test_cli_import_does_not_initialize_gui(tmp_path: Path):
    program = """
import sys
from shtrih_print_sync.cli import main
assert callable(main)
assert "PySide6" not in sys.modules
assert "shtrih_print_sync.ui" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", program], check=True, cwd=tmp_path)


def test_windows_entry_script_loads_outside_package(tmp_path: Path):
    entry = Path(__file__).resolve().parents[1] / "src/shtrih_print_sync/__main__.py"
    program = """
import runpy
import sys
from shtrih_print_sync.gui import main
from shtrih_print_sync.ui.widgets.icons import ASSETS
from shtrih_print_sync.ui.help_page import NOTICES
assert runpy.run_path(sys.argv[1])["main"] is main
assert (ASSETS / "icon.svg").is_file()
assert NOTICES.parent == ASSETS.parent
assert (ASSETS.parent / "theme.qss").is_file()
"""
    subprocess.run(
        [sys.executable, "-c", program, str(entry)], check=True, cwd=tmp_path
    )
