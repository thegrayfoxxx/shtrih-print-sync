"""Прерывание процесса во время смены реквизитов. Только временные данные."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from shtrih_print_sync.application.results import Outcome, OutcomeStatus
from shtrih_print_sync.application.settings_service import SettingsService
from shtrih_print_sync.application.transfer import ImportReview
from shtrih_print_sync.infrastructure.storage.config import parse_settings
from shtrih_print_sync.infrastructure.storage.history import History
from shtrih_print_sync.infrastructure.storage.local import LocalSettings
from shtrih_print_sync.infrastructure.storage.settings import credential_refs
from shtrih_print_sync.infrastructure.storage.transfer import (
    export_settings,
    read_versioned_export,
)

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
    with patch(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        return_value=vault,
    ):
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


def _import_backup(store, path):
    review = ImportReview.from_export(*read_versioned_export(path))
    service = SettingsService(store)

    def persist(**changes):
        assert service.save(**changes) is None

    review.apply(service, ["operator", "new-password", "1234"], persist)
    settings = parse_settings(store.read())
    source = settings.sources["default"]
    assert store.get_secret(source.username_env) == "operator"
    assert store.get_secret(source.password_env) == "new-password"
    assert store.get_secret(settings.scales["front"].password_env) == "1234"
    assert settings.scales["front"].profile == "retail"
    assert settings.profiles["retail"].source_id == "default"
    assert source.timezone == "Europe/Moscow"


def test_restore_closed_files_and_transfer_without_sharing_credentials(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    def vault():
        values = {}
        return Mock(
            get_password=lambda key, _: values.get(key),
            set_password=lambda key, _, value: values.update({key: value}),
            delete_password=lambda key, _: values.pop(key, None),
        )

    original = vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring",
        lambda: original,
    )
    root = tmp_path / "cashier"
    store = LocalSettings(root)
    data = _config("old")
    data["profiles"]["retail"] = {
        "entity": "Catalog_Goods",
        "filter": "true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
    }
    data["scales"]["front"] = {
        "name": "Весы",
        "host": "127.0.0.1",
        "port": 1111,
        "local_port": 0,
        "password_env": "scale",
        "profile": "retail",
    }
    store.save(data, {**_values("old"), "scale": "30"})
    store.set_admin_password("before-backup")
    code = store.issue_admin_recovery_code("before-backup")
    history = History(root / "history.sqlite3")
    history.record(
        "check", Outcome("front", "Весы", OutcomeStatus.SUCCESS, "До"), "front"
    )
    export = tmp_path / "export.json"
    export_settings(store.read(), export)
    assert "SYNTHETIC_" not in export.read_text(encoding="utf-8")
    backup = {p.name: p.read_bytes() for p in root.iterdir() if p.suffix != ".lock"}

    store.recover_admin_password(code, "after-backup")
    store.save(_config("new"), _values("new"))
    history.record(
        "check", Outcome("front", "Весы", OutcomeStatus.SUCCESS, "После"), "front"
    )
    root.rename(tmp_path / "preserved")
    root.mkdir()
    for name, content in backup.items():
        (root / name).write_bytes(content)
    restored = LocalSettings(root)
    assert restored.check_admin_password("before-backup")
    assert not restored.check_admin_password("after-backup")
    restored.recover_admin_password(code, "new-admin-password")
    assert restored.check_admin_password("new-admin-password")
    with pytest.raises(ValueError):
        restored.get_secret("old_pass")
    _import_backup(restored, export)
    # Возврат старого файла скрыл более свежие ссылки от очистки при импорте.
    assert credential_refs(restored.read()).isdisjoint(_values("new"))
    for key, value in _values("new").items():
        assert restored.get_secret(key) == value
    assert [row[-1] for row in History(root / "history.sqlite3").recent()] == ["До"]

    other = vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: other
    )
    target = LocalSettings(tmp_path / "other")
    target.set_admin_password("different-admin")
    _import_backup(target, export)
    assert target.check_admin_password("different-admin")
    assert not target.check_admin_password("before-backup")
    assert not History(target.path.parent / "history.sqlite3").recent()


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if not (root / "vault.json").is_file() or root != Path(os.environ["LOCALAPPDATA"]):
        raise RuntimeError("Нужен подготовленный тестовый каталог")
    _worker(root, sys.argv[2], sys.argv[3])
