from hashlib import sha256
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "packaging/windows/audit_bundle.py"


def test_native_inventory_keeps_both_copies_and_files_without_metadata():
    inventory = run_path(str(SCRIPT))["inventory"]
    toc = {"lib.dll": b"one", r"Qt\lib.DLL": b"two", "ext.pyd": b"ext", "doc.txt": b""}
    archive = SimpleNamespace(toc=toc, extract=toc.__getitem__)
    rows = inventory(archive, lambda data: {"version": "1"} if data == b"one" else {})
    assert [r["path"] for r in rows] == ["Qt/lib.DLL", "ext.pyd", "lib.dll"]
    assert rows[0]["sha256"] == sha256(b"two").hexdigest()
    assert "version" not in rows[0] and rows[2]["version"] == "1"
    toc.clear()
    with pytest.raises(ValueError, match="No native"):
        inventory(archive)


@pytest.mark.parametrize(
    "row",
    [
        {"path": "PySide6/MSVCP140_1.dll"},
        {"path": "shiboken6/VCRUNTIME140.dll"},
        {"path": "ucrtbase.dll"},
        {"path": "api-ms-win-crt-string-l1-1-0.dll"},
        {"path": "other.DLL", "company": "Microsoft Corporation"},
    ],
)
def test_system_runtime_rejects_embedded_microsoft_dlls(row):
    check = run_path(str(SCRIPT))["check_system_runtime"]
    check([{"path": "PySide6/Qt6Core.dll", "company": "The Qt Company Ltd."}])
    with pytest.raises(ValueError, match="Microsoft DLLs"):
        check([row])
