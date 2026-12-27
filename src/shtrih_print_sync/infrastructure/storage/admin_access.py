"""Локальный пароль администратора и одноразовый код восстановления."""

import hashlib
import hmac
import json
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path

from filelock import FileLock, Timeout

from .files import write_json

ADMIN_LOCK_TIMEOUT = 1.0
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_LENGTH = 28
RECOVERY_GROUP = 4
INVALID_RECOVERY_CODE = "Неверный или использованный код восстановления."
DAMAGED_ADMIN = "Локальные данные входа в настройки повреждены."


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


class AdminAccess:
    def __init__(
        self,
        path: Path,
        *,
        writer: Callable[[Path, Mapping[str, object]], None] = write_json,
    ) -> None:
        self.admin_path = path
        self._write = writer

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
                self._write(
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
                self._write(self.admin_path, data)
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
                self._write(self.admin_path, updated)
        except Timeout:
            # Never expose whether a code exists when the store is momentarily busy.
            raise ValueError(INVALID_RECOVERY_CODE) from None
