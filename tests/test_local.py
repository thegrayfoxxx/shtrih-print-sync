from pathlib import Path

import pytest

from shtrih_print_sync.local import LocalSettings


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
