"""Подготовка товаров перед обращением к весам."""

from collections import Counter
from dataclasses import dataclass
from typing import Literal

from .labels import MAX_SHELF_LIFE_DAYS, label_lines
from .values import bounded_integer

type IssueCode = Literal[
    "sku_missing",
    "sku_variant_only",
    "sku_ambiguous",
    "sku_selected_by_rule",
    "sku_invalid",
    "exchange_plu_missing",
    "exchange_plu_ambiguous",
    "plu_invalid",
    "price_period_invalid",
    "price_ambiguous",
    "price_invalid",
    "price_skipped",
    "price_zero_substitution",
    "selected_product_missing",
    "product_key_invalid",
    "item_code_invalid",
    "duplicate_identifier",
    "name_missing",
    "name_invalid",
    "name_shortened",
    "shelf_life_invalid",
    "shelf_life_months_converted",
    "description_invalid",
]


@dataclass(frozen=True)
class Product:
    plu: int
    code: int
    name: str
    price_kopecks: int
    shelf_life_days: int | None = None
    description: str | None = None


@dataclass(frozen=True)
class CatalogIssue:
    code: IssueCode
    field: str
    reason: str
    product: str
    product_key: str = ""
    value: str = ""
    action: Literal["block", "skip", "warning"] = "block"
    remedy: str = ""
    plu: int | None = None

    @property
    def category(self) -> Literal["assignment", "price", "product"]:
        # Исчерпывающий разбор: новый код должен получить категорию при проверке типов.
        match self.code:
            case (
                "sku_missing"
                | "sku_variant_only"
                | "sku_ambiguous"
                | "sku_selected_by_rule"
                | "sku_invalid"
                | "exchange_plu_missing"
                | "exchange_plu_ambiguous"
                | "plu_invalid"
            ):
                return "assignment"
            case (
                "price_period_invalid"
                | "price_ambiguous"
                | "price_invalid"
                | "price_skipped"
                | "price_zero_substitution"
            ):
                return "price"
            case (
                "selected_product_missing"
                | "product_key_invalid"
                | "item_code_invalid"
                | "duplicate_identifier"
                | "name_missing"
                | "name_invalid"
                | "name_shortened"
                | "shelf_life_invalid"
                | "shelf_life_months_converted"
                | "description_invalid"
            ):
                return "product"

    def message(self) -> str:
        identity = f"Товар «{self.product}»" if self.product else "Товар без названия"
        if self.plu is not None:
            identity = f"ПЛУ {self.plu} · {identity}"
        if self.product_key:
            identity += f" ({self.product_key})"
        parts = [f"{identity} · {self.field}: {self.reason}"]
        if self.value:
            parts.append(f"Получено: {self.value}.")
        if self.remedy:
            parts.append(self.remedy)
        return " ".join(parts)


class CatalogValidationError(ValueError):
    def __init__(
        self, total: int, issues: list[CatalogIssue], *, summary: str = ""
    ) -> None:
        self.issues = tuple(issues)
        blocked = sum(issue.action == "block" for issue in issues)
        skipped = sum(issue.action == "skip" for issue in issues)
        counts = f"Проверено товаров: {total}. Ошибок: {blocked}. Пропусков по правилам: {skipped}."
        lines = [summary, counts] if summary else [counts]
        actions = {
            "block": "Блокирует",
            "skip": "Пропуск по правилу",
            "warning": "Замечание",
        }
        lines.extend(f"{actions[issue.action]}: {issue.message()}" for issue in issues)
        super().__init__("\n".join(lines))


@dataclass(frozen=True)
class CatalogSummary:
    """Замечания к одному ассортименту, независимо от числа получателей."""

    skipped: tuple[str, ...]
    excluded: tuple[str, ...]
    inactive_exclusions: int
    warnings: tuple[CatalogIssue, ...]
    explicit_zeros: int
    substituted_zeros: int
    shortened_names: int
    converted_shelf_lives: int

    @classmethod
    def build(
        cls,
        zero_count: int,
        skipped: tuple[str, ...],
        excluded: tuple[str, ...],
        inactive_exclusions: int,
        issues: tuple[CatalogIssue, ...],
    ) -> "CatalogSummary":
        reasons = tuple(issue.message() for issue in issues if issue.action == "skip")
        warnings = tuple(issue for issue in issues if issue.action == "warning")
        counts = Counter(issue.code for issue in warnings)
        substitutions = counts["price_zero_substitution"]
        return cls(
            # У старых результатов может не быть структурированных причин.
            skipped=reasons if len(reasons) == len(skipped) else skipped,
            excluded=excluded,
            inactive_exclusions=inactive_exclusions,
            warnings=warnings,
            explicit_zeros=max(0, zero_count - substitutions),
            substituted_zeros=substitutions,
            shortened_names=counts["name_shortened"],
            converted_shelf_lives=counts["shelf_life_months_converted"],
        )


@dataclass(frozen=True)
class CatalogResult:
    products: list[Product]
    skipped: list[str]
    excluded: tuple[str, ...] = ()
    inactive_exclusions: int = 0
    issues: tuple[CatalogIssue, ...] = ()
    price_periods: tuple[tuple[int, str], ...] = ()

    @property
    def zero_price_count(self) -> int:
        return sum(product.price_kopecks == 0 for product in self.products)

    @property
    def summary(self) -> CatalogSummary:
        return CatalogSummary.build(
            self.zero_price_count,
            tuple(self.skipped),
            self.excluded,
            self.inactive_exclusions,
            self.issues,
        )

    def skip_summary(self) -> str:
        if not self.skipped:
            return ""
        examples = "; ".join(self.skipped[:3])
        more = "…" if len(self.skipped) > 3 else ""
        return f"Пропущено товаров: {len(self.skipped)} — {examples}{more}."


def validate_catalog(products: list[Product]) -> list[Product]:
    if not products:
        raise ValueError("Выборка весовых товаров пуста.")
    seen_plu: set[int] = set()
    seen_codes: set[int] = set()
    for product in products:
        label_lines(product)
        if product.shelf_life_days is not None:
            bounded_integer(
                product.shelf_life_days,
                f"ПЛУ {product.plu}: срок годности в днях",
                MAX_SHELF_LIFE_DAYS,
                minimum=0,
            )
        if product.plu in seen_plu:
            raise ValueError(f"Повторяется ПЛУ {product.plu}.")
        if product.code in seen_codes:
            raise ValueError(f"Повторяется код товара {product.code}.")
        seen_plu.add(product.plu)
        seen_codes.add(product.code)
    return sorted(products, key=lambda product: product.plu)
