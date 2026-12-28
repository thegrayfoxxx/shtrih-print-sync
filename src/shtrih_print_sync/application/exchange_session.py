"""Снимок цен и попытки одного запуска выгрузки."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from time import monotonic
from typing import Literal
from uuid import uuid4

from ..domain.catalog import CatalogResult
from .results import Outcome, OutcomeStatus, PreparationError, PreparationResult

PREPARED_MAX_AGE_SECONDS = 600


class ExchangeSession:
    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        self.prepared: dict[str, PreparationResult] | None = None
        self.prepared_keys: list[str] = []
        self.snapshot_keys: list[str] = []
        self.snapshot_read_at: datetime | None = None
        self.snapshot_deadline = 0.0
        self.retry_keys: list[str] = []
        self.active_keys: list[str] = []
        self.outcomes: dict[str, Outcome] = {}
        self.checks: dict[str, Outcome] = {}
        self.upload_run_id: str | None = None
        self.check_run_id: str | None = None
        self.upload_attempt = 0
        self._profiles: dict[str, str] = {}
        self._active: Literal["prepare", "upload", "check"] | None = None

    def begin(self, keys: list[str]) -> None:
        if self._active or not keys or len(set(keys)) != len(keys):
            raise ValueError("Невозможно начать подготовку.")
        self.reset()
        self._active = "prepare"
        self.snapshot_keys = keys.copy()
        self.active_keys = keys.copy()
        self.upload_run_id = uuid4().hex
        self.snapshot_read_at = datetime.now(UTC)
        self.snapshot_deadline = self.clock() + PREPARED_MAX_AGE_SECONDS

    def complete(
        self,
        prepared: Mapping[str, PreparationResult],
        profiles: Mapping[str, str],
        sources: Mapping[str, str],
    ) -> bool:
        """True — можно продолжить без подтверждения, если срок ещё не истёк."""
        if self._active != "prepare":
            raise ValueError("Нет ожидающей подготовки.")
        self._profiles = {key: profiles[key] for key in self.active_keys}
        self._active = None
        self.prepared = dict(prepared)
        for profile in self._profiles.values():
            if profile not in self.prepared:
                self.prepared[profile] = PreparationError(
                    "prepare",
                    sources.get(profile, ""),
                    profile,
                    "Ассортимент не подготовлен.",
                )
        self.prepared_keys = self.active_keys.copy()
        ready = self.eligible(self.active_keys)
        if not ready:
            self.prepared_keys.clear()
            self.snapshot_read_at = None
            return False
        return len(ready) == len(self.active_keys) and all(
            isinstance(result := self.catalog(key), CatalogResult)
            and not result.skipped
            for key in ready
        )

    def catalog(self, key: str) -> PreparationResult | None:
        if self.prepared is None or key not in self._profiles:
            return None
        return self.prepared.get(self._profiles[key])

    def eligible(self, selected: list[str], *, retry: bool = False) -> list[str]:
        candidates = self.retry_keys if retry else self.prepared_keys
        selected_set = set(selected)
        return [
            key
            for key in candidates
            if key in selected_set and isinstance(self.catalog(key), CatalogResult)
        ]

    def expired(self) -> bool:
        return (
            self.snapshot_read_at is not None and self.clock() >= self.snapshot_deadline
        )

    def pending_retry(self) -> tuple[str, int] | None:
        if (
            self.upload_run_id
            and not self.expired()
            and self.eligible(self.retry_keys, retry=True)
        ):
            return self.upload_run_id, self.upload_attempt
        return None

    def start_upload(self, keys: list[str], *, retry: bool = False) -> bool:
        if (
            self._active
            or self.expired()
            or not keys
            or self.eligible(keys, retry=retry) != keys
        ):
            return False
        self._active = "upload"
        if retry:
            self.upload_attempt += 1
        self.active_keys = keys.copy()
        self.retry_keys = [key for key in self.retry_keys if key not in keys]
        for key in keys:
            self.outcomes.pop(key, None)
        return True

    def begin_check(self, keys: list[str]) -> None:
        if self._active or not keys or len(set(keys)) != len(keys):
            raise ValueError("Проверка сейчас недоступна.")
        self._active = "check"
        self.check_run_id = uuid4().hex
        self.active_keys = keys.copy()
        self.checks.clear()

    def record(
        self, outcome: Outcome, *, check: bool = False, retryable: bool = True
    ) -> bool:
        results = self.checks if check else self.outcomes
        if outcome.key not in self.active_keys or outcome.key in results:
            return False
        if self._active != ("check" if check else "upload"):
            return False
        results[outcome.key] = outcome
        if not check and retryable and outcome.status is OutcomeStatus.ERROR:
            self.retry_keys.append(outcome.key)
        return True

    def finish_check(self) -> None:
        if self._active != "check":
            raise ValueError("Нет активной проверки.")
        self._active = None

    def finish_upload(self) -> None:
        if self._active != "upload":
            raise ValueError("Нет активной выгрузки.")
        self._active = None
        self.prepared_keys.clear()
