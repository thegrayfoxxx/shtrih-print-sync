import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from shtrih_print_sync.config import ScaleGroup, load_settings
from shtrih_print_sync.diagnostic_settings import (
    LogSettings,
    load_log_settings,
    save_log_settings,
)
from shtrih_print_sync.jobs import Outcome
from shtrih_print_sync.local import History, HistoryStatus, LocalSettings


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
    assert history.recent()[0][3] == HistoryStatus.PARTIAL


def test_history_records_unprocessed_without_changing_last_success(
    tmp_path: Path,
) -> None:
    history = History(tmp_path / "history.sqlite3")
    history.record("sync", Outcome("scale", "Весы", True, "Записано"), "scale")
    last_success = history.last_successes()
    result = Outcome("scale", "Весы", False, "Не обработано", unprocessed=True)
    history.record("sync", result, "scale")

    assert history.last_successes() == last_success
    assert history.recent()[0][3:] == (HistoryStatus.UNPROCESSED, result.message)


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


def test_credential_rotation_keeps_previous_config_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = Vault()
    monkeypatch.setattr("shtrih_print_sync.local.WinVaultKeyring", lambda: vault)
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
