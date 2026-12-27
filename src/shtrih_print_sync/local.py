"""Совместимый интерфейс локальных настроек и журнала."""

from collections.abc import Mapping
from pathlib import Path

from .application.history import HistoryStatus as HistoryStatus
from .application.history import JournalEntry as JournalEntry
from .application.history import JournalRun as JournalRun
from .application.history import journal_time as journal_time
from .application.results import HistoryAction as HistoryAction
from .application.results import Outcome as Outcome
from .application.results import OutcomeStatus as OutcomeStatus
from .infrastructure.storage.admin_access import (
    ADMIN_LOCK_TIMEOUT as ADMIN_LOCK_TIMEOUT,
)
from .infrastructure.storage.admin_access import DAMAGED_ADMIN as DAMAGED_ADMIN
from .infrastructure.storage.admin_access import (
    INVALID_RECOVERY_CODE as INVALID_RECOVERY_CODE,
)
from .infrastructure.storage.admin_access import RECOVERY_ALPHABET as RECOVERY_ALPHABET
from .infrastructure.storage.admin_access import RECOVERY_GROUP as RECOVERY_GROUP
from .infrastructure.storage.admin_access import RECOVERY_LENGTH as RECOVERY_LENGTH
from .infrastructure.storage.admin_access import AdminAccess
from .infrastructure.storage.admin_access import new_recovery_code as new_recovery_code
from .infrastructure.storage.admin_access import (
    normalize_recovery_code as normalize_recovery_code,
)
from .infrastructure.storage.admin_access import password_hash as password_hash
from .infrastructure.storage.admin_access import recovery_hash as recovery_hash
from .infrastructure.storage.credentials import CLEANUP_WARNING as CLEANUP_WARNING
from .infrastructure.storage.credentials import VAULT_SERVICE as VAULT_SERVICE
from .infrastructure.storage.credentials import WindowsCredentials
from .infrastructure.storage.credentials import WinVaultKeyring as WinVaultKeyring
from .infrastructure.storage.files import write_json as write_json
from .infrastructure.storage.history import HISTORY_RESULTS as HISTORY_RESULTS
from .infrastructure.storage.history import HISTORY_RUNS as HISTORY_RUNS
from .infrastructure.storage.history import History as SQLiteHistory
from .infrastructure.storage.settings import (
    SETTINGS_LOCK_TIMEOUT as SETTINGS_LOCK_TIMEOUT,
)
from .infrastructure.storage.settings import SettingsStore
from .infrastructure.storage.settings import credential_refs as credential_refs


def _write(path: Path, data: Mapping[str, object]) -> None:
    # Подмена local.write_json должна действовать и для уже открытых настроек.
    write_json(path, data)


class LocalSettings(SettingsStore):
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.vault = WinVaultKeyring()
        super().__init__(
            directory / "settings.json", WindowsCredentials(self.vault), writer=_write
        )
        self.admin_path = directory / "admin.json"
        self._admin = AdminAccess(self.admin_path, writer=_write)

    def set_admin_password(self, password: str) -> None:
        self._admin.set_admin_password(password)

    def check_admin_password(self, password: str) -> bool:
        return self._admin.check_admin_password(password)

    def issue_admin_recovery_code(self, current_password: str) -> str:
        return self._admin.issue_admin_recovery_code(current_password)

    def recover_admin_password(self, code: str, new_password: str) -> None:
        self._admin.recover_admin_password(code, new_password)


class History(SQLiteHistory):
    def __init__(self, path: Path) -> None:
        super().__init__(path, results_limit=HISTORY_RESULTS, runs_limit=HISTORY_RUNS)
