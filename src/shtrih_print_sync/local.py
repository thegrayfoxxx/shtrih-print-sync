"""Локальные настройки, учётные данные Windows и журнал операций."""

import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path

from filelock import FileLock, Timeout
from keyring.backends.Windows import WinVaultKeyring

from .config import normalize_sources, parse_settings, section, write_json
from .jobs import HistoryAction, Outcome

VAULT_SERVICE = "shtrih-print-sync"
CLEANUP_WARNING = (
    "Не удалось удалить все неиспользуемые учётные данные Windows. "
    "Обратитесь к администратору."
)
ADMIN_LOCK_TIMEOUT = 1.0
SETTINGS_LOCK_TIMEOUT = ADMIN_LOCK_TIMEOUT
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_LENGTH = 28
RECOVERY_GROUP = 4
INVALID_RECOVERY_CODE = "Неверный или использованный код восстановления."
DAMAGED_ADMIN = "Локальные данные входа в настройки повреждены."
HISTORY_RESULTS = 1000
HISTORY_RUNS = 100


def password_hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2
    ).hex()


def new_recovery_code() -> str:
    symbols = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_LENGTH))
    return "-".join(
        symbols[index : index + RECOVERY_GROUP]
        for index in range(0, RECOVERY_LENGTH, RECOVERY_GROUP)
    )


def normalize_recovery_code(code: str) -> str:
    if not isinstance(code, str):
        return ""
    return "".join(
        symbol for symbol in code.upper() if not symbol.isspace() and symbol != "-"
    )


def recovery_hash(code: str, salt: bytes) -> str:
    # Domain separation keeps a recovery verifier distinct from a password hash.
    return password_hash(f"recovery:{code}", salt)


def credential_refs(data: Mapping[str, object]) -> set[str]:
    normalized = normalize_sources(data)
    sources = section(normalized.get("sources"), "sources")
    scales = section(normalized.get("scales", {}), "scales")
    refs: list[object] = []
    for key, value in sources.items():
        source = section(value, f"sources.{key}")
        refs.extend((source.get("username_env"), source.get("password_env")))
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

    def _settings_lock(self) -> FileLock:
        return FileLock(
            self.path.with_name("settings.lock"), timeout=SETTINGS_LOCK_TIMEOUT
        )

    def save(
        self,
        data: Mapping[str, object],
        pending: Mapping[str, str],
        *,
        reviewed_disabled: frozenset[str] = frozenset(),
    ) -> str | None:
        """После фиксации вернуть предупреждение, при откате дополнить исходную ошибку."""
        settings = parse_settings(data)
        required = credential_refs(data)
        try:
            with self._settings_lock():
                current = self.read()
                if settings.disabled_scale_errors:
                    old_scales = section(current.get("scales", {}), "scales")
                    new_scales = section(data.get("scales", {}), "scales")
                    old_profiles = section(current.get("profiles", {}), "profiles")
                    for key, reason in settings.disabled_scale_errors.items():
                        if key in reviewed_disabled:
                            continue
                        entry = section(new_scales[key], key)
                        profile = entry.get("profile")
                        removed = (
                            isinstance(profile, str)
                            and profile in old_profiles
                            and profile not in settings.profiles
                        )
                        if entry != old_scales.get(key) or removed:
                            raise ValueError(
                                f"Исправьте отключённые весы «{key}». {reason}"
                            )
                previous = credential_refs(current)
                if previous.intersection(pending):
                    raise ValueError(
                        "Для новых учётных данных требуется новый идентификатор."
                    )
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
                except (OSError, ValueError) as error:
                    if not self._remove_secrets(created):
                        error.add_note(CLEANUP_WARNING)
                    raise
                if not self._remove_secrets(previous - required):
                    return CLEANUP_WARNING
                return None
        except Timeout:
            raise ValueError(
                "Не удалось сохранить настройки: настройки заняты другим процессом."
            ) from None

    def _remove_secrets(self, keys: Iterable[str]) -> bool:
        """Только под блокировкой настроек, пока ссылки гарантированно свободны."""
        complete = True
        for key in keys:
            service = f"{VAULT_SERVICE}:{key}"
            try:
                self.vault.delete_password(service, "local")
            except Exception:
                # Отсутствие записи уже соответствует требуемому результату.
                try:
                    missing = self.vault.get_password(service, "local") is None
                except Exception:
                    # Отказ чтения не позволяет подтвердить удаление.
                    missing = False
                if not missing:
                    complete = False
        return complete

    def _admin_lock(self) -> FileLock:
        return FileLock(
            self.admin_path.with_name("admin.lock"), timeout=ADMIN_LOCK_TIMEOUT
        )

    @staticmethod
    def _validate_new_admin_password(password: str) -> None:
        if not isinstance(password, str) or len(password) < 8 or len(password) > 128:
            raise ValueError("Пароль настройки должен содержать от 8 до 128 символов.")

    def _read_admin(self) -> dict[str, object]:
        try:
            text = self.admin_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ValueError(
                "Локальные данные входа в настройки отсутствуют."
            ) from None
        except OSError:
            raise ValueError(
                "Не удалось прочитать локальные данные входа в настройки."
            ) from None
        except UnicodeError:
            raise ValueError(DAMAGED_ADMIN) from None
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError(DAMAGED_ADMIN) from None
        if not isinstance(data, dict):
            raise ValueError(DAMAGED_ADMIN)
        return data

    @staticmethod
    def _admin_credentials(
        data: Mapping[str, object], *, recovery: bool = False
    ) -> tuple[bytes, str]:
        prefix = "recovery_" if recovery else ""
        message = INVALID_RECOVERY_CODE if recovery else DAMAGED_ADMIN
        salt = data.get(f"{prefix}salt")
        digest = data.get(f"{prefix}hash")
        if not isinstance(salt, str) or not isinstance(digest, str):
            raise ValueError(message)
        try:
            salt_bytes = bytes.fromhex(salt)
            digest_bytes = bytes.fromhex(digest)
        except ValueError:
            raise ValueError(message) from None
        if len(salt_bytes) != 16 or len(digest_bytes) != 64:
            raise ValueError(message)
        return salt_bytes, digest_bytes.hex()

    def _admin_password_matches(
        self, data: Mapping[str, object], password: str
    ) -> bool:
        salt, digest = self._admin_credentials(data)
        if not isinstance(password, str) or len(password) > 128:
            return False
        return hmac.compare_digest(password_hash(password, salt), digest)

    def set_admin_password(self, password: str) -> None:
        self._validate_new_admin_password(password)
        salt = secrets.token_bytes(16)
        try:
            with self._admin_lock():
                # An authorised password change also revokes any recovery code.
                write_json(
                    self.admin_path,
                    {"salt": salt.hex(), "hash": password_hash(password, salt)},
                )
        except Timeout:
            raise ValueError(
                "Не удалось изменить пароль: настройки заняты другим процессом."
            ) from None

    def check_admin_password(self, password: str) -> bool:
        return self._admin_password_matches(self._read_admin(), password)

    def issue_admin_recovery_code(self, current_password: str) -> str:
        code = new_recovery_code()
        normalized = normalize_recovery_code(code)
        try:
            with self._admin_lock():
                data = self._read_admin()
                if not self._admin_password_matches(data, current_password):
                    raise ValueError("Неверный пароль настроек.")
                salt = secrets.token_bytes(16)
                # Replace any previous verifier so only the latest code is valid.
                data["recovery_salt"] = salt.hex()
                data["recovery_hash"] = recovery_hash(normalized, salt)
                write_json(self.admin_path, data)
        except Timeout:
            raise ValueError(
                "Не удалось создать код восстановления: настройки заняты."
            ) from None
        return code

    def recover_admin_password(self, code: str, new_password: str) -> None:
        normalized = normalize_recovery_code(code)
        self._validate_new_admin_password(new_password)
        if len(normalized) != RECOVERY_LENGTH or not set(normalized) <= set(
            RECOVERY_ALPHABET
        ):
            raise ValueError(INVALID_RECOVERY_CODE)
        try:
            with self._admin_lock():
                data = self._read_admin()
                # A missing or damaged password record must never be replaced.
                self._admin_credentials(data)
                salt, stored_digest = self._admin_credentials(data, recovery=True)
                if not hmac.compare_digest(
                    recovery_hash(normalized, salt), stored_digest
                ):
                    raise ValueError(INVALID_RECOVERY_CODE)
                new_salt = secrets.token_bytes(16)
                updated = {
                    key: value
                    for key, value in data.items()
                    if key not in {"recovery_salt", "recovery_hash"}
                }
                updated["salt"] = new_salt.hex()
                updated["hash"] = password_hash(new_password, new_salt)
                # Consume the code and replace the password in one atomic write.
                write_json(self.admin_path, updated)
        except Timeout:
            # Never expose whether a code exists when the store is momentarily busy.
            raise ValueError(INVALID_RECOVERY_CODE) from None


def journal_time(value: str) -> datetime | None:
    """Разобрать время одной записи, не меняя сохранённый журнал."""
    if not isinstance(value, str) or len(value) < 16 or value[10] not in "T ":
        return None
    try:
        return datetime.fromisoformat(value).astimezone()
    except (ValueError, OverflowError, OSError):
        return None


class HistoryStatus(IntEnum):
    ERROR = 0
    SUCCESS = 1
    PARTIAL = 2
    UNPROCESSED = 3


@dataclass(frozen=True)
class JournalEntry:
    completed_at: str
    name: str
    action: str
    status: int
    message: str
    diagnostics: str
    attempt: int
    target: str = ""
    source_title: str = ""
    assortment_title: str = ""


@dataclass(frozen=True)
class JournalRun:
    started_at: str
    entries: tuple[JournalEntry, ...]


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
            if "run_id" not in columns:
                # Legacy rows stay NULL: each becomes a separate one-entry run.
                database.execute("ALTER TABLE results ADD COLUMN run_id TEXT")
            if "attempt" not in columns:
                database.execute(
                    "ALTER TABLE results ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0"
                )
            if "source_title" not in columns:
                database.execute(
                    "ALTER TABLE results "
                    "ADD COLUMN source_title TEXT NOT NULL DEFAULT ''"
                )
            if "assortment_title" not in columns:
                database.execute(
                    "ALTER TABLE results "
                    "ADD COLUMN assortment_title TEXT NOT NULL DEFAULT ''"
                )
            database.execute(
                "CREATE INDEX IF NOT EXISTS results_run_id ON results(run_id)"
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

    def record(
        self,
        action: HistoryAction,
        outcome: Outcome,
        target: str,
        *,
        run_id: str | None = None,
        attempt: int = 0,
        source_title: str = "",
        assortment_title: str = "",
    ) -> None:
        completed_at = datetime.now(UTC).isoformat(timespec="seconds")
        status = HistoryStatus.ERROR
        if outcome.unprocessed:
            status = HistoryStatus.UNPROCESSED
        elif outcome.ok:
            status = HistoryStatus.PARTIAL if outcome.partial else HistoryStatus.SUCCESS
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute(
                "INSERT INTO results (completed_at, target, name, action, ok, message, "
                "diagnostics, run_id, attempt, source_title, assortment_title) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    completed_at,
                    target,
                    outcome.name,
                    action,
                    status,
                    outcome.message,
                    outcome.diagnostics,
                    run_id,
                    attempt,
                    source_title,
                    assortment_title,
                ),
            )
            self._trim(database)

    @staticmethod
    def _trim(database: sqlite3.Connection) -> None:
        """Удалять только целые запуски, даже если их записи чередуются."""
        boundary = database.execute(
            "SELECT id FROM results ORDER BY id DESC LIMIT 1 OFFSET ?",
            (HISTORY_RESULTS,),
        ).fetchone()
        if boundary is None:
            return
        (cutoff,) = boundary
        database.execute(
            """
            DELETE FROM results
            WHERE id <= ? AND (
                run_id IS NULL OR run_id NOT IN (
                    SELECT run_id FROM results WHERE id > ? AND run_id IS NOT NULL
                )
            )
            """,
            (cutoff, cutoff),
        )

    def last_successes(self) -> dict[str, str]:
        latest: dict[str, tuple[datetime, str]] = {}
        with closing(sqlite3.connect(self.path)) as database:
            for target, raw in database.execute(
                "SELECT target, completed_at FROM results WHERE action = 'sync' AND ok = 1"
            ):
                timestamp = journal_time(raw)
                if timestamp is not None and (
                    target not in latest or timestamp > latest[target][0]
                ):
                    latest[target] = timestamp, raw
        return {target: raw for target, (_, raw) in latest.items()}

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

    def recent_runs(self) -> list[JournalRun]:
        """Return recent runs, newest activity first, entries in insertion order."""
        with closing(sqlite3.connect(self.path)) as database:
            rows = list(
                database.execute(
                    """
                    WITH run_keys AS (
                        SELECT CASE
                                   WHEN run_id IS NULL THEN 'row:' || id
                                   ELSE 'run:' || run_id
                               END AS run_key,
                               MAX(id) AS last_id
                        FROM results
                        GROUP BY run_key
                        ORDER BY last_id DESC
                        LIMIT ?
                    )
                    SELECT k.run_key, k.last_id, r.completed_at, r.name, r.action,
                           r.ok, r.message, r.diagnostics, r.attempt, r.target,
                           r.source_title, r.assortment_title
                    FROM results AS r
                    JOIN run_keys AS k
                      ON CASE
                             WHEN r.run_id IS NULL THEN 'row:' || r.id
                             ELSE 'run:' || r.run_id
                         END = k.run_key
                    ORDER BY r.id
                    """,
                    (HISTORY_RUNS,),
                )
            )
        grouped: dict[str, tuple[int, list[JournalEntry]]] = {}
        for run_key, last_id, *values in rows:
            grouped.setdefault(run_key, (last_id, []))[1].append(JournalEntry(*values))
        ordered = sorted(grouped.values(), key=lambda item: item[0], reverse=True)
        return [
            JournalRun(entries[0].completed_at, tuple(entries))
            for _, entries in ordered
        ]
