import asyncio
import os
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog
from python_1c_odata import Infobase

from shtrih_print_sync.config import normalize_mappings
from shtrih_print_sync.mapping_editor import (
    PRICE_REGISTER_NOTE,
    SAMPLE_LIMIT,
    MappingEditorDialog,
    MappingSample,
    MappingSampleSection,
    format_mapping_sample,
    sample_mapping,
)
from shtrih_print_sync.odata import UNF_CATALOG, UNF_PRICES, UNF_SKU
from shtrih_print_sync.profile_discovery import PublishedSchema

RULE_ID = "11111111-1111-4111-8111-111111111111"
CATALOG_FIELDS = {
    "Ref_Key": "Edm.Guid",
    "Description": "Edm.String",
    "PLU": "Edm.Int32",
    "КодДляЭтикетки": "Edm.String",
    "ЦенаЗаКг": "Edm.Decimal",
}
SKU_FIELDS = {
    "SKU": "Edm.Int32",
    "Номенклатура_Key": "Edm.Guid",
    "Характеристика_Key": "Edm.Guid",
    "Партия_Key": "Edm.Guid",
}
PRICE_FIELDS = {
    "Period": "Edm.DateTime",
    "Номенклатура_Key": "Edm.Guid",
    "Цена": "Edm.Decimal",
}


@pytest.fixture(scope="module")
def qt() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def catalog_schema() -> PublishedSchema:
    return PublishedSchema({"Catalog_Номенклатура": dict(CATALOG_FIELDS)}, {})


def priced_schema() -> PublishedSchema:
    return PublishedSchema(
        {
            "Catalog_Номенклатура": dict(CATALOG_FIELDS),
            UNF_CATALOG: dict(CATALOG_FIELDS),
        },
        {
            UNF_SKU: dict(SKU_FIELDS),
            UNF_PRICES: dict(PRICE_FIELDS),
        },
    )


def sku_schema() -> PublishedSchema:
    return PublishedSchema(
        {UNF_CATALOG: dict(CATALOG_FIELDS)},
        {UNF_SKU: dict(SKU_FIELDS)},
    )


class FakeInfobase:
    def __init__(self) -> None:
        self.metadata = {
            "Catalog_Номенклатура": dict(CATALOG_FIELDS),
            UNF_PRICES: dict(PRICE_FIELDS),
        }
        self.keys = {
            "Catalog_Номенклатура": ("Ref_Key",),
            UNF_PRICES: ("Period", "Номенклатура_Key"),
        }
        self.rows = {
            "Catalog_Номенклатура": [
                {
                    "Ref_Key": f"0000000{index}-0000-0000-0000-00000000000{index}",
                    "Description": f"Товар {index}",
                    "PLU": 100 + index,
                    "КодДляЭтикетки": f"00{index}",
                    "ЦенаЗаКг": 99.0 + index,
                }
                for index in range(1, 6)
            ],
            UNF_PRICES: [
                {
                    "Period": f"2026-12-0{index}T10:00:00",
                    "Номенклатура_Key": (
                        f"0000000{index}-0000-0000-0000-00000000000{index}"
                    ),
                    "Цена": 120.5 + index,
                }
                for index in range(1, 6)
            ],
        }
        self.get_calls: list[dict[str, Any]] = []

    async def entity_type_for_set(self, name: str) -> SimpleNamespace:
        if name not in self.metadata:
            raise KeyError(name)
        return SimpleNamespace(
            properties=tuple(
                SimpleNamespace(name=field, type=kind)
                for field, kind in self.metadata[name].items()
            ),
            keys=self.keys[name],
        )

    async def get(self, entity: str, **query: Any) -> dict[str, Any]:
        self.get_calls.append({"entity": entity, **query})
        select = query["select"]
        fields = tuple(select) if not isinstance(select, str) else select.split(",")
        rows = []
        for raw in self.rows[entity][: query["top"]]:
            assert all(field in raw for field in fields)
            rows.append(raw)
        return {"value": rows}


def separate_mapping() -> dict[str, object]:
    return {
        "source": "shop",
        "title": "Цены",
        "entity": "Catalog_Номенклатура",
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "product_key": "Ref_Key",
        "prices": {
            "entity": UNF_PRICES,
            "product_key": "Номенклатура_Key",
            "value": "Цена",
            "period": "Period",
        },
    }


def test_inline_mapping_suggestions_and_canonical_shape(
    qt: QApplication,
) -> None:
    dialog = MappingEditorDialog(catalog_schema(), "shop", "Основная 1С")
    try:
        assert dialog.title_edit.text() == "Основная 1С"
        assert dialog.proposal() == {
            "source": "shop",
            "title": "Основная 1С",
            "entity": "Catalog_Номенклатура",
            "plu": "PLU",
            "code": "КодДляЭтикетки",
            "name": "Description",
            "price": "ЦенаЗаКг",
        }
        forbidden = {
            "filter",
            "price_kind",
            "selected_products",
            "missing_price",
            "wrong_unit_price",
            "long_names",
        }
        assert not forbidden.intersection(dialog.proposal())
        assert dialog.catalog.currentText() == "Номенклатура"
        assert dialog.catalog.currentData() == "Catalog_Номенклатура"
        assert "shop" not in dialog.source_label.text()
    finally:
        dialog.deleteLater()


def test_sku_mode_is_used_when_available_and_existing_normal_is_kept(
    qt: QApplication,
) -> None:
    dialog = MappingEditorDialog(sku_schema(), "shop", "Основная 1С")
    try:
        assert dialog.use_sku.isChecked()
        assert not dialog.use_sku.isHidden()
        assert dialog.proposal() == {
            "source": "shop",
            "title": "Основная 1С",
            "entity": UNF_CATALOG,
            "product_key": "Ref_Key",
            "code_source": "unf_sku",
            "name": "Description",
            "price": "ЦенаЗаКг",
        }
    finally:
        dialog.deleteLater()

    existing = {
        "source": "shop",
        "title": "Обычные поля",
        "entity": UNF_CATALOG,
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "price": "ЦенаЗаКг",
    }
    dialog = MappingEditorDialog(sku_schema(), "shop", "Основная 1С", mapping=existing)
    try:
        assert not dialog.use_sku.isChecked()
        assert not dialog.use_sku.isHidden()
        assert dialog.proposal() == existing
        assert "code_source" not in dialog.proposal()
        assert dialog.plu.isEnabled()
        assert dialog.code.isEnabled()
    finally:
        dialog.deleteLater()


def test_legacy_exchange_rule_is_visible_read_only_and_preserved(
    qt: QApplication,
) -> None:
    existing = {
        "source": "shop",
        "title": "",
        "entity": "Catalog_Номенклатура",
        "name": "Description",
        "price": "ЦенаЗаКг",
        "product_key": "Ref_Key",
        "exchange_rule": RULE_ID,
    }
    dialog = MappingEditorDialog(
        priced_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.title_edit.text() == "Основная 1С"
        assert dialog.exchange_rule.isReadOnly()
        assert not dialog.exchange_rule.isHidden()
        assert dialog.exchange_rule.text() == RULE_ID
        assert dialog.use_sku.isHidden()
        assert not dialog.plu.isEnabled()
        assert not dialog.code.isEnabled()
        dialog.title_edit.setText("Старое правило")
        assert dialog.proposal() == {
            "source": "shop",
            "title": "Старое правило",
            "entity": "Catalog_Номенклатура",
            "name": "Description",
            "price": "ЦенаЗаКг",
            "product_key": "Ref_Key",
            "exchange_rule": RULE_ID,
        }
    finally:
        dialog.deleteLater()


def test_separate_prices_and_optional_period(qt: QApplication) -> None:
    existing = separate_mapping()
    dialog = MappingEditorDialog(
        priced_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.price_mode.currentIndex() == 1
        assert not dialog.separate.isHidden()
        assert dialog.inline.isHidden()
        assert dialog.register.currentData() == UNF_PRICES
        assert dialog.price_product_key.currentData() == "Номенклатура_Key"
        assert dialog.price_value.currentData() == "Цена"
        assert dialog.period.currentData() == "Period"
        assert dialog.proposal() == existing

        dialog.period.setCurrentIndex(0)
        proposal = dialog.proposal()
        prices = proposal["prices"]
        assert isinstance(prices, dict)
        assert prices == {
            "entity": UNF_PRICES,
            "product_key": "Номенклатура_Key",
            "value": "Цена",
        }
        assert "period" not in prices
    finally:
        dialog.deleteLater()


def test_missing_existing_field_is_explained_and_can_be_reselected(
    qt: QApplication,
) -> None:
    existing = {
        "source": "shop",
        "title": "Нужно обновить",
        "entity": "Catalog_Номенклатура",
        "plu": "MissingPLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "price": "ЦенаЗаКг",
    }
    dialog = MappingEditorDialog(
        catalog_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.plu.currentData() == "MissingPLU"
        assert "нет в источнике" in dialog.plu.currentText()
        assert not dialog.error.isHidden()
        assert "отсутствует" in dialog.error.text()
        with pytest.raises(ValueError, match="отсутствует"):
            dialog.proposal()
        dialog.accept()
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert dialog.accepted_mapping is None

        dialog.plu.setCurrentIndex(dialog.plu.findData("PLU"))
        assert dialog.error.isHidden()
        assert dialog.proposal()["plu"] == "PLU"
        dialog.accept()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.accepted_mapping is not None
        assert dialog.accepted_mapping["plu"] == "PLU"
    finally:
        dialog.deleteLater()


def test_mapping_from_other_source_is_not_silently_reassigned(
    qt: QApplication,
) -> None:
    existing = {
        "source": "other",
        "title": "Чужое",
        "entity": "Catalog_Номенклатура",
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "price": "ЦенаЗаКг",
    }
    dialog = MappingEditorDialog(
        catalog_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert not dialog.error.isHidden()
        assert "другому источнику" in dialog.error.text()
        with pytest.raises(ValueError, match="другому источнику"):
            dialog.proposal()
    finally:
        dialog.deleteLater()


def test_compact_keyboard_reachable_controls(qt: QApplication) -> None:
    dialog = MappingEditorDialog(priced_schema(), "shop", "Основная 1С")
    try:
        dialog.show()
        assert dialog.minimumWidth() <= 460
        assert dialog.scroll_area.widgetResizable()
        assert dialog.title_edit.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert dialog.catalog.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert dialog.check_button.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert dialog.save_button.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert dialog.cancel_button.focusPolicy() & Qt.FocusPolicy.TabFocus
        for combo in (
            dialog.catalog,
            dialog.goods["name"],
            dialog.goods["plu"],
            dialog.goods["code"],
            dialog.product_key,
            dialog.price_mode,
            dialog.inline_price,
            dialog.register,
            dialog.price_product_key,
            dialog.price_value,
            dialog.period,
        ):
            assert combo.accessibleName()
        assert dialog.check_button.accessibleName()
        assert dialog.check_button.toolTip()
    finally:
        dialog.deleteLater()


def test_sample_mapping_reads_bounded_catalog_and_register_sections(
    qt: QApplication,
) -> None:
    infobase = FakeInfobase()
    sample = asyncio.run(
        sample_mapping(cast(Infobase, infobase), separate_mapping(), top=99)
    )
    assert len(sample.sections) == 2
    main, prices = sample.sections
    assert main.role == "entity"
    assert main.entity == "Catalog_Номенклатура"
    assert main.fields == ("PLU", "КодДляЭтикетки", "Description", "Ref_Key")
    assert len(main.rows) == SAMPLE_LIMIT
    assert prices.role == "prices"
    assert prices.entity == UNF_PRICES
    assert prices.fields == ("Номенклатура_Key", "Цена", "Period")
    assert len(prices.rows) == SAMPLE_LIMIT
    assert PRICE_REGISTER_NOTE in prices.note

    text = format_mapping_sample(sample)
    assert "Справочник товаров — Номенклатура" in text
    assert "Регистр цен — Цены номенклатуры" in text
    assert "Отдельная выборка строк регистра" in text
    assert "вид цены" in text
    assert "Товар 1" in text
    assert "Товар 4" not in text
    assert sample.main is main
    assert sample.prices is prices
    assert text == format_mapping_sample(sample)

    assert len(infobase.get_calls) == 2
    for call in infobase.get_calls:
        assert call["top"] == SAMPLE_LIMIT
        assert call["orderby"]
        assert "post" not in call


def test_sample_mapping_inline_reads_only_catalog_rows(
    qt: QApplication,
) -> None:
    infobase = FakeInfobase()
    mapping = {
        "source": "shop",
        "title": "Карточка",
        "entity": "Catalog_Номенклатура",
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "price": "ЦенаЗаКг",
    }
    sample = asyncio.run(sample_mapping(cast(Infobase, infobase), mapping))
    assert len(sample.sections) == 1
    section = sample.sections[0]
    assert section.role == "entity"
    assert section.fields == (
        "PLU",
        "КодДляЭтикетки",
        "Description",
        "ЦенаЗаКг",
    )
    assert len(section.rows) == SAMPLE_LIMIT
    assert section.note == ""
    assert len(infobase.get_calls) == 1
    assert infobase.get_calls[0]["entity"] == "Catalog_Номенклатура"
    assert infobase.get_calls[0]["top"] == SAMPLE_LIMIT
    assert set(infobase.get_calls[0]["select"]) >= {
        "Ref_Key",
        "PLU",
        "КодДляЭтикетки",
        "Description",
        "ЦенаЗаКг",
    }


def test_sample_mapping_rejects_missing_and_wrong_field_roles(
    qt: QApplication,
) -> None:
    infobase = FakeInfobase()
    mapping = {
        "source": "shop",
        "title": "Ошибка",
        "entity": "Catalog_Номенклатура",
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "PLU",
        "price": "ЦенаЗаКг",
    }
    with pytest.raises(ValueError, match="неподходящий тип"):
        asyncio.run(sample_mapping(cast(Infobase, infobase), mapping))
    missing = dict(mapping, name="НетТакогоПоля")
    with pytest.raises(ValueError, match="отсутствует поле"):
        asyncio.run(sample_mapping(cast(Infobase, infobase), missing))
    assert infobase.get_calls == []


def test_canonical_editor_output_matches_config_mapping_format(
    qt: QApplication,
) -> None:
    inline_dialog = MappingEditorDialog(catalog_schema(), "shop", "Основная 1С")
    try:
        inline = inline_dialog.proposal()
    finally:
        inline_dialog.deleteLater()
    separate_dialog = MappingEditorDialog(
        priced_schema(), "shop", "Основная 1С", mapping=separate_mapping()
    )
    try:
        separate = separate_dialog.proposal()
    finally:
        separate_dialog.deleteLater()
    sku_dialog = MappingEditorDialog(sku_schema(), "shop", "Основная 1С")
    try:
        sku = sku_dialog.proposal()
    finally:
        sku_dialog.deleteLater()
    legacy = {
        "source": "shop",
        "title": "Старое",
        "entity": "Catalog_Номенклатура",
        "name": "Description",
        "price": "ЦенаЗаКг",
        "product_key": "Ref_Key",
        "exchange_rule": RULE_ID,
    }
    mappings = {
        "inline": inline,
        "separate": separate,
        "sku": sku,
        "legacy": legacy,
    }
    normalized = normalize_mappings(
        {
            "sources": {
                "shop": {
                    "url": "https://example.com/shop",
                    "username_env": "SHOP_USER",
                    "password_env": "SHOP_PASSWORD",
                }
            },
            "mappings": mappings,
            "profiles": {
                "retail": {
                    "source": "shop",
                    "mapping": "inline",
                    "filter": "IsWeighted eq true",
                }
            },
        }
    )
    assert normalized["mappings"] == mappings


def test_check_fields_signal_and_external_result(qt: QApplication) -> None:
    dialog = MappingEditorDialog(catalog_schema(), "shop", "Основная 1С")
    seen: list[bool] = []
    sample = MappingSample(
        (
            MappingSampleSection(
                "entity",
                "Справочник товаров — Номенклатура",
                "Catalog_Номенклатура",
                ("name",),
                ({"name": "Товар"},),
            ),
        )
    )

    def complete() -> None:
        seen.append(True)
        dialog.show_sample_result(sample)

    dialog.sample_requested.connect(complete)
    try:
        dialog.check_button.click()
        assert seen == [True]
        assert dialog.check_button.isEnabled()
        assert not dialog.sample_success.isHidden()
        assert "Поля проверены." in dialog.sample_success.text()
        assert "Товар" in dialog.sample_success.text()
        assert dialog.sample_error.isHidden()
    finally:
        dialog.deleteLater()


def test_check_fields_host_error_is_inline(qt: QApplication) -> None:
    dialog = MappingEditorDialog(catalog_schema(), "shop", "Основная 1С")
    try:
        dialog.check_button.click()
        assert not dialog.check_button.isEnabled()
        assert not dialog.sample_success.isHidden()
        assert "Проверка полей" in dialog.sample_success.text()
        dialog.show_sample_error("Нет связи с 1С")
        assert dialog.check_button.isEnabled()
        assert dialog.sample_success.isHidden()
        assert not dialog.sample_error.isHidden()
        assert "Ошибка проверки полей: Нет связи с 1С" in dialog.sample_error.text()
    finally:
        dialog.deleteLater()
