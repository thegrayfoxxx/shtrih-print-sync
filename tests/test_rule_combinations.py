"""Детерминированные переборы на границах цены, отбора и назначения ПЛУ."""

from datetime import UTC, datetime
from itertools import permutations, product
from uuid import UUID

import pytest

from shtrih_print_sync.domain.groups import (
    ProductGroup,
    check_selected_products,
    parse_groups,
    products_in_groups,
    resolve_groups,
)
from shtrih_print_sync.domain.pricing import (
    price_period,
    price_to_kopecks,
    select_prices,
)
from shtrih_print_sync.domain.settings import MissingSku, MultipleSku, Prices
from shtrih_print_sync.domain.timezones import iana_timezone
from shtrih_print_sync.domain.unf import (
    assigned_codes,
    index_skus,
    sku_codes,
    wrong_price_units,
)
from shtrih_print_sync.domain.values import EMPTY_GUID

KEY, OTHER, KG, PIECE = (str(UUID(int=n)) for n in range(1, 5))
NOW = datetime(2026, 1, 1, 9, tzinfo=UTC)


def test_kopecks_preserved_exactly_and_subkopecks_rejected():
    for rubles, cents in product((0, 1, 10, 999, 9999), range(100)):
        text = f"{rubles}.{cents:02d}"
        expected = 100 * rubles + cents
        assert price_to_kopecks(text + "0", allow_zero=True) == expected
        if expected:
            assert price_to_kopecks(text) == expected
        with pytest.raises(ValueError):
            price_to_kopecks(text + "1", allow_zero=True)
    for value in (None, True, "", "0", "-0.01", "10000", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            price_to_kopecks(value)


def _price(period, amount, unit=KG, variant=EMPTY_GUID):
    return {
        "key": KEY,
        "value": amount,
        "period": period,
        "Характеристика_Key": variant,
        "ЕдиницаИзмерения_Type": "unit",
        "ЕдиницаИзмерения": unit,
    }


def _select(rows, collect=True):
    return select_prices(
        rows,
        Prices("prices", "key", "value", None, "period"),
        {KEY: "Товар"},
        unf=True,
        cutoff=NOW,
        collect_issues=collect,
        parse_period=lambda raw: price_period(
            raw, timezone="Europe/Moscow", zone_for=iana_timezone
        ),
    )


@pytest.mark.parametrize("unit", [KG, PIECE])
def test_price_at_cutoff_and_unit_do_not_depend_on_response_order(unit):
    current = _price("2026-01-01T12:00:00", 30, unit)
    rows = [
        _price("2026-01-01T08:59:59Z", 10),
        _price("2026-01-01T08:59:59Z", 20),
        current,
        _price("2026-01-01T09:00:01Z", 40),
        _price("2026-01-01T09:00:00Z", 50, variant=OTHER),
    ]
    for order in permutations(rows):
        latest, periods, future, issues = _select(order)
        assert not issues and not future
        assert latest == {KEY: current} and periods == {KEY: NOW}
        wrong = wrong_price_units(latest, [{"Ref_Key": KG, "Code": "166"}], "unit")
        assert wrong == ({KEY} if unit == PIECE else set())


def test_tied_or_invalid_period_cannot_be_silently_accepted():
    a = _price("2026-01-01T09:00:00Z", 30)
    b = _price("2026-01-01T12:00:00+03:00", 40)
    for order in permutations([a, b, _price("2026-01-01T08:00:00Z", 10)]):
        assert [i.code for i in _select(order)[3]] == ["price_ambiguous"]
        with pytest.raises(ValueError, match="несколько цен"):
            _select(order, collect=False)
    bad = _price(None, 60)
    rows = [bad, dict(bad, key=OTHER), dict(bad, key=None)]
    assert [i.code for i in _select(rows)[3]] == ["price_period_invalid"]
    with pytest.raises(ValueError, match="дату"):
        _select(rows, collect=False)


def _sku(key, number, variant=EMPTY_GUID):
    return {
        "Номенклатура_Key": key,
        "SKU": number,
        "Характеристика_Key": variant,
        "Партия_Key": EMPTY_GUID,
    }


def test_assignment_order_never_resolves_a_conflict():
    names = {KEY: "Первый", OTHER: "Второй"}
    for other_number, second_plu in product((1, 2), (False, True)):
        rows = [_sku(KEY, 1), _sku(OTHER, other_number)]
        assignments = [
            {"КодТовараSKU": number, "КодТовараPLU": number + 10}
            for number in sorted({1, other_number})
        ]
        if second_plu:
            assignments.append({"КодТовараSKU": 1, "КодТовараPLU": 99})
        for order, links in product(permutations(rows), permutations(assignments)):
            index = index_skus(order, names, MultipleSku.ASSIGNED)
            codes, issues = assigned_codes(index, links, names, fixed=True)
            expected = {} if other_number == 1 else {OTHER: (12, 2)}
            if other_number == 2 and not second_plu:
                expected[KEY] = (11, 1)
            assert codes == expected
            assert {
                i.product_key for i in issues if i.action == "block"
            } == names.keys() - expected.keys()


def test_variants_and_unsolicited_assignments_are_rejected():
    names = {KEY: "Товар"}
    variant = _sku(KEY, 1, OTHER)
    for rows in ([variant], [variant, _sku(KEY, 1)]):
        index = index_skus(rows, names, MultipleSku.ASSIGNED)
        codes, issues = assigned_codes(
            index, [{"КодТовараSKU": 1, "КодТовараPLU": 11}], names, fixed=True
        )
        assert not codes and issues[0].action == "block"
        with pytest.raises(ValueError, match="незапрошенного"):
            assigned_codes(index, [{"КодТовараSKU": 2}], names, fixed=True)
    with pytest.raises(ValueError, match="вне текущего"):
        index_skus([_sku(OTHER, 2)], names, MultipleSku.STOP)
    with pytest.raises(ValueError, match="вне текущего"):
        sku_codes([_sku(OTHER, 2)], names, MissingSku.SKIP)


def test_nested_group_selection_is_independent_of_order():
    groups = [
        ProductGroup(KEY, "А", EMPTY_GUID),
        ProductGroup(OTHER, "Б", KEY),
        ProductGroup(KG, "В", OTHER),
        ProductGroup(PIECE, "Г", EMPTY_GUID),
    ]
    for order in permutations(groups):
        assert resolve_groups(order, (KEY, OTHER), True) == {KEY, OTHER, KG}
        assert resolve_groups(order, (KEY,), False) == {KEY}
    with pytest.raises(ValueError, match="вне сохранённого"):
        check_selected_products([{"Ref_Key": OTHER}], (KEY,))
    with pytest.raises(ValueError, match="вместо товара"):
        products_in_groups([{"IsFolder": True}], {KEY})
    with pytest.raises(ValueError, match="некорректную группу"):
        parse_groups(
            [
                {
                    "Ref_Key": KEY,
                    "Parent_Key": EMPTY_GUID,
                    "IsFolder": False,
                    "name": "А",
                }
            ],
            "name",
        )
