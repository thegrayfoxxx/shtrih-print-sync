"""Контракт схемы между выбором полей и рабочими запросами."""

import pytest

from shtrih_print_sync.application.mapping import unf_price_problem
from shtrih_print_sync.application.profile_draft import price_filter, split_price_filter
from shtrih_print_sync.domain.assortment import group_selection
from shtrih_print_sync.domain.groups import ProductGroup, product_group_paths
from shtrih_print_sync.domain.schema import (
    UNF_PRICES,
    Fields,
    NamedReference,
    PublishedSchema,
    has_product_hierarchy,
)
from shtrih_print_sync.infrastructure.odata import prices, products
from shtrih_print_sync.infrastructure.odata.prices import UNF_PRICE_FIELDS, UNIT_CATALOG


@pytest.mark.parametrize(
    "missing", [None, *UNF_PRICE_FIELDS, "Ref_Key", "Code", UNIT_CATALOG]
)
def test_price_requirements_match_odata(missing: str | None) -> None:
    fields: Fields = dict.fromkeys(UNF_PRICE_FIELDS)
    units: Fields | None = {"Ref_Key": "Edm.Guid", "Code": "Edm.String"}
    if missing == UNIT_CATALOG:
        units = None
    elif missing:
        fields.pop(missing, None)
        units.pop(missing, None)
    expected = prices.unf_price_problem(prices.UNF_PRICES, fields, units)
    assert unf_price_problem(UNF_PRICES, fields, units) == expected
    assert bool(expected) == bool(missing)


@pytest.mark.parametrize("missing", [None, "Ref_Key", "IsFolder", "Parent_Key"])
def test_group_selection_matches_odata(missing: str | None) -> None:
    fields: Fields = {
        "Ref_Key": "Edm.Guid",
        "Parent_Key": "Edm.Guid",
        "IsFolder": "Edm.Boolean",
    }
    if missing:
        del fields[missing]
    assert has_product_hierarchy(fields) == products.has_product_hierarchy(fields)


def test_cycle_does_not_replace_saved_group_selection() -> None:
    groups = [ProductGroup("a", "А", "b"), ProductGroup("b", "Б", "a")]
    selected = {"a"}
    with pytest.raises(ValueError, match="циклическую"):
        product_group_paths(groups)
    assert group_selection(
        limited=True, available=True, selected=selected, choices=None, nested=True
    ) == (("a",), True)
    with pytest.raises(ValueError, match="больше нет"):
        group_selection(
            limited=True, available=True, selected=selected, choices=[], nested=True
        )


def test_stale_price_kind_cannot_be_substituted_for_manual_filter() -> None:
    schema = PublishedSchema({}, {UNF_PRICES: {"ВидЦены_Key": "Edm.Guid"}})
    with pytest.raises(ValueError, match="недоступен вид цены"):
        price_filter(schema, UNF_PRICES, "removed", "Цена gt 1")
    assert price_filter(schema, UNF_PRICES, "", "Цена gt 1") == "Цена gt 1"


def test_price_kind_and_manual_predicate_round_trip() -> None:
    key = "12345678-0000-0000-0000-000000000000"
    fields: Fields = {"ВидЦены_Key": "Edm.Guid"}
    schema = PublishedSchema({}, {UNF_PRICES: fields}, (NamedReference(key, "Опт"),))
    custom = "Цена gt 1 and (Active eq true or Цена lt 50)"
    saved = price_filter(schema, UNF_PRICES, key, custom)
    assert split_price_filter(schema, UNF_PRICES, saved) == (key, custom)
    fields["ТипЦен_Key"] = "Edm.Guid"
    assert split_price_filter(schema, UNF_PRICES, saved) == ("", saved)
