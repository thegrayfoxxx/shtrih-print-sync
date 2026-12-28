"""Прерывание процесса во время смены реквизитов. Только временные данные."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from shtrih_print_sync.config import parse_settings
from shtrih_print_sync.local import LocalSettings, credential_refs

INTERRUPTED = 73


def _config(version):
    return {
        "source": {
            "url": f"https://example.invalid/{version}",
            "username_env": f"{version}_user",
            "password_env": f"{version}_pass",
        },
        "profiles": {},
        "scales": {},
    }


def _values(version):
    return {key: f"SYNTHETIC_{key}" for key in credential_refs(_config(version))}


def _interrupt(stage):
    print(stage, flush=True)
    os._exit(INTERRUPTED)  # Без finally, __exit__ и штатной очистки.


class _Vault:
    """Между процессами сохраняются только имена синтетических записей."""

    def __init__(self, path, stage):
        self.path = path
        self.stage = stage
        self.keys = set(json.loads(path.read_text())) if path.exists() else set()

    def get_password(self, service, username):
        if service in self.keys:
            return "SYNTHETIC_" + service.split(":")[-1]
        return None

    def set_password(self, service, username, value):
        self.keys.add(service)
        assert self.get_password(service, username) == value
        self.path.write_text(json.dumps(sorted(self.keys)))
        if self.stage == "first_secret":
            _interrupt(self.stage)

    def delete_password(self, service, username):
        self.keys.remove(service)
        self.path.write_text(json.dumps(sorted(self.keys)))
        if self.stage == "first_deletion":
            _interrupt(self.stage)


def _save(store, stage):
    replace = Path.replace

    def replace_settings(path, target):
        assert target == store.path
        if stage == "before_replace":
            _interrupt(stage)
        result = replace(path, target)
        if stage == "after_replace":
            _interrupt(stage)
        return result

    with patch.object(Path, "replace", replace_settings):
        store.save(_config("new"), _values("new"))
    raise AssertionError("Не достигнута точка прерывания")


def _verify(store, expected):
    data = store.read()
    assert data == _config(expected)
    parse_settings(data)
    for key, value in _values(expected).items():
        assert store.get_secret(key) == value
    # Повторное сохранение должно захватить блокировку без удаления файла lock.
    assert store.save(data, {}) is None
    assert store.read() == data


def _worker(directory, stage, expected):
    vault = _Vault(directory / "vault.json", stage)
    with patch("shtrih_print_sync.local.WinVaultKeyring", return_value=vault):
        store = LocalSettings(directory)
        if stage == "seed":
            store.save(_config("old"), _values("old"))
            _verify(store, "old")
        elif stage == "verify":
            _verify(store, expected)
        else:
            _save(store, stage)


@pytest.mark.parametrize(
    ("stage", "expected", "unused"),
    [
        ("first_secret", "old", 1),
        ("before_replace", "old", 2),
        ("after_replace", "new", 2),
        ("first_deletion", "new", 1),
    ],
)
def test_restart_after_interrupted_rotation(tmp_path, stage, expected, unused):
    def run(action):
        return subprocess.run(
            [sys.executable, __file__, str(tmp_path), action, expected],
            capture_output=True,
            timeout=30,
            env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
        )

    _worker(tmp_path, "seed", "old")
    stopped = run(stage)
    assert stopped.returncode == INTERRUPTED, stopped.stderr
    assert stopped.stdout.strip() == stage.encode()
    assert b"SYNTHETIC_" not in stopped.stderr
    for path in tmp_path.iterdir():
        if path.is_file():
            assert b"SYNTHETIC_" not in path.read_bytes()
    assert json.loads((tmp_path / "settings.json").read_text()) == _config(expected)
    keys = json.loads((tmp_path / "vault.json").read_text())
    assert len(keys) == len(credential_refs(_config(expected))) + unused
    restarted = run("verify")
    assert restarted.returncode == 0, restarted.stderr
    assert b"SYNTHETIC_" not in restarted.stdout + restarted.stderr


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if not (root / "vault.json").is_file() or root != Path(os.environ["LOCALAPPDATA"]):
        raise RuntimeError("Нужен подготовленный тестовый каталог")
    _worker(root, sys.argv[2], sys.argv[3])
