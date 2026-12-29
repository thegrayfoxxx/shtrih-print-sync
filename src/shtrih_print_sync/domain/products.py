from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial

from .catalog import (
    CatalogIssue,
    CatalogResult,
    CatalogValidationError,
    IssueCode,
    Product,
    validate_catalog,
)
from .labels import LABEL_NAME_LENGTH, label_description, label_lines, shelf_life_days
from .pricing import price_for_product
from .settings import MissingPrice, Profile
from .values import Row, bounded_integer


@dataclass(slots=True)
class _ProductChecks:
    """Проверки одной строки накапливают все замечания в порядке полей."""

    profile: Profile
    row: Row
    display_name: str
    reference: str
    problems: list[CatalogIssue]

    def checked[T](
        self,
        issue_code: IssueCode,
        field: str,
        value: object,
        convert: Callable[[], T],
        remedy: str,
    ) -> T | None:
        try:
            return convert()
        except ValueError as error:
            self.problems.append(
                CatalogIssue(
                    issue_code,
                    field,
                    str(error),
                    self.display_name,
                    self.reference,
                    repr(value)[:160],
                    remedy=remedy,
                )
            )
            return None

    def identifiers(
        self, assigned: tuple[int, int] | None, unassigned: bool
    ) -> tuple[int | None, int | None]:
        plu, code = None, None
        if self.profile.plu and self.profile.code:
            raw_plu, raw_code = (
                self.row.get(self.profile.plu),
                self.row.get(self.profile.code),
            )
            plu = self.checked(
                "plu_invalid",
                "ПЛУ",
                raw_plu,
                partial(bounded_integer, raw_plu, "ПЛУ", 65535),
                "Исправьте ПЛУ в 1С или проверьте сопоставление полей.",
            )
            code = self.checked(
                "item_code_invalid",
                "Код для этикетки",
                raw_code,
                partial(bounded_integer, raw_code, "Код товара", 999999),
                "Проверьте код, по которому РМК распознаёт товар.",
            )
        elif assigned is not None:
            plu, code = assigned
        elif not unassigned:
            self.problems.append(
                CatalogIssue(
                    "sku_missing",
                    "SKU",
                    "Не найден SKU без характеристики и партии.",
                    self.display_name,
                    self.reference,
                    remedy="Проверьте назначение SKU в 1С.",
                )
            )
        return plu, code

    def label_name(self, name: str, plu: int | None, code: int | None) -> str:
        label_name = name
        if not name:
            self.problems.append(
                CatalogIssue(
                    "name_missing",
                    "Название",
                    "Не указано наименование.",
                    self.display_name,
                    self.reference,
                    remedy="Заполните название в карточке 1С.",
                )
            )
        else:
            if self.profile.shorten_names and len(name) > LABEL_NAME_LENGTH:
                label_name = name[: LABEL_NAME_LENGTH - 3].rstrip() + "..."
                self.problems.append(
                    CatalogIssue(
                        "name_shortened",
                        "Название",
                        f"На этикетке: «{label_name}».",
                        self.display_name,
                        self.reference,
                        action="warning",
                    )
                )
            self.checked(
                "name_invalid",
                "Название",
                name,
                partial(label_lines, Product(plu or 0, code or 0, label_name, 0)),
                "Проверьте символы и длину названия для этикетки.",
            )

        return label_name

    def price(
        self,
        price: object,
        plu: int | None,
        wrong_unit: bool,
        future_only: bool,
        skipped: list[str],
    ) -> int | None:
        price_kopecks = None
        checked_price = self.checked(
            "price_invalid",
            "Цена за кг",
            price,
            partial(
                price_for_product,
                self.profile,
                price,
                wrong_unit,
                future_only,
            ),
            "Проверьте актуальную цену, её единицу и правила выгрузки.",
        )
        if checked_price is not None:
            price_kopecks, reason = checked_price
            if reason:
                skipped.append(f"ПЛУ {plu} «{self.display_name}»: {reason}")
                self.problems.append(
                    CatalogIssue(
                        "price_skipped",
                        "Цена за кг",
                        f"{reason.capitalize()}.",
                        self.display_name,
                        self.reference,
                        action="skip",
                        plu=plu,
                    )
                )
            elif self.profile.missing_price is MissingPrice.ZERO and (
                price is None or (isinstance(price, str) and not price.strip())
            ):
                self.problems.append(
                    CatalogIssue(
                        "price_zero_substitution",
                        "Цена за кг",
                        "Цена отсутствует: по прежнему правилу будет записано 0,00 ₽/кг.",
                        self.display_name,
                        self.reference,
                        action="warning",
                        plu=plu,
                    )
                )

        return price_kopecks

    def shelf_life(self) -> int | None:
        shelf_life = self.checked(
            "shelf_life_invalid",
            "Срок годности",
            (
                self.row.get(self.profile.shelf_life_field or ""),
                self.row.get(self.profile.shelf_life_unit_field or ""),
            ),
            partial(shelf_life_days, self.profile, self.row),
            "Проверьте срок и единицу измерения в карточке или сопоставлении 1С.",
        )
        unit = (
            self.row.get(self.profile.shelf_life_unit_field)
            if self.profile.shelf_life_unit_field
            else self.profile.shelf_life_unit
        )
        if shelf_life and unit in ("Месяц", "months"):
            self.problems.append(
                CatalogIssue(
                    "shelf_life_months_converted",
                    "Срок годности",
                    f"{self.row.get(self.profile.shelf_life_field or '')} мес. → {shelf_life} дн.",
                    self.display_name,
                    self.reference,
                    action="warning",
                )
            )
        return shelf_life

    def description(self) -> str | None:
        description = None
        description_field = self.profile.description_field
        if description_field and description_field in self.row:
            raw_description = self.row[description_field]
            description = self.checked(
                "description_invalid",
                "Описание",
                raw_description,
                partial(label_description, raw_description),
                "Выберите текстовое поле или исправьте описание в 1С.",
            )
        return description


def validate_products(
    profile: Profile,
    entries: Sequence[tuple[str, Row]],
    codes: dict[str, tuple[int, int]],
    prices: dict[str, object],
    wrong_units: set[str],
    *,
    issues: list[CatalogIssue] | None = None,
    total: int | None = None,
    future_only: set[str] | None = None,
    effective_periods: Mapping[str, datetime] | None = None,
) -> CatalogResult:
    products: list[Product] = []
    price_periods: list[tuple[int, str]] = []
    problems = list(issues or ())
    skipped = [
        f"«{issue.product}»: нет назначения ПЛУ в правиле УНФ."
        if issue.code == "exchange_plu_missing"
        else issue.message()
        for issue in problems
        if issue.action == "skip"
    ]
    unassigned = {
        issue.product_key
        for issue in problems
        if issue.category == "assignment" and issue.action != "warning"
    }
    skipped_assignments = {
        issue.product_key
        for issue in problems
        if issue.action == "skip" and issue.category == "assignment"
    }
    price_problem_keys = {
        issue.product_key for issue in problems if issue.category == "price"
    }
    identifiers: dict[tuple[str, int], list[str]] = {}
    for number, (key, row) in enumerate(entries, start=1):
        if key in skipped_assignments:
            continue
        raw_name = row.get(profile.name)
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        reference = str(row.get("Ref_Key") or key)
        display_name = name or f"№{number}"

        checks = _ProductChecks(profile, row, display_name, reference, problems)
        before = len(problems)
        plu, code = checks.identifiers(codes.get(key), key in unassigned)
        for field, value in (("ПЛУ", plu), ("Код товара", code)):
            if value is not None:
                label = f"{display_name} ({reference})" if reference else display_name
                identifiers.setdefault((field, value), []).append(label)

        label_name = checks.label_name(name, plu, code)
        price_kopecks = None
        if key not in price_problem_keys and not (profile.prices and key in unassigned):
            price = prices.get(key) if profile.prices else row.get(profile.price or "")
            price_kopecks = checks.price(
                price,
                plu,
                key in wrong_units,
                future_only is not None and key in future_only,
                skipped,
            )
        shelf_life = checks.shelf_life()
        description = checks.description()
        if (
            plu is not None
            and code is not None
            and price_kopecks is not None
            and all(issue.action == "warning" for issue in problems[before:])
        ):
            products.append(
                Product(plu, code, label_name, price_kopecks, shelf_life, description)
            )
            if effective_periods and key in effective_periods:
                price_periods.append((plu, effective_periods[key].isoformat()))

    _check_duplicates(identifiers, problems)
    checked_count = total if total is not None else len(entries)
    _check_problems(checked_count, problems, skipped, bool(products))
    return CatalogResult(
        validate_catalog(products),
        skipped,
        issues=tuple(problems),
        price_periods=tuple(price_periods),
    )


def _check_duplicates(
    identifiers: dict[tuple[str, int], list[str]], problems: list[CatalogIssue]
) -> None:
    for (field, value), names in identifiers.items():
        if len(names) > 1:
            problems.append(
                CatalogIssue(
                    "duplicate_identifier",
                    field,
                    f"Повторяется {field} {value}.",
                    "; ".join(names),
                    remedy="Назначьте каждому товару свой ПЛУ и код этикетки в 1С.",
                )
            )


def _check_problems(
    checked_count: int,
    problems: list[CatalogIssue],
    skipped: list[str],
    has_products: bool,
) -> None:
    if any(issue.action == "block" for issue in problems):
        raise CatalogValidationError(checked_count, problems)
    if not has_products and skipped:
        reason = (
            "Нет товаров с ценой за кг."
            if all(
                issue.category == "price"
                for issue in problems
                if issue.action == "skip"
            )
            else "После проверок не осталось товаров для выгрузки."
        )
        raise CatalogValidationError(
            checked_count,
            problems,
            summary=f"{reason} Пропущено товаров: {len(skipped)}.",
        )
