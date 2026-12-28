"""Подготовить план без записи на устройство."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from ..domain.catalog import CatalogResult
from .results import (
    PreparationError,
    PreparationResult,
    ScalePlanOutcome,
    WritePlanEntry,
)


@dataclass(frozen=True)
class ComparisonError:
    message: str


def plan_device(
    plan: ScalePlanOutcome,
    catalog: PreparationResult | None,
    compare: Callable[[CatalogResult], tuple[WritePlanEntry, ...] | ComparisonError],
) -> ScalePlanOutcome:
    if catalog is None:
        return replace(plan, error="1С: Ассортимент не подготовлен.")
    if isinstance(catalog, PreparationError):
        return replace(plan, error=f"1С: {catalog.message}")
    plan = replace(
        plan,
        skipped=tuple(catalog.skipped),
        excluded=catalog.excluded,
        inactive_exclusions=catalog.inactive_exclusions,
        issues=catalog.issues,
        price_periods=catalog.price_periods,
        zero_price_count=catalog.zero_price_count,
    )
    entries = compare(catalog)
    if isinstance(entries, ComparisonError):
        return replace(plan, error=entries.message or "Не удалось сравнить товары.")
    return replace(plan, entries=entries)
