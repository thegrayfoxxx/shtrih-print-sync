import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from filelock import FileLock

from shtrih_print_sync.application.results import Outcome, OutcomeStatus
from shtrih_print_sync.domain.settings import DEFAULT_SOURCE_ID, ScaleGroup
from shtrih_print_sync.infrastructure.diagnostics.settings import (
    LogSettings,
    load_log_settings,
    save_log_settings,
)
from shtrih_print_sync.infrastructure.storage.config import load_settings
from shtrih_print_sync.infrastructure.storage.files import operation_lock, write_json
from shtrih_print_sync.infrastructure.storage.history import History
from shtrih_print_sync.infrastructure.storage.local import LocalSettings
from shtrih_print_sync.infrastructure.storage.migrations import normalize_sources
from shtrih_print_sync.infrastructure.storage.settings import credential_refs


def test_exchange_lock_excludes_other_process_until_release(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    probe = """
from filelock import Timeout
from shtrih_print_sync.infrastructure.storage.files import operation_lock

try:
    with operation_lock("exchange"):
        print("acquired")
except Timeout:
    print("busy")
"""

    def try_exchange():
        return subprocess.check_output(
            [sys.executable, "-c", probe], text=True, timeout=30
        ).strip()

    with operation_lock("exchange"):
        assert try_exchange() == "busy"
    assert try_exchange() == "acquired"


def test_write_json_cleans_temporary_file_on_serialization_failure(
    tmp_path: Path,
) -> None:
    path = tmp_path / "settings.json"
    write_json(path, {"title": "Весы"})
    before = path.read_bytes()
    with pytest.raises(TypeError):
        write_json(path, {"title": "Изменено", "bad": object()})
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_log_settings_are_persistent_and_default_if_damaged(tmp_path: Path) -> None:
    directory = tmp_path / "app"
    assert load_log_settings(directory) == LogSettings("INFO", 50)

    save_log_settings(directory, LogSettings("DEBUG", 125))
    assert load_log_settings(directory) == LogSettings("DEBUG", 125)

    (directory / "diagnostics-settings.json").write_text(
        '{"level":"DEBUG","max_mib":true}', encoding="utf-8"
    )
    assert load_log_settings(directory) == LogSettings("INFO", 50)


def test_corrupt_history_can_be_left_in_place(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    contents = b"not a database"
    path.write_bytes(contents)
    assert History.try_open(path) is None
    assert path.read_bytes() == contents


def test_history_reclassifies_legacy_partial_result(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    History(path)
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(
            "INSERT INTO results (completed_at, target, name, action, ok, message) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "2026-01-02T03:04:05+00:00",
                "scale",
                "Весы",
                "sync",
                1,
                "Подтверждено 1, записано 1 (пакетный режим). Пропущено товаров: 1.",
            ),
        )
    history = History(path)
    assert history.last_successes() == {}
    assert history.recent()[0][3] == OutcomeStatus.PARTIAL


def test_history_records_unprocessed_without_changing_last_success(
    tmp_path: Path,
) -> None:
    history = History(tmp_path / "history.sqlite3")
    history.record(
        "sync", Outcome("scale", "Весы", OutcomeStatus.SUCCESS, "Записано"), "scale"
    )
    last_success = history.last_successes()
    result = Outcome("scale", "Весы", OutcomeStatus.UNPROCESSED, "Не обработано")
    history.record("sync", result, "scale")

    assert history.last_successes() == last_success
    assert history.recent()[0][3:] == (OutcomeStatus.UNPROCESSED, result.message)


class Vault:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.reject: set[str] = set()

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get(service)

    def set_password(self, service: str, username: str, value: str) -> None:
        if value in self.reject:
            raise RuntimeError("Credential Manager unavailable")
        self.values[service] = value

    def delete_password(self, service: str, username: str) -> None:
        del self.values[service]


def test_invalid_disabled_scale_only_allowed_unchanged(tmp_path, monkeypatch):
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)
    data = {"sources": {}, "profiles": {}, "scales": {"old": {"enabled": False}}}
    with pytest.raises(ValueError, match="old"):
        storage.save(data, {})
    assert not storage.path.exists() and not vault.values
    write_json(storage.path, data)
    storage.save(data, {})
    original = storage.path.read_bytes()
    changed = {"enabled": False, "password_env": "new"}
    with pytest.raises(ValueError, match="old"):
        storage.save({**data, "scales": {"old": changed}}, {"new": "1234"})
    assert storage.path.read_bytes() == original and not vault.values


def test_credential_rotation_keeps_previous_config_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)

    def settings(key: str) -> dict[str, object]:
        return {
            "source": {
                "url": "https://example.com/a/sbm/demo",
                "username_env": "user",
                "password_env": key,
            },
            "profiles": {},
        }

    initial = {**settings("old"), "scales": {}}
    replacement = {**settings("new"), "scales": {}}
    storage.save(initial, {"user": "test user", "old": "old secret"})
    assert "old secret" not in storage.path.read_text(encoding="utf-8")
    vault.reject.add("new secret")
    with pytest.raises(ValueError, match="Не удалось сохранить"):
        storage.save(replacement, {"new": "new secret"})
    assert storage.read() == initial
    assert storage.get_secret("old") == "old secret"
    vault.reject.clear()
    storage.save(replacement, {"new": "new secret"})
    assert storage.read() == replacement
    assert storage.get_secret("new") == "new secret"
    assert "old secret" not in vault.values.values()


@pytest.mark.parametrize("failure", ["second", "json", "cleanup", "absent"])
def test_secret_cleanup_preserves_commit_or_original_failure(
    tmp_path, monkeypatch, failure
):
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)

    def config(prefix):
        return {
            "source": {
                "url": "https://example.com/base",
                "username_env": prefix + "_user",
                "password_env": prefix + "_pass",
            },
            "profiles": {},
            "scales": {},
        }

    original = config("previous")
    storage.save(original, {"previous_user": "login", "previous_pass": "password"})
    previous = vault.values.copy()
    pending = {"fresh_user": "new-login", "fresh_pass": "new-password"}
    writes = []
    deleted = []

    def write(service, username, value):
        writes.append(service)
        if failure == "second" and len(writes) == 2:
            raise RuntimeError("PRIVATE")
        vault.values[service] = value

    def delete(service, username):
        deleted.append(service)
        if len(deleted) == 1 and failure != "absent":
            raise RuntimeError("PRIVATE")
        del vault.values[service]

    def reject_json(*args):
        raise OSError("disk full")

    monkeypatch.setattr(vault, "set_password", write)
    monkeypatch.setattr(vault, "delete_password", delete)
    if failure == "json":
        monkeypatch.setattr(storage, "_write", reject_json)
    if failure in ("second", "json"):
        with pytest.raises(
            (OSError, ValueError), match="disk full|Не удалось сохранить"
        ) as caught:
            storage.save(config("fresh"), pending)
        assert storage.read() == original
        assert previous.items() <= vault.values.items()
        assert set(deleted) == set(writes[:1] if failure == "second" else writes)
        (warning,) = caught.value.__notes__
    else:
        if failure == "absent":
            vault.values.clear()
        warning = storage.save(config("fresh"), pending)
        assert storage.read() == config("fresh")
        assert storage.get_secret("fresh_pass") == "new-password"
        if failure == "absent":
            assert not warning
            return
        assert set(deleted) == set(previous)
        # Повторное использование ссылки не должно вызвать отложенное удаление.
        storage.save(original, {deleted[1].split(":")[1]: "restored"})
        assert storage.get_secret(deleted[0].split(":")[1])
    assert warning and "удалить" in warning
    assert all(
        marker not in warning for marker in ("PRIVATE", "fresh", "previous", "password")
    )


def test_credential_refs_support_legacy_canonical_and_empty_formats() -> None:
    scale = {"password_env": "scale_password"}
    assert credential_refs(
        {
            "source": {
                "username_env": "legacy_user",
                "password_env": "legacy_password",
            },
            "profiles": {},
            "scales": {"counter": scale},
        }
    ) == {"legacy_user", "legacy_password", "scale_password"}
    assert credential_refs(
        {
            "sources": {
                "north": {
                    "username_env": "north_user",
                    "password_env": "north_password",
                },
                "south": {
                    "username_env": "south_user",
                    "password_env": "south_password",
                },
            },
            "profiles": {},
            "scales": {"counter": scale},
        }
    ) == {
        "north_user",
        "north_password",
        "south_user",
        "south_password",
        "scale_password",
    }
    assert credential_refs({"source": {}, "profiles": {}, "scales": {}}) == set()


def test_local_read_does_not_rewrite_legacy_or_create_empty_files(
    tmp_path: Path,
) -> None:
    storage = LocalSettings(tmp_path / "fresh")
    assert storage.read() == {"source": {}, "profiles": {}, "scales": {}}
    assert not storage.path.exists()

    legacy = {
        "source": {
            "url": "https://example.com/a/sbm/demo",
            "username_env": "user",
            "password_env": "password",
        },
        "profiles": {},
        "scales": {},
    }
    write_json(storage.path, legacy)
    before = storage.path.read_text(encoding="utf-8")
    assert storage.read() == legacy
    assert normalize_sources(storage.read()) == {
        "sources": {
            DEFAULT_SOURCE_ID: {
                "url": "https://example.com/a/sbm/demo",
                "username_env": "user",
                "password_env": "password",
            }
        },
        "profiles": {},
        "scales": {},
    }
    assert storage.path.read_text(encoding="utf-8") == before


def test_local_canonical_multi_source_save_keeps_refs_without_churn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)

    def source(name: str) -> dict[str, object]:
        return {
            "url": f"https://example.com/{name}",
            "username_env": f"{name}_user",
            "password_env": f"{name}_password",
        }

    profile = {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
    }
    legacy = {
        "source": source("main"),
        "profiles": {"retail": profile},
        "scales": {},
    }
    storage.save(
        legacy,
        {
            "main_user": "user",
            "main_password": "password",
        },
    )
    canonical = {
        "sources": {"main": source("main")},
        "profiles": {"retail": {**profile, "source": "main"}},
        "scales": {},
    }
    storage.save(canonical, {})
    assert storage.read() == canonical
    assert vault.values == {
        "shtrih-print-sync:main_user": "user",
        "shtrih-print-sync:main_password": "password",
    }


def test_save_reports_busy_settings_lock_without_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)
    initial = {
        "source": {
            "url": "https://example.com/a/sbm/demo",
            "username_env": "user",
            "password_env": "old",
        },
        "profiles": {},
        "scales": {},
    }
    replacement = {
        **initial,
        "source": {**initial["source"], "password_env": "new"},
    }
    storage.save(initial, {"user": "user", "old": "old secret"})
    before = storage.path.read_text(encoding="utf-8")
    pending = {"new": "new secret"}

    with FileLock(tmp_path / "settings.lock", timeout=0):
        with pytest.raises(ValueError, match="настройки заняты другим процессом"):
            storage.save(replacement, pending)

    assert storage.path.read_text(encoding="utf-8") == before
    assert storage.read() == initial
    assert pending == {"new": "new secret"}
    assert vault.values == {
        "shtrih-print-sync:user": "user",
        "shtrih-print-sync:old": "old secret",
    }


def test_save_does_not_overwrite_malformed_settings_or_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault()
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", lambda: vault
    )
    storage = LocalSettings(tmp_path)
    storage.path.write_text("{broken", encoding="utf-8")
    data = {
        "source": {
            "url": "https://example.com/a/sbm/demo",
            "username_env": "user",
            "password_env": "password",
        },
        "profiles": {},
        "scales": {},
    }
    pending = {"user": "user", "password": "secret"}

    with pytest.raises(ValueError):
        storage.save(data, pending)

    assert storage.path.read_text(encoding="utf-8") == "{broken"
    assert pending == {"user": "user", "password": "secret"}
    assert vault.values == {}


@pytest.mark.parametrize("option", ["batch_upload", "fast_load", "lookup_new_plu_only"])
def test_upload_options_require_boolean_in_toml(tmp_path: Path, option: str) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    content = example.read_text(encoding="utf-8")
    config = tmp_path / "settings.toml"

    config.write_text(content, encoding="utf-8")
    assert getattr(load_settings(config).scales["counter"], option) is False
    config.write_text(content + f"\n{option} = true\n", encoding="utf-8")
    assert getattr(load_settings(config).scales["counter"], option) is True
    config.write_text(content + f'\n{option} = "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=f"{option} должно быть true или false"):
        load_settings(config)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 1),
        ("0", 0),
        ("5", 5),
        ("-1", None),
        ("6", None),
        ("true", None),
        ('"1"', None),
        ("1.5", None),
    ],
)
def test_udp_read_retries_toml_bounds(
    tmp_path: Path, value: str | None, expected: int | None
) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    content = example.read_text(encoding="utf-8")
    config = tmp_path / "settings.toml"
    if value is not None:
        content += f"\nudp_read_retries = {value}\n"
    config.write_text(content, encoding="utf-8")

    if expected is None:
        with pytest.raises(
            ValueError, match="udp_read_retries должно быть целым числом"
        ):
            load_settings(config)
    else:
        assert load_settings(config).scales["counter"].udp_read_retries == expected


def test_scale_groups_are_optional_ordered_and_allow_empty_and_disabled(
    tmp_path: Path,
) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    config = tmp_path / "settings.toml"
    content = example.read_text(encoding="utf-8")
    config.write_text(content, encoding="utf-8")
    assert load_settings(config).scale_groups == {}

    config.write_text(
        content
        + """
[scales."archive "]
name = "Архив"
host = "127.0.0.2"
port = 1112
password_env = "SHTRIH_ARCHIVE_PASSWORD"
profile = "retail"
enabled = false

[scale_groups.floor]
name = "Торговый зал"
members = ["counter", "archive ", "counter"]

[scale_groups.empty]
name = "Пустая"
members = []
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    assert list(settings.scale_groups) == ["floor", "empty"]
    assert settings.scale_groups["floor"] == ScaleGroup(
        "Торговый зал", ("counter", "archive ")
    )
    assert settings.scale_groups["empty"] == ScaleGroup("Пустая", ())
    assert "archive " not in settings.scales


@pytest.mark.parametrize(
    ("group", "message"),
    [
        (
            '[scale_groups.first]\nname = "Зал"\nmembers = []\n'
            '[scale_groups.second]\nname = "зал"\nmembers = []\n',
            "название уже используется",
        ),
        (
            '[scale_groups.floor]\nname = "   "\nmembers = []\n',
            "«name»",
        ),
        (
            '[scale_groups.floor]\nname = "Зал"\nmembers = ["missing"]\n',
            "весы «missing» не найдены",
        ),
        (
            '[scale_groups.floor]\nname = "Зал"\nmembers = "counter"\n',
            "укажите список весов",
        ),
        (
            '[scale_groups.floor]\nname = "Зал"\n',
            "укажите список весов",
        ),
        (
            '[scale_groups.floor]\nname = "Зал"\nmembers = [" "]\n',
            "неверный идентификатор весов",
        ),
    ],
)
def test_scale_groups_reject_invalid_entries(
    tmp_path: Path, group: str, message: str
) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    config = tmp_path / "settings.toml"
    config.write_text(
        example.read_text(encoding="utf-8") + "\n" + group, encoding="utf-8"
    )
    with pytest.raises(ValueError, match=message):
        load_settings(config)


def test_history_records_snapshot_titles_and_keeps_detailed_tuples(
    tmp_path: Path,
) -> None:
    history = History(tmp_path / "history.sqlite3")
    history.record(
        "prepare",
        Outcome("front", "Прилавок", OutcomeStatus.SUCCESS, "Подготовлено"),
        "front",
        run_id="run",
        source_title="Основная 1С",
        assortment_title="Фрукты",
    )
    history.record(
        "sync",
        Outcome("front", "Прилавок", OutcomeStatus.SUCCESS, "Записано"),
        "front",
        run_id="run",
        source_title="Основная 1С",
        assortment_title="Фрукты",
    )

    run = history.recent_runs()[0]
    assert [entry.source_title for entry in run.entries] == ["Основная 1С"] * 2
    assert [entry.assortment_title for entry in run.entries] == ["Фрукты"] * 2

    detailed = history.recent_detailed()
    assert len(detailed) == 2
    assert all(len(row) == 6 for row in detailed)
    assert detailed[0][0:5] == (
        detailed[0][0],
        "Прилавок",
        "sync",
        OutcomeStatus.SUCCESS,
        "Записано",
    )
    assert detailed[0][5] == ""
    assert len(history.recent()[0]) == 5


def test_legacy_history_rows_get_empty_snapshot_titles_after_migration(
    tmp_path: Path,
) -> None:
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(
            """
            CREATE TABLE results (
                id INTEGER PRIMARY KEY,
                completed_at TEXT NOT NULL,
                target TEXT NOT NULL,
                name TEXT NOT NULL,
                action TEXT NOT NULL,
                ok INTEGER NOT NULL,
                message TEXT NOT NULL
            )
            """
        )
        database.execute(
            "INSERT INTO results (completed_at, target, name, action, ok, message) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "2026-01-01T01:00:00+00:00",
                "scale-a",
                "Весы А",
                "sync",
                1,
                "Подтверждено 1, записано 1 (пакетный режим). Пропущено товаров: 1.",
            ),
        )

    history = History(path)
    with closing(sqlite3.connect(path)) as database:
        columns = {row[1] for row in database.execute("PRAGMA table_info(results)")}
    assert {"source_title", "assortment_title"} <= columns

    run = history.recent_runs()[0]
    entry = run.entries[0]
    assert entry.status == OutcomeStatus.PARTIAL
    assert entry.source_title == ""
    assert entry.assortment_title == ""
    assert len(history.recent_detailed()[0]) == 6
