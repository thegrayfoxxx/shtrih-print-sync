"""Collect redistribution notices in the isolated Windows build environment."""

import sys
from importlib.metadata import distributions, version
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
QT = {"pyside6-essentials", "shiboken6"}
QT_VERSION = "6.12.1"


def read_notice(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"Empty notice: {path.name}")
    return text


def collect(packages, python_license: Path) -> str:
    release = f"https://github.com/thegrayfoxxx/shtrih-print-sync/releases/tag/v{version('shtrih-print-sync')}"
    sections = [
        "ШТРИХ-ПРИНТ Синхронизация — лицензии и уведомления",
        read_notice(ROOT / "LICENSE"),
        "В программе используются Qt, PySide6 и Shiboken (GNU LGPL версии 3).\n"
        "Разрешается изменять библиотеки и проводить обратную разработку "
        "для отладки таких изменений.\n"
        "Copyright (C) The Qt Company Ltd. and other contributors.\n"
        f"Архивы исходников библиотек и файл qt-sources.sha256: {release}\n"
        f"Qt: https://download.qt.io/archive/qt/6.12/{QT_VERSION}/single/"
        f"qt-everywhere-src-{QT_VERSION}.zip\n"
        "PySide6 и Shiboken: https://download.qt.io/official_releases/QtForPython/"
        f"pyside6/PySide6-{QT_VERSION}-src/pyside-setup-everywhere-src-{QT_VERSION}.zip\n"
        "Исходники приложения и инструкция пересборки с заменой библиотеки: "
        "https://github.com/thegrayfoxxx/shtrih-print-sync/tree/"
        f"v{version('shtrih-print-sync')}/packaging/windows",
        read_notice(HERE / "LGPL-3"),
        read_notice(HERE / "GPL-3"),
        f"Python {sys.version.split()[0]}\n{read_notice(python_license)}",
        "Библиотеки Microsoft Visual C++ Runtime и Universal CRT — "
        "© Microsoft Corporation. На компоненты Microsoft распространяются "
        "отдельные условия поставщика. См. также раздел Microsoft Distributable "
        "Code в лицензии Python и перечень файлов:\n"
        "https://learn.microsoft.com/visualstudio/releases/2022/redistribution",
        "OpenSSL — Copyright The OpenSSL Project Authors. "
        "https://www.openssl.org/\n" + read_notice(HERE / "OpenSSL-LICENSE.txt"),
        "libffi — https://github.com/libffi/libffi\n"
        + read_notice(HERE / "libffi-LICENSE.txt"),
        "SQLite — https://sqlite.org/copyright.html",
        "Уведомления для компонентов Qt 6.12. Состав зависит от сборки и платформы.\n"
        + read_notice(HERE / "qt-6.12-notices.txt"),
        "Пакеты из окружения сборки, включая инструменты упаковки. "
        "Часть инструментов используется только при сборке.",
    ]
    seen = set()
    for package in sorted(packages, key=lambda p: p.name.lower()):
        name = package.name.lower().replace("_", "-")
        if name == "shtrih-print-sync":
            continue
        seen.add(name)
        sections.append(f"=== {package.name} {package.version} ===")
        if name in QT:
            if package.version != QT_VERSION:
                raise ValueError(f"Review Qt sources for {name} {package.version}")
            sections.append("GNU LGPL v3 — см. тексты LGPL и GPL выше.")
            continue
        notices = sorted(
            file
            for file in package.files or ()
            if file.name.lower().startswith(
                ("license", "copying", "notice", "copyright")
            )
            and ".." not in file.parts
        )
        if not notices:
            raise ValueError(f"Missing notices for {name}")
        for file in notices:
            sections.append(f"{file}\n{read_notice(file.locate())}")
    if missing := QT - seen:
        raise ValueError(f"Missing Qt packages: {sorted(missing)}")
    return "\n\n".join(sections) + "\n"


if __name__ == "__main__":
    output = ROOT / "build" / "THIRD-PARTY.txt"
    output.parent.mkdir(exist_ok=True)
    output.unlink(missing_ok=True)
    text = collect(distributions(), Path(sys.base_prefix) / "LICENSE.txt")
    output.write_text(text, encoding="utf-8", newline="\n")
