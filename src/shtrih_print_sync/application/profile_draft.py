"""Сборка независимого черновика ассортимента без записи настроек."""

from copy import deepcopy
from dataclasses import dataclass

from ..domain.schema import UNF_PRICES, PublishedSchema, price_kind_fields
from ..domain.settings import (
    MAPPING_PRICE_FIELDS,
    MAPPING_TECHNICAL_FIELDS,
    MissingPrice,
    MissingSku,
)
from .mapping import validate_mapping

type DraftProfile = tuple[str, dict[str, object]]


_OWN_PROFILE_FIELDS = frozenset(
    {
        *MAPPING_TECHNICAL_FIELDS,
        "filter",
        "upload_zero_price",
        "missing_price",
        "missing_sku",
        "multiple_sku",
        "prices",
        "long_names",
        "selected_products",
        "excluded_products",
        "product_groups",
        "include_subgroups",
        "price_kind_title",
        "mapping_title",
    }
)
_OWN_PRICE_FIELDS = frozenset({"filter", *MAPPING_PRICE_FIELDS})


@dataclass(frozen=True)
class PricePolicies:
    multiple_sku: str
    legacy: bool
    missing: str
    allow_zero: bool
    missing_sku: str
    wrong_unit: str

    def apply(self, profile: dict[str, object]) -> None:
        if profile.get("exchange_rule"):
            profile["multiple_sku"] = self.multiple_sku
        else:
            profile.pop("multiple_sku", None)
        profile.pop("upload_zero_price", None)
        if self.legacy:
            profile["missing_price"] = MissingPrice.ZERO.value
            if profile.get("allow_zero_price") is not True:
                profile.pop("allow_zero_price", None)
        else:
            missing = self.missing
            if missing == MissingPrice.SKIP:
                profile["missing_price"] = MissingPrice.SKIP.value
            else:
                profile.pop("missing_price", None)
            if self.allow_zero:
                profile["allow_zero_price"] = True
            else:
                profile.pop("allow_zero_price", None)

        if self.missing_sku == MissingSku.SKIP.value:
            profile["missing_sku"] = MissingSku.SKIP.value
        else:
            profile.pop("missing_sku", None)

        prices = profile.get("prices")
        if isinstance(prices, dict):
            prices.pop("missing_kg_price", None)
            if prices.get("entity") == UNF_PRICES and self.wrong_unit == "skip":
                prices["wrong_unit_price"] = "skip"
            else:
                prices.pop("wrong_unit_price", None)
            if not prices:
                profile.pop("prices")


def split_price_filter(
    schema: PublishedSchema, register: str, saved: str
) -> tuple[str, str]:
    """Разобрать только однозначный отбор мастера, сохранив прочие выражения."""
    fields = price_kind_fields(schema.registers.get(register, {}))
    if saved and len(fields) == 1:
        for kind in schema.price_kinds:
            predicate = f"{fields[0]} eq guid'{kind.key}'"
            if saved.casefold() == predicate.casefold():
                return kind.key, ""
            prefix = f"{predicate} and ("
            if saved.casefold().startswith(prefix.casefold()) and saved.endswith(")"):
                return kind.key, saved[len(prefix) : -1]
    return "", saved


def price_filter(schema: PublishedSchema, register: str, kind: str, custom: str) -> str:
    fields = price_kind_fields(schema.registers.get(register, {}))
    if kind:
        if len(fields) != 1 or not any(ref.key == kind for ref in schema.price_kinds):
            raise ValueError("В наборе цен недоступен вид цены. Измените отбор цен.")
        predicate = f"{fields[0]} eq guid'{kind}'"
        return f"{predicate} and ({custom})" if custom else predicate
    if fields and not custom:
        raise ValueError(
            "Выберите вид цены или добавьте отбор цен в расширенных настройках."
        )
    return custom


def profile_draft(
    schema: PublishedSchema,
    existing: dict[str, object],
    mapping: dict[str, object],
    *,
    product_filter: str,
    kind: str,
    kind_title: str,
    custom_prices: str,
    shorten_names: bool,
    assortment: dict[str, object],
    policies: PricePolicies,
) -> dict[str, object]:
    technical = validate_mapping(mapping, schema)
    technical.pop("title")
    candidate = {
        key: deepcopy(value)
        for key, value in existing.items()
        if key not in _OWN_PROFILE_FIELDS
    }
    candidate.update(technical)
    candidate["filter"] = product_filter
    if shorten_names:
        candidate["long_names"] = "shorten"
    prices = candidate.get("prices")
    if isinstance(prices, dict):
        source = existing.get("prices")
        if isinstance(source, dict):
            prices.update(
                {
                    key: deepcopy(value)
                    for key, value in source.items()
                    if key not in _OWN_PRICE_FIELDS
                }
            )
        if value := price_filter(schema, prices["entity"], kind, custom_prices):
            prices["filter"] = value
        if kind and kind_title:
            candidate["price_kind_title"] = kind_title
    policies.apply(candidate)
    candidate.update(assortment)
    return candidate
