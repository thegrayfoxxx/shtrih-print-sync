import json
import re
import threading
from pathlib import Path

import pytest

from shtrih_print_sync.infrastructure.storage.admin_access import (
    INVALID_RECOVERY_CODE,
    normalize_recovery_code,
)
from shtrih_print_sync.infrastructure.storage.local import LocalSettings

PASSWORD = "test-password"
NEW_PASSWORD = "new-test-password"


class Vault:
    def get_password(self, service: str, username: str) -> str | None:
        return None

    def set_password(self, service: str, username: str, value: str) -> None:
        pass

    def delete_password(self, service: str, username: str) -> None:
        pass


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalSettings:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", Vault
    )
    return LocalSettings(tmp_path)


def admin_payload(storage: LocalSettings) -> dict[str, object]:
    return json.loads(storage.admin_path.read_text(encoding="utf-8"))


def test_failed_recovery_write_keeps_code_and_password(
    storage: LocalSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)
    before = storage.admin_path.read_bytes()

    def reject(path: Path, data: object) -> None:
        assert path == storage.admin_path
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(storage._admin, "_write", reject)
        with pytest.raises(OSError, match="disk full"):
            storage.recover_admin_password(code, NEW_PASSWORD)

    assert storage.admin_path.read_bytes() == before
    assert storage.check_admin_password(PASSWORD)
    storage.recover_admin_password(code, NEW_PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)


def test_issued_code_is_copyable_and_only_the_latest_one_is_valid(
    storage: LocalSettings,
) -> None:
    storage.set_admin_password(PASSWORD)

    first = storage.issue_admin_recovery_code(PASSWORD)
    first_payload = admin_payload(storage)
    second = storage.issue_admin_recovery_code(PASSWORD)
    second_payload = admin_payload(storage)

    assert re.fullmatch(r"(?:[A-Z2-9]{4}-){6}[A-Z2-9]{4}", first)
    assert len(normalize_recovery_code(first)) >= 26
    assert not set(normalize_recovery_code(first)) & set("IO01")
    assert first != second
    assert first not in storage.admin_path.read_text(encoding="utf-8")
    assert normalize_recovery_code(first) not in storage.admin_path.read_text(
        encoding="utf-8"
    )
    assert set(first_payload) == {"salt", "hash", "recovery_salt", "recovery_hash"}
    assert first_payload["recovery_salt"] != second_payload["recovery_salt"]
    assert first_payload["recovery_hash"] != second_payload["recovery_hash"]

    with pytest.raises(ValueError, match=INVALID_RECOVERY_CODE):
        storage.recover_admin_password(first, NEW_PASSWORD)
    assert storage.check_admin_password(PASSWORD)
    assert not storage.check_admin_password(NEW_PASSWORD)

    storage.recover_admin_password(second, NEW_PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)
    assert not storage.check_admin_password(PASSWORD)


def test_issue_requires_the_current_password_and_does_not_mutate_on_failure(
    storage: LocalSettings,
) -> None:
    storage.set_admin_password(PASSWORD)
    before = storage.admin_path.read_bytes()

    with pytest.raises(ValueError, match="Неверный пароль настроек"):
        storage.issue_admin_recovery_code("wrong-password")
    with pytest.raises(ValueError, match="Неверный пароль настроек"):
        storage.issue_admin_recovery_code("")

    assert storage.admin_path.read_bytes() == before
    assert set(admin_payload(storage)) == {"salt", "hash"}


def test_invalid_code_does_not_consume_the_valid_code(storage: LocalSettings) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)
    before = storage.admin_path.read_text(encoding="utf-8")
    normalized = normalize_recovery_code(code)
    replacement = "A" if normalized[0] != "A" else "B"
    wrong = replacement + normalized[1:]

    with pytest.raises(ValueError, match=INVALID_RECOVERY_CODE):
        storage.recover_admin_password(wrong, NEW_PASSWORD)

    assert storage.admin_path.read_text(encoding="utf-8") == before
    assert storage.check_admin_password(PASSWORD)
    storage.recover_admin_password(code, NEW_PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)


def test_invalid_new_password_does_not_consume_the_code(
    storage: LocalSettings,
) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)
    before = storage.admin_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="от 8 до 128"):
        storage.recover_admin_password(code, "short")

    assert storage.admin_path.read_text(encoding="utf-8") == before
    storage.recover_admin_password(code, NEW_PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)


def test_failed_issue_keeps_the_previous_code_valid(storage: LocalSettings) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)

    with pytest.raises(ValueError, match="Неверный пароль настроек"):
        storage.issue_admin_recovery_code("wrong-password")

    storage.recover_admin_password(code, NEW_PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)


def test_recovery_accepts_lowercase_without_separators_and_consumes_code(
    storage: LocalSettings,
) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)

    storage.recover_admin_password(f" {code.lower().replace('-', ' ')} ", NEW_PASSWORD)

    payload = admin_payload(storage)
    assert set(payload) == {"salt", "hash"}
    assert storage.check_admin_password(NEW_PASSWORD)
    assert not storage.check_admin_password(PASSWORD)
    with pytest.raises(ValueError, match=INVALID_RECOVERY_CODE):
        storage.recover_admin_password(code, PASSWORD)
    assert storage.check_admin_password(NEW_PASSWORD)


def test_authorised_password_change_revokes_the_recovery_code(
    storage: LocalSettings,
) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)

    storage.set_admin_password(NEW_PASSWORD)

    assert set(admin_payload(storage)) == {"salt", "hash"}
    with pytest.raises(ValueError, match=INVALID_RECOVERY_CODE):
        storage.recover_admin_password(code, "another-password")
    assert storage.check_admin_password(NEW_PASSWORD)


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "",
        "not json",
        "null",
        "[]",
        "{}",
        '{"salt": "", "hash": ""}',
        '{"salt": "00", "hash": "deadbeef"}',
        (
            '{"salt": "00", "hash": "deadbeef", '
            '"recovery_salt": "00", "recovery_hash": "deadbeef"}'
        ),
    ],
)
def test_missing_empty_or_damaged_admin_file_cannot_reset_password(
    storage: LocalSettings, contents: str | None
) -> None:
    if contents is not None:
        storage.admin_path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError):
        storage.recover_admin_password("A" * 28, NEW_PASSWORD)
    with pytest.raises(ValueError):
        storage.issue_admin_recovery_code(PASSWORD)

    if contents is None:
        assert not storage.admin_path.exists()
    else:
        assert storage.admin_path.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize("field", ["hash", "recovery_hash"])
def test_damaged_verifier_does_not_allow_recovery(
    storage: LocalSettings, field: str
) -> None:
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)
    payload = admin_payload(storage)
    payload[field] = "неверный хэш"
    before = json.dumps(payload)
    storage.admin_path.write_text(before, encoding="utf-8")
    with pytest.raises(ValueError):
        storage.recover_admin_password(code, NEW_PASSWORD)
    assert storage.admin_path.read_text(encoding="utf-8") == before


def test_legacy_admin_file_can_issue_and_recover(tmp_path: Path) -> None:
    storage = LocalSettings(tmp_path)
    storage.set_admin_password(PASSWORD)
    assert set(admin_payload(storage)) == {"salt", "hash"}

    code = storage.issue_admin_recovery_code(PASSWORD)
    storage.recover_admin_password(code, NEW_PASSWORD)

    assert storage.check_admin_password(NEW_PASSWORD)


def test_concurrent_recovery_cannot_consume_the_same_code_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.storage.local.WinVaultKeyring", Vault
    )
    storage = LocalSettings(tmp_path)
    storage.set_admin_password(PASSWORD)
    code = storage.issue_admin_recovery_code(PASSWORD)
    barrier = threading.Barrier(2)
    results: list[str] = []
    results_lock = threading.Lock()

    def attempt(password: str) -> None:
        candidate = LocalSettings(tmp_path)
        barrier.wait()
        try:
            candidate.recover_admin_password(code, password)
        except ValueError:
            result = "rejected"
        else:
            result = "accepted"
        with results_lock:
            results.append(result)

    threads = [
        threading.Thread(target=attempt, args=(NEW_PASSWORD,)),
        threading.Thread(target=attempt, args=("other-password",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == ["accepted", "rejected"]
    assert storage.check_admin_password(NEW_PASSWORD) or storage.check_admin_password(
        "other-password"
    )
    with pytest.raises(ValueError, match=INVALID_RECOVERY_CODE):
        storage.recover_admin_password(code, "third-password")
