from importlib.metadata import distribution
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "packaging/windows/notices.py"


def test_notices_include_both_qt_licenses_and_wheel_text(tmp_path):
    collect = run_path(str(SCRIPT))["collect"]
    license_path = tmp_path / "LICENSE.txt"
    license_path.write_text("Python notice", encoding="utf-8")
    packages = [distribution(name) for name in ("PySide6-Essentials", "shiboken6")]
    text = collect([*packages, distribution("filelock")], license_path)
    assert "GNU LESSER GENERAL PUBLIC LICENSE" in text
    assert "GNU GENERAL PUBLIC LICENSE" in text
    assert "Python notice" in text and "filelock" in text
    assert "qt-everywhere-src-6.12.1.zip" in text
    assert "pyside-setup-everywhere-src-6.12.1.zip" in text
    assert "Microsoft Visual C++ Runtime" in text
    assert "qt-sources.sha256" in text
    assert "/releases/tag/v" in text
    assert "libffi - Copyright" in text
    assert "OpenSSL Project Authors" in text
    assert "Mesa llvmpipe" in text
    assert "qtimageformats-attribution-libwebp.html" in text
    assert "qtcore-attribution-pcre2.html" in text
    assert "qtgui-attribution-libjpeg.html" in text
    assert "qtnetwork-attribution-psl-data.html" in text
    with pytest.raises(ValueError, match="Missing Qt"):
        collect(packages[:1], license_path)
    missing = SimpleNamespace(name="vendor", version="1", files=[])
    with pytest.raises(ValueError, match="Missing notices"):
        collect([*packages, missing], license_path)
    with pytest.raises(ValueError, match="Review Qt"):
        collect([SimpleNamespace(name="shiboken6", version="99")], license_path)


def test_source_checksums_match_both_release_downloads():
    version = run_path(str(SCRIPT))["QT_VERSION"]
    sums = SCRIPT.with_name("qt-sources.sha256")
    lines = sums.read_text(encoding="utf-8").splitlines()
    release = SCRIPT.parents[2] / ".github/workflows/release.yml"
    workflow = release.read_text(encoding="utf-8")
    names = []
    for line in lines:
        digest, name = line.split("  ")
        assert len(digest) == 64 and len(bytes.fromhex(digest)) == 32
        assert f"/{name}\n" in workflow
        names.append(name)
    assert names == [
        f"qt-everywhere-src-{version}.zip",
        f"pyside-setup-everywhere-src-{version}.zip",
    ]
