"""Сравнение прямого SKU и сохранённого правила обмена УНФ."""

import asyncio
from uuid import UUID

import pytest
from python_1c_odata import Infobase

from shtrih_print_sync.application.catalog import read_unf_codes
from shtrih_print_sync.domain.settings import MissingSku, MultipleSku
from shtrih_print_sync.domain.unf import sku_codes
from shtrih_print_sync.domain.values import EMPTY_GUID
from shtrih_print_sync.infrastructure.odata import client as odata_client
from shtrih_print_sync.infrastructure.odata.source import ODataSource
from shtrih_print_sync.infrastructure.odata.unf import (
    SCALE_RULE_TYPE,
    UNF_PLU,
    UNF_RULES,
    UNF_SKU,
)
from shtrih_print_sync.infrastructure.storage.decoding import load_profile

APPLE, PEAR, RULE, VARIANT = (str(UUID(int=n)) for n in range(1, 5))


def test_policy_is_scoped_to_exchange_rule():
    base = dict(
        entity="Catalog_Goods",
        filter="true",
        name="Name",
        price="Price",
        product_key="Ref_Key",
    )
    legacy_profile = dict(base, exchange_rule=RULE)
    assert load_profile(legacy_profile).multiple_sku is MultipleSku.ASSIGNED
    for option in MultipleSku:
        assert (
            load_profile(dict(legacy_profile, multiple_sku=option.value)).multiple_sku
            is option
        )
    for invalid in ("skip", "", None, 1, ["stop"]):
        with pytest.raises(ValueError, match="multiple_sku"):
            load_profile(dict(legacy_profile, multiple_sku=invalid))
    with pytest.raises(ValueError, match="exchange_rule"):
        load_profile(dict(base, code_source="unf_sku", multiple_sku="assigned"))


def sku(product, number, *, characteristic=EMPTY_GUID, batch=EMPTY_GUID):
    return {
        "Номенклатура_Key": product,
        "SKU": number,
        "Характеристика_Key": characteristic,
        "Партия_Key": batch,
    }


def legacy(monkeypatch, rows, assignments, *, fixed, **options):
    async def read_rows(db, entity, fields, condition, *, optional_fields=()):
        if entity == UNF_RULES:
            return [{"ТипПодключаемогоОборудования": SCALE_RULE_TYPE}]
        if entity == UNF_SKU:
            return rows
        assert entity == UNF_PLU
        return [
            {"КодТовараSKU": number, "КодТовараPLU": plu} for number, plu in assignments
        ]

    monkeypatch.setattr(odata_client, "read_rows", read_rows)
    names = {row["Номенклатура_Key"]: "Товар" for row in rows}
    db = Infobase("http://127.0.0.1", "test", "u", "p")
    return asyncio.run(
        read_unf_codes(
            ODataSource(db, odata_client.read_rows), names, RULE, fixed=fixed, **options
        )
    )


@pytest.mark.parametrize("fixed", [False, True])
def test_two_base_skus_with_one_assignment(monkeypatch, fixed):
    rows = [sku(APPLE, 501), sku(APPLE, 502)]
    codes, issues = sku_codes(rows, {APPLE: "Товар"}, MissingSku.SKIP)
    assert not codes
    assert [(i.code, i.action) for i in issues] == [("sku_ambiguous", "block")]
    codes, issues = legacy(monkeypatch, rows, [(502, 7)], fixed=fixed)
    assert codes == {APPLE: (7, 502)}
    assert [(i.code, i.action) for i in issues] == [("sku_selected_by_rule", "warning")]
    assert "502" in issues[0].message() and "ПЛУ 7" in issues[0].message()


@pytest.mark.parametrize("assignments", [[], [(502, 7)]])
def test_strict_blocks_multiple_base_skus(monkeypatch, assignments):
    rows = [sku(APPLE, 501), sku(APPLE, 502)]
    codes, issues = legacy(
        monkeypatch, rows, assignments, fixed=False, multiple_sku=MultipleSku.STOP
    )
    assert not codes
    assert [(i.code, i.action) for i in issues] == [("sku_ambiguous", "block")]


def test_strict_ignores_unassigned_variants(monkeypatch):
    rows = [sku(APPLE, 501, batch=VARIANT), sku(APPLE, 502)]
    assert legacy(
        monkeypatch, rows, [(502, 7)], fixed=True, multiple_sku=MultipleSku.STOP
    ) == ({APPLE: (7, 502)}, [])


def test_unassigned_variants_of_one_product_do_not_conflict(monkeypatch):
    rows = [
        sku(APPLE, 501, batch=VARIANT),
        sku(APPLE, 501, characteristic=VARIANT),
        sku(APPLE, 502),
    ]
    assert legacy(monkeypatch, rows, [(502, 7)], fixed=True) == ({APPLE: (7, 502)}, [])
    codes, issues = legacy(monkeypatch, rows, [(501, 7)], fixed=True)
    assert not codes and issues[0].code == "sku_ambiguous"


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize("assigned", [False, True])
def test_shared_sku_reports_both_products(monkeypatch, fixed, assigned):
    rows = [sku(APPLE, 501), sku(PEAR, 501)]
    codes, issues = legacy(
        monkeypatch, rows, [(501, 7)] if assigned else [], fixed=fixed
    )
    assert not codes
    assert [(i.product_key, i.code, i.action) for i in issues] == [
        (APPLE, "sku_ambiguous", "block"),
        (PEAR, "sku_ambiguous", "block"),
    ]


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize(
    "rows, assignments, expected",
    [
        (
            [sku(APPLE, 501), sku(APPLE, 502)],
            [(501, 7), (502, 8)],
            "exchange_plu_ambiguous",
        ),
        ([sku(APPLE, 501)], [(501, 7), (501, 8)], "exchange_plu_ambiguous"),
        ([sku(APPLE, 501, characteristic=VARIANT)], [(501, 7)], "sku_variant_only"),
        ([sku(APPLE, 501, batch=VARIANT)], [(501, 7)], "sku_variant_only"),
        ([sku(APPLE, 1000000)], [], "sku_invalid"),
        ([sku(APPLE, 501)], [(501, 65536)], "plu_invalid"),
    ],
)
def test_invalid_assignment_always_blocks(
    monkeypatch, fixed, rows, assignments, expected
):
    codes, issues = legacy(monkeypatch, rows, assignments, fixed=fixed)
    assert not codes
    assert [(i.product_key, i.code, i.action) for i in issues] == [
        (APPLE, expected, "block")
    ]
