"""Атомарная замена файлов настроек."""

import json
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile


def write_json(path: Path, data: Mapping[str, object]) -> None:
    file = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temporary = Path(file.name)
    try:
        with file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
