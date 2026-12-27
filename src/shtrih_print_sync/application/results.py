"""Результаты обмена, независимые от интерфейса и клиентов устройств."""

from dataclasses import dataclass
from enum import IntEnum
from typing import Literal

from ..domain.catalog import CatalogIssue, CatalogResult, CatalogSummary, Product

type Action = Literal["check", "sync"]
type HistoryAction = Literal["check", "sync", "prepare"]


class OutcomeStatus(IntEnum):
    """Значения совместимы с существующей колонкой results.ok в SQLite."""

    ERROR = 0
    SUCCESS = 1
    PARTIAL = 2
    UNPROCESSED = 3


@dataclass(frozen=True)
class Outcome:
    key: str
    name: str
    status: OutcomeStatus
    message: str
    diagnostics: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.status, OutcomeStatus):
            raise TypeError("Ожидается статус OutcomeStatus.")

    @property
    def ok(self) -> bool:
        return self.status in (OutcomeStatus.SUCCESS, OutcomeStatus.PARTIAL)

    @property
    def partial(self) -> bool:
        return self.status is OutcomeStatus.PARTIAL

    @property
    def unprocessed(self) -> bool:
        return self.status is OutcomeStatus.UNPROCESSED


@dataclass(frozen=True)
class PreparationError:
    stage: Literal["source", "session", "catalog", "prepare"]
    source_id: str
    profile: str
    message: str


type PreparationResult = CatalogResult | PreparationError


def catalog_status(result: PreparationResult) -> OutcomeStatus:
    if isinstance(result, PreparationError):
        return OutcomeStatus.ERROR
    return OutcomeStatus.PARTIAL if result.skipped else OutcomeStatus.SUCCESS


type WritePlanStatus = Literal["new", "changed", "unchanged", "conflict"]


@dataclass(frozen=True)
class WritePlanEntry:
    product: Product
    status: WritePlanStatus
    previous_price: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class ScaleProgress:
    key: str
    message: str
    index: int
    total: int


@dataclass(frozen=True)
class ScalePlanOutcome:
    key: str
    name: str
    entries: tuple[WritePlanEntry, ...] = ()
    skipped: tuple[str, ...] = ()
    error: str = ""
    source_title: str = ""
    assortment_title: str = ""
    price_kind_title: str = ""
    excluded: tuple[str, ...] = ()
    inactive_exclusions: int = 0
    issues: tuple[CatalogIssue, ...] = ()
    price_periods: tuple[tuple[int, str], ...] = ()
    zero_price_count: int | None = None

    @property
    def summary(self) -> CatalogSummary:
        zeros = self.zero_price_count
        if zeros is None:
            zeros = sum(entry.product.price_kopecks == 0 for entry in self.entries)
        return CatalogSummary.build(
            zeros, self.skipped, self.excluded, self.inactive_exclusions, self.issues
        )

    @property
    def ok(self) -> bool:
        return not self.error and all(
            entry.status != "conflict" for entry in self.entries
        )


@dataclass(frozen=True)
class UploadResult:
    """Подтверждены совпавшие и сверенные, записаны сверенные и принятые."""

    confirmed: int
    written: int
    accepted: int = 0
    partial: int = 0
    unknown: int = 0
    not_sent: int = 0
    failed: int = 0
    verified_lines: int = 0
    accepted_lines: int = 0
    total_lines: int = 0

    @property
    def verified(self) -> int:
        return self.written - self.accepted

    @property
    def matched(self) -> int:
        return self.confirmed - self.verified
