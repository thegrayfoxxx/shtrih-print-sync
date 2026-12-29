"""Статическая проверка импортов, включая импорты внутри функций."""

import ast
import sys
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest

PACKAGE = "shtrih_print_sync"
ALLOWED = {
    "domain": {"domain"},
    "application": {"domain", "application"},
    "presentation": {"domain", "application", "presentation"},
    "infrastructure": {
        "domain",
        "application",
        "infrastructure",
        "presentation",
    },
    "ui": {"domain", "application", "presentation", "infrastructure", "ui"},
    "cli.py": {"domain", "application", "presentation", "infrastructure"},
    "gui.py": {"ui", "infrastructure"},
}


def imports(tree, package):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                yield node, name.name
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for name in node.names:
                yield node, f"{base}.{name.name}"


def forbidden(layer, target):
    if layer not in ALLOWED:
        return False
    root, _, rest = target.partition(".")
    if root == PACKAGE:
        return rest.split(".")[0] not in ALLOWED[layer]
    if layer in {"infrastructure", "cli.py"}:
        return root.startswith(("PySide", "PyQt"))
    if layer in {"ui", "gui.py"}:
        return root in {
            "shtrih_print_sdk",
            "python_1c_odata",
            "keyring",
            "winreg",
            "ctypes",
        }
    return (
        root not in sys.stdlib_module_names
        or root in {"sqlite3", "socket", "http", "winreg", "subprocess", "ctypes"}
        or target.startswith("urllib.request")
    )


def type_only_nodes(tree):
    return {
        child
        for branch in ast.walk(tree)
        if isinstance(branch, ast.If)
        and ast.unparse(branch.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
        for statement in branch.body
        for child in ast.walk(statement)
    }


def cycles(edges, packages):
    graph = TopologicalSorter()
    layers = TopologicalSorter()
    errors = []
    for source, target in edges:
        module = target if target in packages else target.rpartition(".")[0]
        if module not in packages or module == source:
            continue
        graph.add(source, module)
        start, end = packages[source], packages[module]
        if start != end and PACKAGE not in (start, end):
            layers.add(start, end)
    for dependencies in (graph, layers):
        try:
            dependencies.prepare()
        except CycleError as error:
            errors.append("cycle: " + " -> ".join(error.args[1]))
    return errors


def violations(files):
    packages = {}
    edges = []
    errors = []
    for path, code in sorted(files.items()):
        raw = PACKAGE + "." + path[:-3].replace("/", ".")
        source = raw.removesuffix(".__init__")
        packages[source] = raw.rpartition(".")[0]
        tree = ast.parse(code, filename=path)
        type_only = type_only_nodes(tree)
        for node, target in imports(tree, raw.rpartition(".")[0]):
            if forbidden(path.split("/")[0], target):
                errors.append(f"{path}:{node.lineno} -> {target}")
            if node not in type_only:
                edges.append((source, target))
    return errors + cycles(edges, packages)


@pytest.mark.parametrize(
    "source, statement",
    [
        ("domain/rules.py", "import python_1c_odata as client"),
        ("domain/rules.py", "from ..application import exchange"),
        ("domain/rules.py", "from urllib.request import urlopen"),
        ("application/__init__.py", "from .. import ui"),
        ("application/run.py", "def execute():\n    import sqlite3"),
        ("application/run.py", "from shtrih_print_sync.infrastructure import scales"),
        ("presentation/text.py", "from PySide6.QtCore import Qt"),
        ("infrastructure/storage/db.py", "from ...ui.window import OperatorWindow"),
        ("infrastructure/storage/db.py", "from ...admin import SettingsPage"),
        ("ui/window.py", "from ..gui import main"),
        ("ui/settings/editor.py", "from ...config import load_settings"),
        ("ui/window.py", "from shtrih_print_sdk import ScaleClient"),
        ("cli.py", "from .ui import journal"),
        ("gui.py", "from . import cli"),
    ],
)
def test_rejects_forbidden_dependency(source, statement):
    problems = violations({source: statement})
    assert problems and source in problems[0]


def test_cycle_through_package_import():
    files = {
        "ui/__init__.py": "from . import window",
        "ui/window.py": "from .. import admin",
        "admin.py": "import shtrih_print_sync.ui",
    }
    assert any("cycle" in error for error in violations(files))


def test_package_cycle_without_direct_module_cycle():
    files = {
        "infrastructure/a/one.py": "from ..b import two",
        "infrastructure/b/two.py": "from ..a import three",
        "infrastructure/a/three.py": "",
    }
    assert any("cycle" in error for error in violations(files))
    files["infrastructure/b/two.py"] = "if TYPE_CHECKING:\n    from ..a import three"
    assert not violations(files)


def test_dependencies():
    root = Path(__file__).resolve().parents[1] / "src/shtrih_print_sync"
    files = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*.py")
    }
    assert files
    assert not (errors := violations(files)), "\n".join(errors)


def test_root_contains_only_entry_points():
    root = Path(__file__).resolve().parents[1] / "src/shtrih_print_sync"
    assert {path.name for path in root.glob("*.py")} == {
        "__init__.py",
        "__main__.py",
        "cli.py",
        "gui.py",
    }
