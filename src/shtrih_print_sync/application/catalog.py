"""Сборка каталога из карточек, назначений УНФ и цен на заданную дату."""

from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Protocol

from ..domain.catalog import CatalogIssue, CatalogResult
from ..domain.groups import catalog_entries, check_selected_products
from ..domain.pricing import price_period, select_prices
from ..domain.products import validate_products
from ..domain.settings import MultipleSku, Prices, Profile
from ..domain.timezones import iana_timezone
from ..domain.unf import assigned_codes, index_skus, sku_codes, wrong_price_units
from ..domain.values import Row


class CatalogTrace(Protocol):
    def note(self, label: str, *, level: str = "INFO") -> None: ...
    def step(self, label: str) -> AbstractContextManager[None]: ...


class CatalogSource(Protocol):
    async def products(self, profile: Profile) -> list[Row]: ...
    async def rules(self, rule: str) -> list[Row]: ...
    async def skus(self, product_keys: Sequence[str]) -> list[Row]: ...
    async def assignments(self, rule: str, skus: Sequence[int]) -> list[Row]: ...
    async def price_rows(
        self, source: Prices, names: Mapping[str, object]
    ) -> list[Row]: ...
    async def units(self) -> list[Row]: ...
    def is_unf(self, entity: str) -> bool: ...
    @property
    def unit_type(self) -> str: ...


async def read_unf_codes(
    db: CatalogSource,
    names: Mapping[str, str],
    rule: str,
    *,
    fixed: bool,
    multiple_sku: MultipleSku = MultipleSku.ASSIGNED,
) -> tuple[dict[str, tuple[int, int]], list[CatalogIssue]]:
    if not await db.rules(rule):
        raise ValueError("Выбранное правило обмена для весов не найдено или удалено.")
    skus = await db.skus(list(names))

    index = index_skus(skus, names, multiple_sku)
    assignments = await db.assignments(rule, list(index.by_sku))
    return assigned_codes(index, assignments, names, fixed=fixed)


async def read_prices(
    db: CatalogSource,
    source: Prices,
    names: Mapping[str, object],
    *,
    timezone: str | None = None,
    cutoff: datetime | None = None,
    issues: list[CatalogIssue] | None = None,
    future_only: set[str] | None = None,
    effective_periods: dict[str, datetime] | None = None,
) -> tuple[dict[str, object], set[str]]:
    rows = await db.price_rows(source, names)
    unf = db.is_unf(source.entity)
    latest, periods, future, problems = select_prices(
        rows,
        source,
        names,
        unf=unf,
        parse_period=partial(price_period, timezone=timezone, zone_for=iana_timezone),
        cutoff=cutoff if cutoff is not None else datetime.now(UTC),
        collect_issues=issues is not None,
    )
    if issues is not None:
        issues.extend(problems)
    if future_only is not None:
        future_only.update(future)
    wrong_units: set[str] = set()
    if unf and latest:
        wrong_units = wrong_price_units(latest, await db.units(), db.unit_type)
        if wrong_units and not source.skip_wrong_unit and issues is None:
            examples = ", ".join(sorted(str(names[key]) for key in wrong_units)[:5])
            raise ValueError(
                f"Цена указана не за килограмм у товаров "
                f"({len(wrong_units)}): {examples}."
            )
    if future_only is not None:
        future_only.difference_update(latest)
    if effective_periods is not None:
        effective_periods.update(periods)
    return {key: row[source.value] for key, row in latest.items()}, wrong_units


async def read_catalog_products(
    db: CatalogSource, profile: Profile, issues: list[CatalogIssue]
) -> list[Row]:
    rows = await db.products(profile)
    if profile.selected_products is not None:
        issues.extend(check_selected_products(rows, profile.selected_products))
    return rows


async def read_catalog(
    db: CatalogSource,
    profile: Profile,
    *,
    trace: CatalogTrace | None = None,
    timezone: str | None = None,
    cutoff: datetime | None = None,
) -> CatalogResult:
    issues: list[CatalogIssue] = []

    def step(label: str) -> AbstractContextManager[None]:
        return trace.step(label) if trace is not None else nullcontext()

    with step("Чтение номенклатуры"):
        rows = await read_catalog_products(db, profile, issues)

    unf_price = profile.prices is not None and db.is_unf(profile.prices.entity)

    entries, excluded, total, key_issues = catalog_entries(
        rows, profile, unf_price=unf_price
    )
    issues.extend(key_issues)
    codes: dict[str, tuple[int, int]] = {}
    if profile.sku_as_plu and entries:
        with step("Чтение SKU"):
            names = {key: str(row.get(profile.name) or "") for key, row in entries}
            codes, sku_issues = sku_codes(
                await db.skus(list(names)), names, profile.missing_sku
            )
            issues.extend(sku_issues)
    elif profile.exchange_rule and entries:
        with step("Чтение ПЛУ по правилу обмена"):
            codes, exchange_issues = await read_unf_codes(
                db,
                {key: str(row.get(profile.name) or "") for key, row in entries},
                profile.exchange_rule,
                fixed=profile.selected_products is not None,
                multiple_sku=profile.multiple_sku,
            )
            issues.extend(exchange_issues)
    prices: dict[str, object] = {}
    wrong_units: set[str] = set()
    future_only: set[str] = set()
    effective_periods: dict[str, datetime] = {}
    price_names = {
        key: row.get(profile.name)
        for key, row in entries
        if not (profile.sku_as_plu or profile.exchange_rule) or key in codes
    }
    if profile.prices and price_names:
        with step("Чтение и сопоставление цен"):
            prices, wrong_units = await read_prices(
                db,
                profile.prices,
                price_names,
                timezone=timezone,
                cutoff=cutoff,
                issues=issues,
                future_only=future_only,
                effective_periods=effective_periods,
            )

    with step("Проверка ассортимента"):
        result = validate_products(
            profile,
            entries,
            codes,
            prices,
            wrong_units,
            issues=issues,
            total=len(profile.selected_products)
            if profile.selected_products is not None
            else total,
            future_only=future_only,
            effective_periods=effective_periods,
        )
        result = replace(
            result,
            excluded=tuple(excluded.values()),
            inactive_exclusions=len(profile.excluded_products) - len(excluded),
        )
    if trace:
        trace.note(f"Готово товаров: {len(result.products)}.")
        if result.skipped:
            trace.note(f"Пропущено товаров: {len(result.skipped)}.", level="WARNING")
        for issue in result.issues:
            trace.note(issue.message(), level="WARNING")
    return result
