import asyncio
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from python_1c_odata import Infobase

from shtrih_print_sync import jobs, odata
from shtrih_print_sync.catalog import CatalogResult
from shtrih_print_sync.config import (
    MissingPrice,
    Prices,
    Settings,
    Source,
    load_price_policies,
    load_profile,
    load_source,
)
from shtrih_print_sync.odata import read_catalog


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
    assert offsets == [0, 1]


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
    ],
)
def test_unf_rule_loads_assigned_plu_sku_and_latest_price(monkeypatch, price_issue):
    product, other_product, rule, kilo, other_unit, kind = (
        str(UUID(int=n)) for n in range(1, 7)
    )
    base_price = {
        "Номенклатура_Key": product,
        "Характеристика_Key": odata.EMPTY_GUID,
        "ЕдиницаИзмерения": kilo,
        "ЕдиницаИзмерения_Type": f"StandardODATA.{odata.UNIT_CATALOG}",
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
            case odata.UNF_CATALOG:
                assert (
                    odata.UNF_SHELF_LIFE,
                    odata.UNF_SHELF_LIFE_UNIT,
                ) in optional_fields
                assert (odata.UNF_DESCRIPTION,) in optional_fields
                return [
                    {
                        "Ref_Key": product,
                        "Description": name,
                        odata.UNF_SHELF_LIFE: "2",
                        odata.UNF_SHELF_LIFE_UNIT: "Месяц",
                        odata.UNF_DESCRIPTION: "Текст для этикетки",
                    },
                    {"Ref_Key": other_product, "Description": "Груши"},
                ]
            case odata.UNF_RULES:
                assert f"Ref_Key eq guid'{rule}'" in condition
                return [{"ТипПодключаемогоОборудования": odata.SCALE_RULE_TYPE}]
            case odata.UNF_SKU:
                return [
                    {
                        "SKU": "501",
                        "Номенклатура_Key": product,
                        "Характеристика_Key": odata.EMPTY_GUID,
                        "Партия_Key": odata.EMPTY_GUID,
                    },
                    {
                        "SKU": "502",
                        "Номенклатура_Key": other_product,
                        "Характеристика_Key": odata.EMPTY_GUID,
                        "Партия_Key": odata.EMPTY_GUID,
                    },
                ]
            case odata.UNF_PLU:
                assert f"ПравилоОбмена_Key eq guid'{rule}'" in condition
                assert "КодТовараSKU eq 501" in condition
                assignments = [{"КодТовараSKU": "501", "КодТовараPLU": "7"}]
                if include_other:
                    assignments.append({"КодТовараSKU": "502", "КодТовараPLU": "8"})
                return assignments
            case odata.UNF_PRICES:
                assert f"ВидЦен_Key eq guid'{kind}'" in condition
                assert f"Номенклатура_Key eq guid'{product}'" in condition
                assert (other_product in condition) == include_other
                return prices
            case odata.UNIT_CATALOG:
                assert condition == "Code eq '166'"
                return [{"Ref_Key": kilo}]
        pytest.fail(f"Unexpected entity {entity}")

    monkeypatch.setattr(odata, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": odata.UNF_CATALOG,
            "filter": "Весовой eq true",
            "name": "Description",
            "product_key": "Ref_Key",
            "exchange_rule": rule,
            **({"long_names": "shorten"} if price_issue == "long_name" else {}),
            "prices": {
                "entity": odata.UNF_PRICES,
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
        "unit": "не за килограмм.*Яблоки",
        "tie": "несколько цен",
        "skip_all": "Нет товаров с ценой за кг.*Пропущено товаров: 1",
    }
    if price_issue in errors:
        message = errors[price_issue]
        with pytest.raises(ValueError, match=message):
            asyncio.run(read_catalog(infobase, profile))
    elif include_other:
        result = asyncio.run(read_catalog(infobase, profile))
        assert result.products == [odata.Product(8, 502, "Груши", 8000)]
        reason = (
            "цена указана не за килограмм"
            if price_issue == "skip_unit"
            else "не найдена цена по выбранному виду и отбору"
        )
        assert result.skipped == [f"ПЛУ 7 «Яблоки»: {reason}"]
    else:
        label = "Я" * 53 + "..." if price_issue == "long_name" else name
        result = asyncio.run(read_catalog(infobase, profile))
        assert result.products == [
            odata.Product(
                7,
                501,
                label,
                11000,
                shelf_life_days=60,
                description="Текст для этикетки",
            )
        ]
        assert result.skipped == ["«Груши»: нет назначения ПЛУ в правиле УНФ."]


@pytest.mark.parametrize("base_sku_count", [0, 1, 2])
def test_sku_mode_uses_only_profile_assortment(monkeypatch, base_sku_count):
    product = str(UUID(int=1))
    condition = "Весовой eq true and Description eq 'Яблоки'"

    async def read_rows(infobase, entity, fields, odata_filter, *, optional_fields=()):
        if entity == odata.UNF_CATALOG:
            assert odata_filter == condition
            return [{"Ref_Key": product, "Description": "Яблоки", "Price": "30"}]
        assert entity == odata.UNF_SKU
        assert odata_filter == f"Номенклатура_Key eq guid'{product}'"
        row = {
            "Номенклатура_Key": product,
            "Характеристика_Key": odata.EMPTY_GUID,
            "Партия_Key": odata.EMPTY_GUID,
        }
        return [
            dict(row, SKU="999", Характеристика_Key=str(UUID(int=2))),
            *(dict(row, SKU=str(10 + n)) for n in range(base_sku_count)),
        ]

    monkeypatch.setattr(odata, "read_rows", read_rows)
    profile = load_profile(
        {
            "entity": odata.UNF_CATALOG,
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
        assert result.products == [odata.Product(10, 10, "Яблоки", 3000)]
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

    monkeypatch.setattr(odata, "read_rows", read_rows)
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
            odata.Product(5, 12, "Яблоки", 800)
        ]
    else:
        with pytest.raises(ValueError, match="Не найдены выбранные товары"):
            asyncio.run(read_catalog(infobase, profile))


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

    monkeypatch.setattr(odata, "read_rows", read_rows)
    source = Prices("Prices", "Номенклатура_Key", "Цена", None, "Period")
    prices, wrong_units = asyncio.run(
        odata.read_prices(
            Infobase("http://127.0.0.1", "test", "u", "p"),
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
    assert odata.price_period("2024-01-01T15:00:00+03:00") == datetime(
        2024, 1, 1, 12, 0, tzinfo=UTC
    )
    assert odata.price_period("2024-01-01T12:00:00Z") == datetime(
        2024, 1, 1, 12, 0, tzinfo=UTC
    )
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


def test_source_timezone_is_optional_validated_and_exposed() -> None:
    table = {
        "url": "https://example.com/base",
        "username_env": "SHTRIH_ODATA_USER",
        "password_env": "SHTRIH_ODATA_PASSWORD",
    }
    assert load_source(table).timezone is None
    assert (
        load_source({**table, "timezone": " Europe/Moscow "}).timezone
        == "Europe/Moscow"
    )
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
        Source(
            "https://example.com",
            "base",
            "SHTRIH_ODATA_USER",
            "SHTRIH_ODATA_PASSWORD",
            "Europe/Moscow",
        ),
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
    return odata.validate_products(profile, [("product", row)], {}, prices, set())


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


def test_skip_missing_inline_price_keeps_priced_products() -> None:
    profile = replace(
        profile_for_price("inline", upload_zero_price=False),
        missing_price=MissingPrice.SKIP,
    )
    entries: list[tuple[str, odata.Row]] = [
        ("one", {"PLU": 5, "Code": 12, "Description": "Яблоки", "Price": None}),
        ("two", {"PLU": 6, "Code": 13, "Description": "Груши", "Price": "80.00"}),
    ]
    result = odata.validate_products(profile, entries, {}, {}, set())
    assert result.products == [odata.Product(6, 13, "Груши", 8000)]
    assert result.skipped == ["ПЛУ 5 «Яблоки»: не указана цена за кг"]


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
        assert result.products == [odata.Product(5, 12, "Яблоки", 0)]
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
        odata.validate_products(
            profile, [("product", row)], {}, {"product": 150}, {"product"}
        )
    skip_profile = profile_for_price(
        "external", upload_zero_price=True, skip_missing=True
    )
    result = odata.validate_products(
        skip_profile,
        [("product", row), ("other", {"PLU": 6, "Code": 13, "Description": "Груши"})],
        {},
        {"product": 150, "other": "80.00"},
        {"product"},
    )
    assert result.products == [odata.Product(6, 13, "Груши", 8000)]
    assert result.skipped == ["ПЛУ 5 «Яблоки»: цена указана не за килограмм"]
