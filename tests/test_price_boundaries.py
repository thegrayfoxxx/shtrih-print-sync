from decimal import Decimal

import pytest

from shtrih_print_sync.domain.catalog import CatalogValidationError, Product
from shtrih_print_sync.domain.pricing import price_to_kopecks
from shtrih_print_sync.domain.products import validate_products
from shtrih_print_sync.infrastructure.storage.decoding import load_profile


def inline_profile(**overrides: object):
    table: dict[str, object] = {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
        "price": "Price",
    }
    table.update(overrides)
    return load_profile(table)


def validate_inline(profile, price: object):
    row = {"PLU": 5, "Code": 12, "Description": "Яблоки", "Price": price}
    return validate_products(profile, [("product", row)], {}, {}, set())


@pytest.mark.parametrize(
    ("price", "allow_zero", "expected"),
    [
        (0, True, 0),
        (0.0, True, 0),
        ("0", True, 0),
        (Decimal("0.00"), True, 0),
        ("0.01", False, 1),
        (0.01, False, 1),
        (Decimal("0.01"), False, 1),
        (10, False, 1000),
        ("10.5", False, 1050),
        (Decimal("10.50"), False, 1050),
        (9999, False, 999900),
        ("9999.99", False, 999999),
        (9999.99, False, 999999),
        (Decimal("9999.99"), False, 999999),
        (Decimal("9999.990"), False, 999999),
    ],
)
def test_price_to_kopecks_exact_boundaries(
    price: object, allow_zero: bool, expected: int
) -> None:
    assert price_to_kopecks(price, allow_zero=allow_zero) == expected


@pytest.mark.parametrize(
    ("price", "allow_zero"),
    [
        (float("nan"), False),
        (float("nan"), True),
        (float("inf"), False),
        (float("-inf"), False),
        ("NaN", False),
        ("nan", True),
        ("Infinity", False),
        ("-Infinity", False),
        (Decimal("NaN"), False),
        (Decimal("Infinity"), False),
        (Decimal("-Infinity"), False),
    ],
)
def test_price_to_kopecks_rejects_non_finite_values(
    price: object, allow_zero: bool
) -> None:
    with pytest.raises(ValueError, match="вне допустимого диапазона"):
        price_to_kopecks(price, allow_zero=allow_zero)


@pytest.mark.parametrize(
    "price",
    [
        -0.01,
        -1,
        "-0.01",
        "-1",
        Decimal("-0.01"),
        10000,
        "10000",
        Decimal("10000"),
        "9999.991",
        "9999.995",
        0,
        "0.00",
        Decimal("0"),
    ],
)
def test_price_to_kopecks_rejects_out_of_range(price: object) -> None:
    with pytest.raises(ValueError, match="вне допустимого диапазона"):
        price_to_kopecks(price)


@pytest.mark.parametrize(
    "price",
    [
        0.001,
        "0.001",
        Decimal("0.001"),
        10.001,
        "10.005",
        Decimal("10.005"),
        "9999.989",
    ],
)
def test_price_to_kopecks_rejects_fractional_kopecks(price: object) -> None:
    with pytest.raises(ValueError, match="содержит доли копейки"):
        price_to_kopecks(price, allow_zero=True)


@pytest.mark.parametrize(
    ("price", "reason"),
    [
        (float("nan"), "вне допустимого диапазона"),
        ("10.001", "содержит доли копейки"),
        (-1, "вне допустимого диапазона"),
        ("10000", "вне допустимого диапазона"),
        (0, "вне допустимого диапазона"),
    ],
)
def test_validate_products_blocks_invalid_price_boundaries(
    price: object, reason: str
) -> None:
    profile = inline_profile()
    with pytest.raises(CatalogValidationError, match=reason) as caught:
        validate_inline(profile, price)
    price_issues = [
        issue for issue in caught.value.issues if issue.code == "price_invalid"
    ]
    assert len(price_issues) == 1
    assert price_issues[0].field == "Цена за кг"
    assert price_issues[0].action == "block"


@pytest.mark.parametrize("price", ["9999.99", Decimal("9999.99")])
def test_validate_products_accepts_max_price(price: object) -> None:
    result = validate_inline(inline_profile(), price)
    assert result.products == [Product(5, 12, "Яблоки", 999999)]
    assert result.issues == ()


def test_validate_products_accepts_zero_only_when_enabled() -> None:
    result = validate_inline(inline_profile(allow_zero_price=True), 0)
    assert result.products == [Product(5, 12, "Яблоки", 0)]
    assert result.issues == ()

    with pytest.raises(CatalogValidationError, match="вне допустимого диапазона"):
        validate_inline(inline_profile(), 0)
