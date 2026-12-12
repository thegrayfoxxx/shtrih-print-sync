"""Локальные настройки, учётные данные Windows и журнал операций."""

import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path

from keyring.backends.Windows import WinVaultKeyring

from .config import parse_settings, section, write_json
from .jobs import HistoryAction, Outcome

VAULT_SERVICE = "shtrih-print-sync"


def password_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2
    ).hex()


def credential_refs(data: Mapping[str, object]) -> set[str]:
    source = section(data.get("source"), "source")
    scales = section(data.get("scales"), "scales")
    refs = [source.get("username_env"), source.get("password_env")]
    refs.extend(
        section(scale, key).get("password_env") for key, scale in scales.items()
    )
    return {ref for ref in refs if isinstance(ref, str) and ref}


class LocalSettings:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "settings.json"
        self.admin_path = directory / "admin.json"
        self.vault = WinVaultKeyring()

    def read(self) -> dict[str, object]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"source": {}, "profiles": {}, "scales": {}}
        if not isinstance(data, dict):
            raise ValueError("Локальный файл настроек повреждён.")
        return data

    def get_secret(self, key: str) -> str:
        try:
            value = self.vault.get_password(f"{VAULT_SERVICE}:{key}", "local")
        except Exception:
            raise ValueError("Не удалось прочитать учётные данные Windows.") from None
        if not value:
            raise ValueError(
                "Учётные данные не сохранены. Обратитесь к администратору."
            )
        return value

    def save(self, data: Mapping[str, object], pending: Mapping[str, str]) -> None:
        parse_settings(data)
        required = credential_refs(data)
        previous = credential_refs(self.read())
        if previous.intersection(pending):
            raise ValueError("Для новых учётных данных требуется новый идентификатор.")
        for key in required - pending.keys():
            self.get_secret(key)
        created: list[str] = []
        try:
            for key in required.intersection(pending):
                try:
                    self.vault.set_password(
                        f"{VAULT_SERVICE}:{key}", "local", pending[key]
                    )
                except Exception:
                    raise ValueError(
                        "Не удалось сохранить учётные данные Windows."
                    ) from None
                created.append(key)
            write_json(self.path, data)
        except (OSError, ValueError):
            for key in created:
                self.remove_secret(key)
            raise
        for key in previous - required:
            self.remove_secret(key)

    def remove_secret(self, key: str) -> None:
        try:
            self.vault.delete_password(f"{VAULT_SERVICE}:{key}", "local")
        except Exception:
            pass

    def set_admin_password(self, password: str) -> None:
        if len(password) < 8 or len(password) > 128:
            raise ValueError("Пароль настройки должен содержать от 8 до 128 символов.")
        salt = secrets.token_bytes(16)
        write_json(
            self.admin_path, {"salt": salt.hex(), "hash": password_hash(password, salt)}
        )

    def check_admin_password(self, password: str) -> bool:
        data = json.loads(self.admin_path.read_text(encoding="utf-8"))
        return len(password) <= 128 and hmac.compare_digest(
            password_hash(password, bytes.fromhex(data["salt"])), data["hash"]
        )


class HistoryStatus(IntEnum):
    ERROR = 0
    SUCCESS = 1
    PARTIAL = 2
    UNPROCESSED = 3


class History:
    @classmethod
    def try_open(cls, path: Path) -> "History | None":
        try:
            return cls(path)
        except sqlite3.Error:
            return None

    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("""
                CREATE TABLE IF NOT EXISTS results (
                    id INTEGER PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    target TEXT NOT NULL,
                    name TEXT NOT NULL,
                    action TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    diagnostics TEXT NOT NULL DEFAULT ''
                )
                """)
            columns = {row[1] for row in database.execute("PRAGMA table_info(results)")}
            if "diagnostics" not in columns:
                database.execute(
                    "ALTER TABLE results ADD COLUMN diagnostics TEXT NOT NULL DEFAULT ''"
                )
            # Старые версии записывали пропуски только в текст результата.
            database.execute(
                """
                UPDATE results SET ok = ?
                WHERE ok = ? AND (
                    (action = 'sync'
                     AND message LIKE 'Подтверждено %, записано % режим). Пропущено товаров: %')
                    OR (action = 'prepare'
                        AND instr(message, char(10) || char(10) || 'Пропущено товаров: ') > 0)
                )
                """,
                (HistoryStatus.PARTIAL, HistoryStatus.SUCCESS),
            )

    def record(self, action: HistoryAction, outcome: Outcome, target: str) -> None:
        completed_at = datetime.now(UTC).isoformat(timespec="seconds")
        status = HistoryStatus.ERROR
        if outcome.unprocessed:
            status = HistoryStatus.UNPROCESSED
        elif outcome.ok:
            status = HistoryStatus.PARTIAL if outcome.partial else HistoryStatus.SUCCESS
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute(
                "INSERT INTO results (completed_at, target, name, action, ok, message, diagnostics) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    completed_at,
                    target,
                    outcome.name,
                    action,
                    status,
                    outcome.message,
                    outcome.diagnostics,
                ),
            )
            database.execute(
                "DELETE FROM results WHERE id <= last_insert_rowid() - 1000"
            )

    def last_successes(self) -> dict[str, str]:
        with closing(sqlite3.connect(self.path)) as database:
            return dict(
                database.execute(
                    "SELECT target, MAX(completed_at) FROM results "
                    "WHERE action = 'sync' AND ok = 1 GROUP BY target"
                )
            )

    def recent(self) -> list[tuple[str, str, str, int, str]]:
        return [
            (date, name, action, ok, message)
            for date, name, action, ok, message, _ in self.recent_detailed()
        ]

    def recent_detailed(self) -> list[tuple[str, str, str, int, str, str]]:
        with closing(sqlite3.connect(self.path)) as database:
            return list(
                database.execute(
                    "SELECT completed_at, name, action, ok, message, diagnostics "
                    "FROM results ORDER BY id DESC LIMIT 100"
                )
            )
