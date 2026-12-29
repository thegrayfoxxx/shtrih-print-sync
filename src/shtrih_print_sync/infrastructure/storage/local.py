"""Локальное хранилище конфигурации и доступ администратора."""

from pathlib import Path

from .admin_access import (
    AdminAccess,
)
from .credentials import (
    WindowsCredentials,
    WinVaultKeyring,
)
from .settings import SettingsStore


class LocalSettings(SettingsStore):
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.vault = WinVaultKeyring()
        super().__init__(directory / "settings.json", WindowsCredentials(self.vault))
        self.admin_path = directory / "admin.json"
        self._admin = AdminAccess(self.admin_path)

    def set_admin_password(self, password: str) -> None:
        self._admin.set_admin_password(password)

    def check_admin_password(self, password: str) -> bool:
        return self._admin.check_admin_password(password)

    def issue_admin_recovery_code(self, current_password: str) -> str:
        return self._admin.issue_admin_recovery_code(current_password)

    def recover_admin_password(self, code: str, new_password: str) -> None:
        self._admin.recover_admin_password(code, new_password)
