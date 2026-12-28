"""Атомарная замена файлов настроек."""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock


def write_json(path: Path, data: Mapping[str, object]) -> None:
    file = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temporary = Path(file.name)
    try:
        with file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def data_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return (
        Path(local) if local else Path.home() / ".local" / "share"
    ) / "shtrih-print-sync"


def operation_lock(name: str) -> FileLock:
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return FileLock(directory / f"{name}.lock", timeout=0)
