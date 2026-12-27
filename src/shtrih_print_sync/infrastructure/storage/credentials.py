"""Доступ к локальным учётным данным Windows."""

from collections.abc import Iterable

from keyring.backends.Windows import WinVaultKeyring

VAULT_SERVICE = "shtrih-print-sync"
CLEANUP_WARNING = (
    "Не удалось удалить все неиспользуемые учётные данные Windows. "
    "Обратитесь к администратору."
)


class WindowsCredentials:
    def __init__(self, vault: WinVaultKeyring) -> None:
        self.vault = vault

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

    def set_secret(self, key: str, value: str) -> None:
        try:
            self.vault.set_password(f"{VAULT_SERVICE}:{key}", "local", value)
        except Exception:
            raise ValueError("Не удалось сохранить учётные данные Windows.") from None

    def remove_secrets(self, keys: Iterable[str]) -> bool:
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
