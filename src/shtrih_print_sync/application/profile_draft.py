"""Сборка независимого черновика ассортимента без записи настроек."""

from collections.abc import Mapping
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


def retarget_existing(
    existing: Mapping[str, object],
    old_mapping: object = None,
    new_mapping: object = None,
) -> dict[str, object]:
    """Перенести правила и отборы, применимые в новом сопоставлении."""
    old_fields = old_mapping if isinstance(old_mapping, Mapping) else {}
    new_fields = new_mapping if isinstance(new_mapping, Mapping) else {}
    entity = old_fields.get("entity")
    keep_products = bool(entity) and entity == new_fields.get("entity")
    old_prices = old_fields.get("prices")
    new_prices = new_fields.get("prices")
    keep_price_filter = (
        isinstance(old_prices, Mapping)
        and isinstance(new_prices, Mapping)
        and old_prices.get("entity") == new_prices.get("entity")
    )
    fields = [
        "missing_price",
        "missing_sku",
        "upload_zero_price",
        "allow_zero_price",
        "long_names",
    ]
    if old_fields.get("exchange_rule") and old_fields.get(
        "exchange_rule"
    ) == new_fields.get("exchange_rule"):
        fields.append("multiple_sku")
    if keep_products:
        fields.extend(
            (
                "filter",
                "selected_products",
                "excluded_products",
                "product_groups",
                "include_subgroups",
            )
        )
    if keep_price_filter:
        fields.append("price_kind_title")
    result = {key: deepcopy(existing[key]) for key in fields if key in existing}
    prices = existing.get("prices")
    if isinstance(prices, Mapping):
        price_fields = ["missing_kg_price", "wrong_unit_price"]
        if keep_price_filter:
            price_fields.append("filter")
        retained = {key: deepcopy(prices[key]) for key in price_fields if key in prices}
        if retained:
            result["prices"] = retained
    return result
