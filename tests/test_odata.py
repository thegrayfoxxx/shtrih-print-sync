import asyncio
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from python_1c_odata import Infobase

from shtrih_print_sync.application.catalog import read_prices
from shtrih_print_sync.application.results import PreparationError
from shtrih_print_sync.domain.catalog import (
    CatalogIssue,
    CatalogResult,
    CatalogValidationError,
    Product,
)
from shtrih_print_sync.domain.groups import (
    ProductGroup,
    product_group_paths,
    resolve_groups,
)
from shtrih_print_sync.domain.pricing import price_period
from shtrih_print_sync.domain.products import validate_products
from shtrih_print_sync.domain.settings import MissingPrice, Prices, Settings, Source
from shtrih_print_sync.domain.timezones import iana_timezone
from shtrih_print_sync.domain.validation import load_price_policies
from shtrih_print_sync.domain.values import EMPTY_GUID, Row
from shtrih_print_sync.infrastructure import jobs
from shtrih_print_sync.infrastructure.diagnostics.trace import Trace, resolve_report
from shtrih_print_sync.infrastructure.odata import client as odata_client
from shtrih_print_sync.infrastructure.odata import prices as price_queries
from shtrih_print_sync.infrastructure.odata import products, unf
from shtrih_print_sync.infrastructure.odata.prices import UNF_PRICES, UNIT_CATALOG
from shtrih_print_sync.infrastructure.odata.products import (
    UNF_CATALOG,
    UNF_DESCRIPTION,
    UNF_SHELF_LIFE,
    UNF_SHELF_LIFE_UNIT,
)
from shtrih_print_sync.infrastructure.odata.source import (
    ODataSource,
    read_catalog,
    read_product_groups,
)
from shtrih_print_sync.infrastructure.odata.unf import (
    SCALE_RULE_TYPE,
    UNF_SKU,
)
from shtrih_print_sync.infrastructure.storage.decoding import load_profile, load_source
from shtrih_print_sync.presentation.formatting import (
    source_diagnostic_label,
    source_label,
)


@pytest.fixture
def local_timezone(monkeypatch):
    original = os.environ.get("TZ")

    def apply(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        if hasattr(time, "tzset"):
            time.tzset()

    yield apply
    if hasattr(time, "tzset"):
        if original is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original)
        time.tzset()


METADATA = """\
<Schema>
  <EntityType Name="Goods">
    <Key><PropertyRef Name="Ref_Key"/></Key>
    <Property Name="Ref_Key" Type="Edm.Guid"/>
    <Property Name="PLU" Type="Edm.Int32"/>
    <Property Name="Code" Type="Edm.Int32"/>
    <Property Name="Description" Type="Edm.String"/>
    <Property Name="Price" Type="Edm.Decimal"/>
  </EntityType>
  <EntitySet Name="Catalog_Goods" EntityType="Goods"/>
</Schema>
"""


@pytest.mark.parametrize("send_second", [True, False])
def test_catalog_does_not_stop_on_short_page(send_second: bool) -> None:
    offsets: list[int] = []

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            if url.path.endswith("/$metadata"):
                body = METADATA
            elif url.path.endswith("/$count"):
                body = "2"
            else:
                skip = int(parse_qs(url.query).get("$skip", ["0"])[0])
                offsets.append(skip)
                products = []
                if skip == 0 or send_second:
                    products.append(
                        {
                            "Ref_Key": f"product-{skip}",
                            "PLU": skip + 1,
                            "Code": skip + 1234,
                            "Description": "Яблоки",
                            "Price": "129.90",
                        }
                    )
                body = json.dumps({"value": products})
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "DeletionMark eq false",
            "name": "Description",
            "plu": "PLU",
            "code": "Code",
            "price": "Price",
        }
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()

        async def fetch_catalog():
            async with Infobase(
                f"http://127.0.0.1:{server.server_port}", "test", "u", "p"
            ) as ib:
                return await read_catalog(ib, profile)

        try:
            if send_second:
                products = asyncio.run(fetch_catalog()).products
                assert [
                    (product.plu, product.price_kopecks) for product in products
                ] == [
                    (1, 12990),
                    (2, 12990),
                ]
            else:
                with pytest.raises(ValueError, match="количество записей"):
                    asyncio.run(fetch_catalog())
        finally:
            server.shutdown()
            worker.join()
    assert offsets == ([0, 1, 0, 1] if send_second else [0, 1])


@pytest.mark.parametrize(
    "price_issue",
    [
        None,
        "missing",
        "unit",
        "tie",
        "long_name",
        "skip_missing",
        "skip_unit",
        "skip_all",
        "multiple_assigned",
        "multiple_stop",
    ],
)
def test_unf_rule_loads_assigned_plu_sku_and_latest_price(monkeypatch, price_issue):
    product, other_product, rule, kilo, other_unit, kind = (
        str(UUID(int=n)) for n in range(1, 7)
    )
    base_price = {
        "Номенклатура_Key": product,
        "Характеристика_Key": EMPTY_GUID,
        "ЕдиницаИзмерения": kilo,
        "ЕдиницаИзмерения_Type": f"StandardODATA.{UNIT_CATALOG}",
    }
    older = dict(base_price, Period="2020-01-01T00:00:00+03:00", Цена=80)
    latest = dict(base_price, Period="2021-01-01T00:00:00+03:00", Цена=110)
    future = dict(base_price, Period="2999-01-01T00:00:00+03:00", Цена=140)
    variant = dict(
        base_price,
        Характеристика_Key=other_unit,
        Period="2022-01-01T00:00:00+03:00",
        Цена=12,
    )
    name = "Я" * 60 if price_issue == "long_name" else "Яблоки"
    skip = bool(price_issue and price_issue.startswith("skip_"))
    include_other = price_issue in {"skip_missing", "skip_unit"}
    prices = [future, variant]
    if price_issue not in {"missing", "skip_missing", "skip_all"}:
        if price_issue in {"unit", "skip_unit"}:
            latest["ЕдиницаИзмерения"] = other_unit
        prices.extend([latest, older])
        if price_issue == "tie":
            prices.append(dict(latest, Цена=120))
    if include_other:
        prices.append(dict(older, Номенклатура_Key=other_product))

    async def read_rows(infobase, entity, fields, condition, *, optional_fields=()):
        match entity:
            case products.UNF_CATALOG:
                assert (
                    UNF_SHELF_LIFE,
                    UNF_SHELF_LIFE_UNIT,
                ) in optional_fields
                assert (UNF_DESCRIPTION,) in optional_fields
                return [
                    {
                        "Ref_Key": product,
                        "Description": name,
                        UNF_SHELF_LIFE: "2",
                        UNF_SHELF_LIFE_UNIT: "Месяц",
                        UNF_DESCRIPTION: "Текст для этикетки",
                    },
                    {"Ref_Key": other_product, "Description": "Груши"},
                ]
            case unf.UNF_RULES:
                assert f"Ref_Key eq guid'{rule}'" in condition
                return [{"ТипПодключаемогоОборудования": SCALE_RULE_TYPE}]
            case unf.UNF_SKU:
                rows = [
                    {
                        "SKU": "501",
                        "Номенклатура_Key": product,
                        "Характеристика_Key": EMPTY_GUID,
                        "Партия_Key": EMPTY_GUID,
                    },
                    {
                        "SKU": "502",
                        "Номенклатура_Key": other_product,
                        "Характеристика_Key": EMPTY_GUID,
                        "Партия_Key": EMPTY_GUID,
                    },
                ]
                if price_issue in {"multiple_assigned", "multiple_stop"}:
                    rows.append(dict(rows[0], SKU="503"))
                return rows
            case unf.UNF_PLU:
                assert f"ПравилоОбмена_Key eq guid'{rule}'" in condition
                assert "КодТовараSKU eq 501" in condition
                assignments = [{"КодТовараSKU": "501", "КодТовараPLU": "7"}]
                if include_other:
                    assignments.append({"КодТовараSKU": "502", "КодТовараPLU": "8"})
                return assignments
            case price_queries.UNF_PRICES:
                assert f"ВидЦен_Key eq guid'{kind}'" in condition
                assert f"Номенклатура_Key eq guid'{product}'" in condition
                assert (other_product in condition) == include_other
                return prices
            case price_queries.UNIT_CATALOG:
                assert condition == "Code eq '166'"
                return [{"Ref_Key": kilo, "Code": "166"}]
        pytest.fail(f"Unexpected entity {entity}")

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": UNF_CATALOG,
            "filter": "Весовой eq true",
            "name": "Description",
            "product_key": "Ref_Key",
            "exchange_rule": rule,
            **({"multiple_sku": "stop"} if price_issue == "multiple_stop" else {}),
            **({"long_names": "shorten"} if price_issue == "long_name" else {}),
            "prices": {
                "entity": UNF_PRICES,
                "product_key": "Номенклатура_Key",
                "value": "Цена",
                "period": "Period",
                "filter": f"ВидЦен_Key eq guid'{kind}'",
                **({"missing_kg_price": "skip"} if skip else {}),
            },
        }
    )
    infobase = Infobase("http://127.0.0.1", "test", "u", "p")
    errors = {
        "missing": "Яблоки.*Не найдена цена",
        "unit": "Яблоки.*не за килограмм",
        "tie": "несколько цен",
        "skip_all": "После проверок не осталось товаров.*Пропущено товаров: 2",
        "multiple_stop": "Яблоки.*несколько SKU",
    }
    if price_issue in errors:
        message = errors[price_issue]
        with pytest.raises(ValueError, match=message):
            asyncio.run(read_catalog(infobase, profile))
    elif include_other:
        result = asyncio.run(read_catalog(infobase, profile))
        assert result.products == [Product(8, 502, "Груши", 8000)]
        reason = (
            "цена указана не за килограмм"
            if price_issue == "skip_unit"
            else "не найдена цена по выбранному виду и отбору — опубликована только будущая цена"
        )
        assert result.skipped == [f"ПЛУ 7 «Яблоки»: {reason}"]
    else:
        label = "Я" * 53 + "..." if price_issue == "long_name" else name
        result = asyncio.run(read_catalog(infobase, profile))
        assert result.products == [
            Product(
                7,
                501,
                label,
                11000,
                shelf_life_days=60,
                description="Текст для этикетки",
            )
        ]
        assert result.skipped == ["«Груши»: нет назначения ПЛУ в правиле УНФ."]
        assert result.price_periods == ((7, "2020-12-31T21:00:00+00:00"),)
        if price_issue == "multiple_assigned":
            assert any(
                issue.code == "sku_selected_by_rule" and issue.action == "warning"
                for issue in result.issues
            )
        assert any(
            issue.code == "shelf_life_months_converted" for issue in result.issues
        )


@pytest.mark.parametrize("period", [None, "Period"])
@pytest.mark.parametrize(
    "case, error",
    [
        ("kg", None),
        ("piece", "не за килограмм"),
        ("wrong_type", "не за килограмм"),
        ("skip_all", "Нет товаров с ценой за кг"),
        ("legacy_zero", "не за килограмм"),
        ("variant_only", "Не найдена цена"),
        ("variant_and_base", None),
        ("duplicate", "несколько цен"),
        ("no_kg", "килограмм.*166"),
        ("other_code", "килограмм.*166"),
    ],
)
def test_unf_unit_and_characteristic_independent_of_period(
    monkeypatch, period, case, error
):
    product = str(UUID(int=0xABC))
    kilo = str(UUID(int=0xDEF))
    price = {
        "Product": product,
        "Price": 49,
        "Характеристика_Key": EMPTY_GUID,
        "ЕдиницаИзмерения": kilo.upper(),
        "ЕдиницаИзмерения_Type": f"StandardODATA.{UNIT_CATALOG}",
    }
    if period:
        price[period] = "2021-01-01T00:00:00Z"
    if case in {"piece", "skip_all", "legacy_zero"}:
        price["ЕдиницаИзмерения"] = str(UUID(int=42))
    if case == "wrong_type":
        price["ЕдиницаИзмерения_Type"] = "StandardODATA.Catalog_Другой"
    variant = dict(price, Характеристика_Key=str(UUID(int=1)), Price=12)
    rows = {
        "variant_only": [variant],
        "variant_and_base": [variant, price],
        "duplicate": [price, dict(price, Price=50)],
    }.get(case, [price])

    async def read_rows(db, entity, fields, condition, *, optional_fields=()):
        if entity == "Catalog_Goods":
            key = product.upper() if case == "kg" else product
            return [{"Ref_Key": key, "Name": "Яблоки", "PLU": 1, "Code": 2}]
        if entity == UNIT_CATALOG:
            assert condition == "Code eq '166'"
            code = "796" if case == "other_code" else "166"
            return [] if case == "no_kg" else [{"Ref_Key": kilo, "Code": code}]
        assert entity == UNF_PRICES
        return [{key: row[key] for key in fields} for row in rows]

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "IsWeighted eq true",
            "product_key": "Ref_Key",
            "name": "Name",
            "plu": "PLU",
            "code": "Code",
            "missing_price": "zero" if case == "legacy_zero" else "stop",
            "prices": {
                "entity": UNF_PRICES,
                "product_key": "Product",
                "value": "Price",
                "wrong_unit_price": "skip" if case == "skip_all" else "stop",
                **({"period": period} if period else {}),
            },
        }
    )
    db = Infobase("http://127.0.0.1", "test", "u", "p")
    if error:
        with pytest.raises(ValueError, match=error):
            asyncio.run(read_catalog(db, profile))
    else:
        result = asyncio.run(read_catalog(db, profile))
        assert result.products == [Product(1, 2, "Яблоки", 4900)]
        assert bool(result.price_periods) == bool(period)


@pytest.mark.parametrize("base_sku_count", [0, 1, 2])
def test_sku_mode_uses_only_profile_assortment(monkeypatch, base_sku_count):
    product = str(UUID(int=1))
    condition = "Весовой eq true and Description eq 'Яблоки'"

    async def read_rows(infobase, entity, fields, odata_filter, *, optional_fields=()):
        if entity == UNF_CATALOG:
            assert odata_filter == condition
            return [{"Ref_Key": product, "Description": "Яблоки", "Price": "30"}]
        assert entity == UNF_SKU
        assert odata_filter == f"Номенклатура_Key eq guid'{product}'"
        row = {
            "Номенклатура_Key": product,
            "Характеристика_Key": EMPTY_GUID,
            "Партия_Key": EMPTY_GUID,
        }
        return [
            dict(row, SKU="999", Характеристика_Key=str(UUID(int=2))),
            *(dict(row, SKU=str(10 + n)) for n in range(base_sku_count)),
        ]

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": UNF_CATALOG,
            "filter": condition,
            "name": "Description",
            "product_key": "Ref_Key",
            "price": "Price",
            "code_source": "unf_sku",
        }
    )
    infobase = Infobase("http://127.0.0.1", "test", "u", "p")
    if base_sku_count == 1:
        result = asyncio.run(read_catalog(infobase, profile))
        assert result.products == [Product(10, 10, "Яблоки", 3000)]
    else:
        error = "Яблоки.*Не найден SKU" if not base_sku_count else "несколько SKU"
        with pytest.raises(ValueError, match=error):
            asyncio.run(read_catalog(infobase, profile))


@pytest.mark.parametrize("found", [True, False])
def test_saved_product_selection_is_applied_before_validation(monkeypatch, found):
    key = str(UUID(int=1))
    condition = "IsWeighted eq true"

    async def read_rows(infobase, entity, fields, odata_filter, *, optional_fields=()):
        assert entity == "Catalog_Goods"
        assert odata_filter == f"({condition}) and (Ref_Key eq guid'{key}')"
        assert "Ref_Key" in fields
        if not found:
            return []
        return [
            {
                "Ref_Key": key,
                "PLU": 5,
                "Code": 12,
                "Price": "8.00",
                "Description": "Яблоки",
            }
        ]

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": condition,
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
            "selected_products": [key],
        }
    )
    infobase = Infobase("http://127.0.0.1", "test", "u", "p")
    if found:
        assert asyncio.run(read_catalog(infobase, profile)).products == [
            Product(5, 12, "Яблоки", 800)
        ]
    else:
        with pytest.raises(ValueError, match="Не найдены выбранные товары"):
            asyncio.run(read_catalog(infobase, profile))


def test_sku_report_distinguishes_missing_variants_and_ambiguous(monkeypatch):
    keys = [str(UUID(int=n)) for n in range(1, 6)]
    names = ("Без SKU", "С характеристикой", "Два SKU", "Готовый", "Исключённый")
    cards = [
        {
            "Ref_Key": key,
            "Description": name,
            "Price": None if key == keys[0] else "8.00",
        }
        for key, name in zip(keys, names, strict=True)
    ]

    def sku(key, value, variant=EMPTY_GUID):
        return {
            "SKU": value,
            "Номенклатура_Key": key,
            "Характеристика_Key": variant,
            "Партия_Key": EMPTY_GUID,
        }

    register = [
        sku(keys[1], 12, keys[1]),
        sku(keys[2], 13),
        sku(keys[2], 14),
        sku(keys[3], 15),
    ]

    async def read_rows(infobase, entity, fields, condition, *, optional_fields=()):
        if entity == UNF_SKU:
            assert keys[4] not in condition
            return register
        return cards

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": UNF_CATALOG,
            "filter": "IsWeighted eq true",
            "name": "Description",
            "price": "Price",
            "code_source": "unf_sku",
            "product_key": "Ref_Key",
            "missing_sku": "skip",
            "excluded_products": [keys[4]],
        }
    )
    infobase = Infobase("http://127.0.0.1", "test", "u", "p")
    with pytest.raises(CatalogValidationError) as error:
        asyncio.run(read_catalog(infobase, profile))
    assert {
        (issue.product, issue.code, issue.action) for issue in error.value.issues
    } == {
        (names[0], "sku_missing", "skip"),
        (names[1], "sku_variant_only", "skip"),
        (names[2], "sku_ambiguous", "block"),
    }

    register.pop(2)
    result = asyncio.run(read_catalog(infobase, profile))
    assert [product.plu for product in result.products] == [13, 15]
    assert len(result.skipped) == 2
    assert result.excluded == (names[4],)


def test_exclusions_are_not_validated_or_counted_as_skips(monkeypatch):
    excluded = "00000000-0000-0000-0000-0000000000ab"
    inactive = str(UUID(int=2))
    included = str(UUID(int=3))

    async def read_rows(infobase, entity, fields, odata_filter, *, optional_fields=()):
        assert entity == "Catalog_Goods"
        assert odata_filter == "IsWeighted eq true"
        assert fields.count("Ref_Key") == 1
        return [
            {"Ref_Key": excluded.upper(), "Description": "Исключённый товар"},
            {
                "Ref_Key": included,
                "PLU": 5,
                "Code": 12,
                "Price": "8.00",
                "Description": "Новый товар",
            },
        ]

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "IsWeighted eq true",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
            "excluded_products": [excluded, excluded.upper(), inactive],
        }
    )
    infobase = Infobase("http://127.0.0.1", "test", "u", "p")
    result = asyncio.run(read_catalog(infobase, profile))

    assert result.products == [Product(5, 12, "Новый товар", 800)]
    assert result.skipped == []
    assert result.excluded == ("Исключённый товар",)
    assert result.inactive_exclusions == 1


def test_optional_label_fields_keep_missing_distinct_from_explicit_clear():
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "IsWeighted eq true",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
            "description_field": "LabelText",
            "shelf_life_field": "ShelfLife",
            "shelf_life_unit": "months",
        }
    )
    row = {"PLU": 7, "Code": 12, "Description": "Яблоки", "Price": "8.00"}
    configured = {**row, "LabelText": "Состав", "ShelfLife": 2}
    cleared = {**row, "LabelText": None, "ShelfLife": 0}
    result = validate_products(profile, [("", configured)], {}, {}, set())
    assert result.products == [Product(7, 12, "Яблоки", 800, 60, "Состав")]
    result = validate_products(profile, [("", cleared)], {}, {}, set())
    assert result.products == [Product(7, 12, "Яблоки", 800, 0, "")]
    result = validate_products(profile, [("", row)], {}, {}, set())
    assert result.products == [Product(7, 12, "Яблоки", 800)]


@pytest.mark.parametrize(
    "code", ["sku_missing", "sku_variant_only", "exchange_plu_missing"]
)
def test_assignment_skip_ignores_display_label(code):
    profile = replace(
        profile_for_price("inline", upload_zero_price=False),
        plu=None,
        code=None,
        sku_as_plu=True,
        product_key="Ref_Key",
    )
    skipped = CatalogIssue(code, "Назначение", "Нет кода", "Сыр", "a", action="skip")
    result = validate_products(
        profile,
        [("a", {"Description": "Сыр"}), ("b", {"Description": "Чай", "Price": 8})],
        {"b": (2, 3)},
        {},
        set(),
        issues=[skipped],
    )
    assert result.products == [Product(2, 3, "Чай", 800)]
    assert result.issues == (skipped,)


def test_price_error_ignores_display_label_and_does_not_hide_other_errors():
    profile = profile_for_price("external", upload_zero_price=False, skip_missing=True)
    issue = CatalogIssue("price_ambiguous", "Стоимость", "Две цены", "Чай", "a")
    with pytest.raises(CatalogValidationError) as error:
        validate_products(
            profile,
            [("a", {"Description": "Чай", "PLU": 1, "Code": -1})],
            {},
            {},
            set(),
            issues=[issue],
        )
    assert [item.code for item in error.value.issues] == [
        "price_ambiguous",
        "item_code_invalid",
    ]


def test_price_skip_preserves_blocking_errors_and_warnings():
    profile = replace(
        profile_for_price("inline", upload_zero_price=False),
        missing_price=MissingPrice.SKIP,
        shorten_names=True,
        shelf_life_field="Life",
        shelf_life_unit="months",
    )
    row = {"Description": "Я" * 60, "PLU": 1, "Code": -1, "Life": 2}
    with pytest.raises(CatalogValidationError) as error:
        validate_products(profile, [("a", row)], {}, {}, set())
    assert [(item.code, item.action) for item in error.value.issues] == [
        ("item_code_invalid", "block"),
        ("name_shortened", "warning"),
        ("price_skipped", "skip"),
        ("shelf_life_months_converted", "warning"),
    ]


def test_one_report_collects_multiple_bad_fields_and_duplicate_identifiers():
    profile = profile_for_price("inline", upload_zero_price=False)
    entries = [
        ("one", {"PLU": 8, "Code": 12, "Description": "Сыр", "Price": "8.00"}),
        ("two", {"PLU": 8, "Code": "", "Description": "Груши", "Price": "-2"}),
        ("three", {"PLU": 9, "Code": 12, "Description": "🧀", "Price": "9.00"}),
    ]
    with pytest.raises(CatalogValidationError) as error:
        validate_products(profile, entries, {}, {}, set())
    assert {(item.field, item.code) for item in error.value.issues} == {
        ("Код для этикетки", "item_code_invalid"),
        ("Цена за кг", "price_invalid"),
        ("Название", "name_invalid"),
        ("ПЛУ", "duplicate_identifier"),
        ("Код товара", "duplicate_identifier"),
    }


def test_group_selection_reads_nested_products_from_odata():
    parent, child, other = (str(UUID(int=n)) for n in range(1, 4))
    metadata = METADATA.replace(
        '    <Property Name="PLU"',
        '    <Property Name="Parent_Key" Type="Edm.Guid"/>\n'
        '    <Property Name="IsFolder" Type="Edm.Boolean"/>\n'
        '    <Property Name="PLU"',
    )
    groups = [
        {
            "Ref_Key": key,
            "Parent_Key": owner,
            "IsFolder": True,
            "Description": name,
        }
        for key, owner, name in (
            (parent, None, "Фрукты"),
            (child, parent, "Яблоки"),
            (other, EMPTY_GUID, "Овощи"),
        )
    ]
    products = [
        {
            "Ref_Key": str(UUID(int=plu + 10)),
            "Parent_Key": owner,
            "IsFolder": False,
            "PLU": plu,
            "Code": plu + 100,
            "Description": name,
            "Price": "8.00",
        }
        for plu, owner, name in (
            (1, parent, "Киви"),
            (2, child, "Антоновка"),
            (3, other, "Морковь"),
        )
    ]

    class SourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            if url.path.endswith("/$metadata"):
                body = metadata
            else:
                condition = parse_qs(url.query).get("$filter", [""])[0]
                rows = groups if condition == "IsFolder eq true" else products
                body = (
                    str(len(rows))
                    if url.path.endswith("/$count")
                    else json.dumps({"value": rows})
                )
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "IsWeighted eq true",
            "name": "Description",
            "plu": "PLU",
            "code": "Code",
            "price": "Price",
            "product_groups": [parent],
        }
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()

        async def verify() -> None:
            async with Infobase(
                f"http://127.0.0.1:{server.server_port}", "test", "u", "p"
            ) as ib:
                directory = await read_product_groups(ib, profile.entity, profile.name)
                assert product_group_paths(directory)[child] == "Фрукты / Яблоки"
                direct = await read_catalog(ib, profile)
                assert [item.name for item in direct.products] == ["Киви"]
                nested = await read_catalog(
                    ib, replace(profile, include_subgroups=True)
                )
                assert [item.name for item in nested.products] == ["Киви", "Антоновка"]
                with pytest.raises(ValueError, match="Не найдены выбранные группы: 1"):
                    await read_catalog(
                        ib, replace(profile, product_groups=(str(UUID(int=4)),))
                    )

        try:
            asyncio.run(verify())
        finally:
            server.shutdown()
            worker.join()


def test_group_directory_rejects_parent_cycles() -> None:
    groups = [
        ProductGroup("parent", "Верхняя", "child"),
        ProductGroup("child", "Вложенная", "parent"),
    ]
    with pytest.raises(ValueError, match="циклическую иерархию"):
        resolve_groups(groups, ("parent",), True)


def read_latest_price(
    monkeypatch,
    periods: list[tuple[str, object]],
    *,
    cutoff: datetime,
    timezone: str | None = "Europe/Moscow",
):
    rows = [
        {"Номенклатура_Key": "product", "Цена": price, "Period": period}
        for period, price in periods
    ]

    async def read_rows(infobase, entity, fields, odata_filter, *, optional_fields=()):
        return rows

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    source = Prices("Prices", "Номенклатура_Key", "Цена", None, "Period")
    prices, wrong_units = asyncio.run(
        read_prices(
            ODataSource(
                Infobase("http://127.0.0.1", "test", "u", "p"), odata_client.read_rows
            ),
            source,
            {"product": "Яблоки"},
            timezone=timezone,
            cutoff=cutoff,
        )
    )
    assert wrong_units == set()
    return prices.get("product")


def test_naive_price_without_source_timezone_has_actionable_error(monkeypatch) -> None:
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match=r"\[source\]\.timezone.*Europe/Moscow"):
        read_latest_price(
            monkeypatch,
            [("2024-01-01T14:00:00", 100)],
            cutoff=cutoff,
            timezone=None,
        )


def test_offset_aware_price_is_normalized_to_utc_without_source_timezone(
    monkeypatch,
) -> None:
    assert price_period(
        "2024-01-01T15:00:00+03:00", timezone=None, zone_for=iana_timezone
    ) == datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert price_period(
        "2024-01-01T12:00:00Z", timezone=None, zone_for=iana_timezone
    ) == datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert (
        read_latest_price(
            monkeypatch,
            [("2024-01-01T15:00:00+03:00", 100)],
            cutoff=cutoff,
            timezone=None,
        )
        == 100
    )


@pytest.mark.parametrize(
    ("local_tz", "expected"),
    [
        ("UTC", 100),
        ("Pacific/Kiritimati", 100),
        ("America/Los_Angeles", 100),
    ],
)
def test_price_cutoff_ignores_machine_timezone(
    monkeypatch, local_timezone, local_tz: str, expected: int
) -> None:
    local_timezone(local_tz)
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert (
        read_latest_price(
            monkeypatch,
            [
                ("2024-01-01T14:00:00", 100),
                ("2024-01-01T15:30:00", 200),
            ],
            cutoff=cutoff,
        )
        == expected
    )


def test_price_in_future_is_ignored(monkeypatch) -> None:
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert (
        read_latest_price(
            monkeypatch,
            [
                ("2024-01-01T14:00:00+03:00", 100),
                ("2024-01-01T15:30:00+03:00", 200),
            ],
            cutoff=cutoff,
        )
        == 100
    )
    assert (
        read_latest_price(
            monkeypatch,
            [("2024-01-01T15:30:00+03:00", 200)],
            cutoff=cutoff,
        )
        is None
    )


def test_price_at_cutoff_is_used_and_same_time_is_a_tie(monkeypatch) -> None:
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    assert (
        read_latest_price(
            monkeypatch,
            [("2024-01-01T15:00:00+03:00", 150)],
            cutoff=cutoff,
        )
        == 150
    )
    with pytest.raises(ValueError, match="несколько цен"):
        read_latest_price(
            monkeypatch,
            [
                ("2024-01-01T15:00:00+03:00", 150),
                ("2024-01-01T12:00:00Z", 160),
            ],
            cutoff=cutoff,
        )


@pytest.mark.parametrize(
    ("period", "error"),
    [
        ("2021-03-14T02:30:00", "несуществующую"),
        ("2021-11-07T01:30:00", "неоднозначную"),
    ],
)
def test_naive_price_rejects_dst_gap_and_ambiguity(
    monkeypatch, period: str, error: str
) -> None:
    cutoff = datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match=error):
        read_latest_price(
            monkeypatch,
            [(period, 100)],
            cutoff=cutoff,
            timezone="America/New_York",
        )


def test_source_timezone_defaults_to_moscow_and_validates_explicit_zone() -> None:
    table = {
        "url": "https://example.com/base",
        "username_env": "SHTRIH_ODATA_USER",
        "password_env": "SHTRIH_ODATA_PASSWORD",
    }
    assert load_source(table).timezone == "Europe/Moscow"
    assert "timezone" not in table
    assert load_source({**table, "timezone": "  "}).timezone == "Europe/Moscow"
    assert load_source({**table, "timezone": " Asia/Omsk "}).timezone == "Asia/Omsk"
    with pytest.raises(ValueError, match="source.timezone"):
        load_source({**table, "timezone": "Nowhere/Unknown"})


def test_prepare_profiles_uses_one_cutoff_for_all_profiles(monkeypatch) -> None:
    class FakeInfobase:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(jobs, "open_source", lambda source, get_secret: FakeInfobase())
    seen: list[tuple[str | None, datetime | None]] = []

    async def read_catalog(
        infobase, profile, *, trace=None, timezone=None, cutoff=None
    ):
        seen.append((timezone, cutoff))
        return CatalogResult([], [])

    monkeypatch.setattr(jobs, "read_catalog", read_catalog)

    real_datetime = datetime

    class FakeDateTime(real_datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            return real_datetime(2024, 1, 1, 0, 0, cls.calls, tzinfo=tz)

    monkeypatch.setattr(jobs, "datetime", FakeDateTime)

    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "DeletionMark eq false",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
        }
    )
    settings = Settings(
        {
            "default": Source(
                "https://example.com",
                "base",
                "SHTRIH_ODATA_USER",
                "SHTRIH_ODATA_PASSWORD",
                "Europe/Moscow",
            )
        },
        {"a": profile, "b": profile},
        {},
    )
    catalogs = asyncio.run(
        jobs.prepare_profiles(settings, ["a", "b"], lambda name: "secret")
    )

    assert set(catalogs) == {"a", "b"}
    assert len(seen) == 2
    assert {timezone for timezone, _ in seen} == {"Europe/Moscow"}
    assert len({cutoff for _, cutoff in seen}) == 1
    assert FakeDateTime.calls == 1


@pytest.mark.parametrize("failure", [OSError, KeyError, RuntimeError])
def test_prepare_profiles_two_sources_uses_one_cutoff_and_isolates_profiles(
    monkeypatch,
    failure,
) -> None:
    opened: list[str] = []
    closed: list[str] = []

    class FakeInfobase:
        def __init__(self, source: Source) -> None:
            self.source = source

        async def __aenter__(self):
            opened.append(self.source.publication)
            return self

        async def __aexit__(self, *args):
            closed.append(self.source.publication)
            return False

    monkeypatch.setattr(
        jobs,
        "open_source",
        lambda source, _get_secret: FakeInfobase(source),
    )
    seen: list[tuple[str, str, str | None, datetime | None]] = []

    async def read_catalog(
        infobase, profile, *, trace=None, timezone=None, cutoff=None
    ):
        seen.append((infobase.source.publication, profile.entity, timezone, cutoff))
        if profile.entity == "Catalog_Broken":
            raise failure("TOP-SECRET")
        return CatalogResult([], [profile.entity])

    monkeypatch.setattr(jobs, "read_catalog", read_catalog)
    real_datetime = datetime

    class FakeDateTime(real_datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            return real_datetime(2024, 1, 1, 0, 0, cls.calls, tzinfo=tz)

    monkeypatch.setattr(jobs, "datetime", FakeDateTime)
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "DeletionMark eq false",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
        }
    )
    broken = replace(profile, entity="Catalog_Broken")
    settings = Settings(
        {
            "main": Source(
                "https://main.example",
                "mainbase",
                "MAIN_USER",
                "MAIN_PASSWORD",
                "Europe/Moscow",
                title="Основная",
            ),
            "branch": Source(
                "https://branch.example",
                "branchbase",
                "BRANCH_USER",
                "BRANCH_PASSWORD",
                "Asia/Vladivostok",
                title="Филиал",
            ),
            "unused": Source(
                "https://unused.example",
                "unusedbase",
                "UNUSED_USER",
                "UNUSED_PASSWORD",
            ),
        },
        {
            "ok_main": replace(profile, source_id="main"),
            "broken_main": replace(broken, source_id="main"),
            "branch_profile": replace(profile, source_id="branch"),
        },
        {},
    )

    catalogs = asyncio.run(
        jobs.prepare_profiles(
            settings,
            ["branch_profile", "ok_main", "broken_main", "branch_profile"],
            lambda _name: "TOP-SECRET",
        )
    )

    assert list(catalogs) == ["branch_profile", "ok_main", "broken_main"]
    assert isinstance(catalogs["branch_profile"], CatalogResult)
    assert catalogs["branch_profile"].skipped == ["Catalog_Goods"]
    assert isinstance(catalogs["ok_main"], CatalogResult)
    assert catalogs["ok_main"].skipped == ["Catalog_Goods"]
    error = catalogs["broken_main"]
    assert isinstance(error, PreparationError)
    assert (error.stage, error.source_id, error.profile) == (
        "catalog",
        "main",
        "broken_main",
    )
    error = error.message
    assert "Основная" in error
    assert "main.example" not in error
    assert "mainbase" not in error
    assert "TOP-SECRET" not in error
    if failure is not OSError:
        assert failure.__name__ in error and "метаданных" not in error
    assert "MAIN_USER" not in error and "MAIN_PASSWORD" not in error
    assert sorted(opened) == ["branchbase", "mainbase"]
    assert sorted(closed) == ["branchbase", "mainbase"]
    assert FakeDateTime.calls == 1
    assert len(seen) == 3
    assert len({cutoff for _, _, _, cutoff in seen}) == 1
    assert {(publication, zone) for publication, _, zone, _ in seen} == {
        ("branchbase", "Asia/Vladivostok"),
        ("mainbase", "Europe/Moscow"),
    }


def test_prepare_profiles_isolates_open_and_close_failures(
    monkeypatch, tmp_path
) -> None:
    opened: list[str] = []

    class OpenFails:
        async def __aenter__(self):
            raise OSError("cannot open")

        async def __aexit__(self, *args):
            return False

    class CloseFails:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            raise OSError("cannot close")

    class FakeGood:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    contexts = {"openbase": OpenFails, "closebase": CloseFails}

    def open_source(source, get_secret):
        assert get_secret(source.username_env) == "TOP-SECRET"
        opened.append(source.publication)
        if source.publication == "goodbase":
            return FakeGood()
        return contexts[source.publication]()

    monkeypatch.setattr(jobs, "open_source", open_source)

    async def read_catalog(
        infobase, profile, *, trace=None, timezone=None, cutoff=None
    ):
        if profile.entity == "Catalog_Fail":
            raise ValueError("нет цены")
        return CatalogResult([], [profile.entity])

    monkeypatch.setattr(jobs, "read_catalog", read_catalog)
    profile = load_profile(
        {
            "entity": "Catalog_Goods",
            "filter": "DeletionMark eq false",
            "plu": "PLU",
            "code": "Code",
            "name": "Description",
            "price": "Price",
        }
    )
    failed_profile = replace(profile, entity="Catalog_Fail")
    settings = Settings(
        {
            "open": Source(
                "https://open.example",
                "openbase",
                "OPEN_USER",
                "OPEN_PASSWORD",
                title="Недоступная",
            ),
            "close": Source(
                "https://close.example",
                "closebase",
                "CLOSE_USER",
                "CLOSE_PASSWORD",
                title="Закрывающаяся",
            ),
            "good": Source(
                "https://good.example",
                "goodbase",
                "GOOD_USER",
                "GOOD_PASSWORD",
                title="Рабочая",
            ),
        },
        {
            "open_profile": replace(profile, source_id="open"),
            "close_ok": replace(profile, source_id="close"),
            "close_bad": replace(failed_profile, source_id="close"),
            "good_profile": replace(profile, source_id="good"),
        },
        {},
    )

    with Trace("Подготовка", tmp_path) as trace:
        catalogs = asyncio.run(
            jobs.prepare_profiles(
                settings,
                ["close_ok", "open_profile", "close_bad", "good_profile"],
                lambda _name: "TOP-SECRET",
                trace=trace,
            )
        )
    report = resolve_report(tmp_path, trace.reference)

    assert list(catalogs) == ["close_ok", "open_profile", "close_bad", "good_profile"]
    assert isinstance(catalogs["close_ok"], CatalogResult)
    assert isinstance(catalogs["good_profile"], CatalogResult)
    assert isinstance(catalogs["open_profile"], PreparationError)
    assert "Недоступная" in catalogs["open_profile"].message
    assert "open.example" not in catalogs["open_profile"].message
    assert "openbase" not in catalogs["open_profile"].message
    assert isinstance(catalogs["close_bad"], PreparationError)
    assert "Закрывающаяся" in catalogs["close_bad"].message
    assert "нет цены" in catalogs["close_bad"].message
    assert "TOP-SECRET" not in report
    assert "CLOSE_PASSWORD" not in report
    assert "open.example" not in report
    assert "Недоступная" in report
    assert "open" in report and "close" in report
    assert "Сеанс источника" in report
    assert sorted(opened) == ["closebase", "goodbase", "openbase"]


def test_missing_metadata_is_classified_only_at_lookup():
    missing = AsyncMock()
    missing.entity_type_for_set.side_effect = KeyError("PRIVATE")
    with pytest.raises(ValueError, match="метаданных") as failure:
        asyncio.run(odata_client.read_rows(missing, "Goods", ["Code"], None))
    assert "PRIVATE" not in str(failure.value)


def test_odata_decoder_error_hides_server_payload():
    source = AsyncMock()
    source.entity_type_for_set.side_effect = ValueError("PRIVATE")
    with pytest.raises(ValueError, match="разобрать ответ") as failure:
        asyncio.run(odata_client.read_rows(source, "Goods", ["Code"], None))
    assert "PRIVATE" not in jobs.describe_error(failure.value)


def test_source_label_prefers_title_then_id_or_default_without_endpoint() -> None:
    unnamed = Source(
        "https://secret.example",
        "publication",
        "USER",
        "PASSWORD",
    )
    named = Source(
        "https://secret.example",
        "publication",
        "USER",
        "PASSWORD",
        title="Розничная",
    )
    assert source_label(named, "branch") == "Розничная"
    assert source_label(unnamed, "branch") == "branch"
    assert source_label(unnamed) == "1С"
    unsafe = replace(unnamed, title="https://login:secret@example.org/store")
    assert source_label(unsafe, "branch") == "branch"
    assert source_diagnostic_label(unsafe, "https://example.org/store") == "1С"
    for label in (
        source_label(named, "branch"),
        source_label(unnamed, "branch"),
        source_label(unnamed),
    ):
        assert "secret.example" not in label
        assert "publication" not in label


ABSENT_PRICE = object()


def profile_for_price(source, *, upload_zero_price, skip_missing=False):
    table = {
        "entity": "Catalog_Goods",
        "filter": "IsWeighted eq true",
        "plu": "PLU",
        "code": "Code",
        "name": "Description",
    }
    if source == "inline":
        table["price"] = "Price"
    else:
        prices = {
            "entity": "InformationRegister_Цены",
            "product_key": "Номенклатура_Key",
            "value": "Цена",
            "filter": "ВидЦен_Key eq guid'00000000-0000-0000-0000-000000000003'",
        }
        if skip_missing:
            prices["missing_kg_price"] = "skip"
        table.update(product_key="Ref_Key", prices=prices)
    if upload_zero_price is not False:
        table["upload_zero_price"] = upload_zero_price
    return load_profile(table)


def validate_price(profile, *, inline_price=ABSENT_PRICE, external_price=ABSENT_PRICE):
    row = {"PLU": 5, "Code": 12, "Description": "Яблоки"}
    if inline_price is not ABSENT_PRICE:
        row["Price"] = inline_price
    prices = {} if external_price is ABSENT_PRICE else {"product": external_price}
    return validate_products(profile, [("product", row)], {}, prices, set())


def test_upload_zero_price_is_an_opt_in_profile_boolean() -> None:
    assert (
        profile_for_price("inline", upload_zero_price=False).missing_price
        is MissingPrice.STOP
    )
    assert (
        profile_for_price("inline", upload_zero_price=True).missing_price
        is MissingPrice.ZERO
    )
    with pytest.raises(ValueError, match="upload_zero_price.*true или false"):
        profile_for_price("inline", upload_zero_price="true")


@pytest.mark.parametrize(
    ("profile", "prices", "expected"),
    [
        ({}, {"missing_kg_price": "skip"}, (MissingPrice.SKIP, True)),
        (
            {"upload_zero_price": True},
            {"missing_kg_price": "skip"},
            (MissingPrice.ZERO, True),
        ),
        (
            {"missing_price": "skip"},
            {"wrong_unit_price": "stop"},
            (MissingPrice.SKIP, False),
        ),
        (
            {"missing_price": "stop"},
            {"wrong_unit_price": "skip"},
            (MissingPrice.STOP, True),
        ),
    ],
)
def test_price_policies_preserve_legacy_rules_and_are_independent(
    profile, prices, expected
) -> None:
    assert load_price_policies(profile, prices) == expected


def test_zero_summary_distinguishes_explicit_and_substituted_price():
    profile = replace(
        profile_for_price("inline", upload_zero_price=False),
        missing_price=MissingPrice.ZERO,
    )
    entries: list[tuple[str, Row]] = [
        ("one", {"PLU": 5, "Code": 12, "Description": "Яблоки", "Price": None}),
        ("two", {"PLU": 6, "Code": 13, "Description": "Груши", "Price": "0.00"}),
    ]
    result = validate_products(profile, entries, {}, {}, set())
    summary = result.summary
    assert result.zero_price_count == 2
    assert summary.explicit_zeros == summary.substituted_zeros == 1
    (warning,) = summary.warnings
    assert warning.code == "price_zero_substitution" and warning.plu == 5


def test_skip_missing_inline_price_keeps_priced_products() -> None:
    profile = replace(
        profile_for_price("inline", upload_zero_price=False),
        missing_price=MissingPrice.SKIP,
    )
    entries: list[tuple[str, Row]] = [
        ("one", {"PLU": 5, "Code": 12, "Description": "Яблоки", "Price": None}),
        ("two", {"PLU": 6, "Code": 13, "Description": "Груши", "Price": "80.00"}),
    ]
    result = validate_products(profile, entries, {}, {}, set())
    assert result.products == [Product(6, 13, "Груши", 8000)]
    assert result.skipped == ["ПЛУ 5 «Яблоки»: не указана цена за кг"]
    assert "ПЛУ 5" in result.summary.skipped[0]


@pytest.mark.parametrize("source", ["inline", "external"])
def test_allowing_explicit_zero_never_fills_an_absent_price(source):
    profile = replace(
        profile_for_price(source, upload_zero_price=False),
        allow_zero_price=True,
    )
    zero = {"inline_price": 0} if source == "inline" else {"external_price": 0}
    assert validate_price(profile, **zero).products[0].price_kopecks == 0
    with pytest.raises(ValueError, match="Не указана цена|Не найдена цена"):
        validate_price(profile)


@pytest.mark.parametrize(
    ("source", "upload_zero_price", "price_value", "skip_missing", "expected"),
    [
        ("inline", True, 0, False, 0),
        ("inline", True, None, False, 0),
        ("inline", True, "", False, 0),
        ("inline", False, 0, False, "вне допустимого диапазона"),
        ("inline", False, None, False, "Не указана цена"),
        ("inline", True, "abc", False, "Некорректная цена"),
        ("external", True, 0, False, 0),
        ("external", True, ABSENT_PRICE, False, 0),
        ("external", True, None, False, 0),
        ("external", True, "", False, 0),
        ("external", True, ABSENT_PRICE, True, 0),
        ("external", False, ABSENT_PRICE, False, "Не найдена цена"),
        ("external", False, 0, False, "вне допустимого диапазона"),
        ("external", True, "-1", False, "вне допустимого диапазона"),
    ],
)
def test_upload_zero_price_price_matrix(
    source, upload_zero_price, price_value, skip_missing, expected
) -> None:
    profile = profile_for_price(
        source, upload_zero_price=upload_zero_price, skip_missing=skip_missing
    )
    inline_price = price_value if source == "inline" else ABSENT_PRICE
    external_price = price_value if source == "external" else ABSENT_PRICE
    if expected == 0:
        result = validate_price(
            profile, inline_price=inline_price, external_price=external_price
        )
        assert result.products == [Product(5, 12, "Яблоки", 0)]
        assert result.skipped == []
    else:
        with pytest.raises(ValueError, match=expected):
            validate_price(
                profile, inline_price=inline_price, external_price=external_price
            )


def test_upload_zero_price_keeps_wrong_unit_as_error_or_skip() -> None:
    row = {"PLU": 5, "Code": 12, "Description": "Яблоки"}
    profile = profile_for_price("external", upload_zero_price=True)
    with pytest.raises(ValueError, match="не за килограмм"):
        validate_products(
            profile, [("product", row)], {}, {"product": 150}, {"product"}
        )
    skip_profile = profile_for_price(
        "external", upload_zero_price=True, skip_missing=True
    )
    result = validate_products(
        skip_profile,
        [("product", row), ("other", {"PLU": 6, "Code": 13, "Description": "Груши"})],
        {},
        {"product": 150, "other": "80.00"},
        {"product"},
    )
    assert result.products == [Product(6, 13, "Груши", 8000)]
    assert result.skipped == ["ПЛУ 5 «Яблоки»: цена указана не за килограмм"]
