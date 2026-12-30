import asyncio
import os
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from python_1c_odata import Infobase

from shtrih_print_sync.application.mapping import validate_mapping
from shtrih_print_sync.application.mapping_sample import (
    PRICE_REGISTER_NOTE,
    SAMPLE_LIMIT,
    MappingSample,
    MappingSampleSection,
)
from shtrih_print_sync.domain.schema import Fields, PublishedSchema
from shtrih_print_sync.infrastructure.mapping_sample import sample_mapping
from shtrih_print_sync.infrastructure.odata.discovery import discover_schema
from shtrih_print_sync.infrastructure.odata.prices import UNF_PRICES, UNIT_CATALOG
from shtrih_print_sync.infrastructure.odata.products import UNF_CATALOG
from shtrih_print_sync.infrastructure.odata.unf import UNF_SKU
from shtrih_print_sync.infrastructure.storage.migrations import normalize_mappings
from shtrih_print_sync.presentation.mapping_sample import format_mapping_sample
from shtrih_print_sync.ui.editors.mapping_editor import MappingEditorDialog
from shtrih_print_sync.ui.editors.profile_wizard import ProfileWizard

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
    "Характеристика_Key": "Edm.Guid",
    "ЕдиницаИзмерения": "Edm.String",
    "ЕдиницаИзмерения_Type": "Edm.String",
}
OPTIONAL_CATALOG_FIELDS = {
    **CATALOG_FIELDS,
    "Комментарий": "Edm.String",
    "ОписаниеТовара": "Edm.String",
    "СрокГодности": "Edm.Int32",
    "СрокДней": "Edm.Decimal",
    "ЕдиницаИзмеренияСрокаГодности": "Edm.String",
    "ЕдиницаСрока": "Edm.String",
    "Дата": "Edm.DateTime",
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
            UNIT_CATALOG: {"Ref_Key": "Edm.Guid", "Code": "Edm.String"},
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


def optional_schema(
    entity: str = "Catalog_Номенклатура",
    fields: dict[str, str] | None = None,
) -> PublishedSchema:
    return PublishedSchema(
        {entity: dict(fields if fields is not None else OPTIONAL_CATALOG_FIELDS)},
        {},
    )


def optional_mapping(**extra: object) -> dict[str, object]:
    mapping: dict[str, object] = {
        "source": "shop",
        "title": "Описание",
        "entity": "Catalog_Номенклатура",
        "plu": "PLU",
        "code": "КодДляЭтикетки",
        "name": "Description",
        "price": "ЦенаЗаКг",
    }
    mapping.update(extra)
    return mapping


class FakeInfobase:
    def __init__(self) -> None:
        self.metadata: dict[str, Fields] = {
            UNIT_CATALOG: {"Ref_Key": "Edm.Guid", "Code": "Edm.String"},
            "Catalog_Номенклатура": dict(CATALOG_FIELDS),
            UNF_PRICES: dict(PRICE_FIELDS),
        }
        self.keys = {
            UNIT_CATALOG: ("Ref_Key",),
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


class OptionalFakeInfobase(FakeInfobase):
    def __init__(self) -> None:
        super().__init__()
        self.metadata["Catalog_Номенклатура"] = dict(OPTIONAL_CATALOG_FIELDS)
        for row in self.rows["Catalog_Номенклатура"]:
            plu = row["PLU"]
            row.update(
                {
                    "Комментарий": f"Описание {plu}",
                    "ОписаниеТовара": f"Текст {plu}",
                    "СрокГодности": 30,
                    "СрокДней": "45",
                    "ЕдиницаИзмеренияСрокаГодности": "День",
                    "ЕдиницаСрока": "days",
                    "Дата": "2026-12-01T00:00:00",
                }
            )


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


@pytest.mark.parametrize(
    ("entity", "field", "replacement"),
    [
        (UNF_CATALOG, "Description", None),
        (UNF_CATALOG, "Комментарий", "Edm.Int32"),
        (UNF_CATALOG, "Ref_Key", "Edm.String"),
        (UNF_SKU, "SKU", None),
        (UNF_SKU, "Партия_Key", "Edm.String"),
        (UNF_SKU, "Характеристика_Key", None),
        (UNF_SKU, "Номенклатура_Key", None),
        (UNF_PRICES, "ЕдиницаИзмерения", None),
        (UNF_PRICES, "ЕдиницаИзмерения_Type", None),
        (UNF_PRICES, "Характеристика_Key", None),
        (UNF_PRICES, "Period", "Edm.String"),
        (UNIT_CATALOG, "Code", None),
        (UNIT_CATALOG, "Ref_Key", None),
    ],
)
def test_shared_metadata_checks(
    qt: QApplication, entity: str, field: str, replacement: str | None
) -> None:
    schema = priced_schema()
    mapping = separate_mapping()
    del mapping["plu"], mapping["code"]
    mapping.update(code_source="unf_sku", filter="IsWeighted eq true")
    fields = {**schema.catalogs, **schema.registers}[entity]
    if replacement is None:
        del fields[field]
    else:
        fields[field] = replacement
    with pytest.raises(ValueError, match=field):
        validate_mapping(mapping, schema)
    wizard = ProfileWizard()
    try:
        wizard.begin(schema, "Цены", existing=mapping, fixed_mapping=True)
        with pytest.raises(ValueError, match=field):
            wizard.proposal()
    finally:
        wizard.deleteLater()
    db = FakeInfobase()
    db.metadata = {**schema.catalogs, **schema.registers}
    db.keys[UNF_SKU] = ("SKU",)
    with pytest.raises(ValueError, match=field):
        asyncio.run(sample_mapping(cast(Infobase, db), mapping))
    assert not db.get_calls


@pytest.mark.parametrize("available", [True, False])
def test_discovery_preserves_manual_price_filter(
    qt: QApplication, available: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Discovery(FakeInfobase):
        async def entity_sets(self) -> list[str]:
            return list(self.metadata)

    async def read_kinds(*args: object) -> list[object]:
        if not available:
            raise OSError("offline")
        return []

    db = Discovery()
    db.metadata["Catalog_ВидыЦен"] = dict(CATALOG_FIELDS)
    db.keys["Catalog_ВидыЦен"] = ("Ref_Key",)
    db.metadata[UNF_PRICES]["ВидЦены_Key"] = "Edm.Guid"
    monkeypatch.setattr(
        "shtrih_print_sync.infrastructure.odata.discovery.read_rows", read_kinds
    )
    schema = asyncio.run(discover_schema(cast(Infobase, db)))
    assert schema.price_kinds == ()
    assert schema.price_kinds_available is available
    existing = separate_mapping()
    existing["filter"] = "IsWeighted eq true"
    prices = existing["prices"]
    assert isinstance(prices, dict)
    prices["filter"] = f"ВидЦены_Key eq guid'{RULE_ID}' and (Цена gt 1)"
    wizard = ProfileWizard()
    try:
        wizard.begin(schema, "Цены", existing=existing, fixed_mapping=True)
        assert ("пуст" if available else "недоступен") in wizard.kind_hint.text()
        assert wizard.proposal()[1]["prices"] == prices
        wizard.custom_prices.clear()
        with pytest.raises(ValueError, match="вид цены"):
            wizard.proposal()
    finally:
        wizard.deleteLater()


def test_wizard_search_draft_and_source_change(qt: QApplication) -> None:
    schema = sku_schema()
    schema.catalogs[UNF_CATALOG].update(
        Parent_Key="Edm.Guid", IsFolder="Edm.Boolean", IsWeighted="Edm.Boolean"
    )
    existing = optional_mapping(
        code_source="unf_sku",
        product_key="Ref_Key",
        filter="IsWeighted eq true",
        product_groups=[RULE_ID],
        include_subgroups=True,
        excluded_products=["a"],
    )
    del existing["plu"], existing["code"]
    wizard = ProfileWizard()
    try:
        wizard.begin(schema, "SKU", existing=existing, fixed_mapping=True)
        wizard.show_products([("a", "Первый"), ("b", "Второй")])
        wizard.product_search.setText("второй")
        assert not wizard.has_changes
        wizard.assortment_mode.setCurrentIndex(
            wizard.assortment_mode.findData("specific")
        )
        wizard.product_list.item(0).setCheckState(Qt.CheckState.Checked)
        wizard.product_search.setText("первый")
        draft = wizard.proposal()[1]
        assert draft["selected_products"] == ["b"]
        assert draft["product_groups"] == [RULE_ID]
        assert draft["include_subgroups"] is True
        assert draft["code_source"] == "unf_sku"
        wizard.assortment_mode.setCurrentIndex(
            wizard.assortment_mode.findData("exclude")
        )
        assert wizard.proposal()[1]["excluded_products"] == ["a"]
        wizard.begin(schema, "SKU", existing=draft, fixed_mapping=True)
        assert wizard.proposal()[1] == draft
        wizard.begin(
            schema, "SKU", existing=draft, fixed_mapping=True, source_id="other"
        )
        with pytest.raises(ValueError, match="другому источнику"):
            wizard.proposal()
        wizard.begin(schema, "Новый", source_id="other")
        fresh = wizard.proposal()[1]
        assert fresh["source"] == "other"
        assert (
            not {"product_groups", "selected_products", "excluded_products"}
            & fresh.keys()
        )
    finally:
        wizard.deleteLater()


@pytest.mark.parametrize("failed", [True, False])
def test_edited_then_reverted_sample_is_stale(qt: QApplication, failed: bool) -> None:
    dialog = MappingEditorDialog(catalog_schema(), "shop", "Цены")
    try:
        dialog.check_button.click()
        dialog.title_edit.setText("Другое")
        dialog.title_edit.setText("Цены")
        if failed:
            dialog.show_sample_error("Старое сообщение")
        else:
            dialog.show_sample_result("Старый образец")
        assert dialog.sample_error.isHidden()
        assert "Поля изменены" in dialog.sample_success.text()
        assert dialog.check_button.isEnabled() and dialog.save_button.isEnabled()
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize(
    "missing", ["Характеристика_Key", "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type"]
)
def test_unf_price_fields_required_without_period(missing: str) -> None:
    mapping = separate_mapping()
    prices = mapping["prices"]
    assert isinstance(prices, dict)
    del prices["period"]
    schema = priced_schema()
    del schema.registers[UNF_PRICES][missing]
    with pytest.raises(ValueError, match=missing):
        validate_mapping(mapping, schema)

    db = FakeInfobase()
    del db.metadata[UNF_PRICES][missing]
    with pytest.raises(ValueError, match=missing):
        asyncio.run(sample_mapping(cast(Infobase, db), mapping))
    assert not db.get_calls


def test_unf_requires_published_unit_catalog() -> None:
    schema = priced_schema()
    del schema.catalogs[UNIT_CATALOG]
    with pytest.raises(ValueError, match=UNIT_CATALOG):
        validate_mapping(separate_mapping(), schema)
    db = FakeInfobase()
    del db.metadata[UNIT_CATALOG]["Code"]
    with pytest.raises(ValueError, match="Code"):
        asyncio.run(sample_mapping(cast(Infobase, db), separate_mapping()))
    assert not db.get_calls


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
        assert dialog.accepted_mapping is None

        dialog.plu.setCurrentIndex(dialog.plu.findData("PLU"))
        assert dialog.error.isHidden()
        assert dialog.proposal()["plu"] == "PLU"
        dialog.accept()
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
        dialog.resize(460, 320)
        dialog.show()
        qt.processEvents()
        assert dialog.minimumWidth() <= 460
        for button in (dialog.check_button, dialog.save_button, dialog.cancel_button):
            assert button.width() >= button.minimumSizeHint().width()
            assert dialog.rect().contains(
                button.mapTo(dialog, button.rect().bottomRight())
            )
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


def test_optional_controls_auto_load_preserves_missing_and_reopens(
    qt: QApplication,
) -> None:
    existing = optional_mapping()
    dialog = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.description_mode.currentData() == "auto"
        assert dialog.shelf_life_mode.currentData() == "auto"
        assert dialog.description_field.isHidden()
        assert dialog.shelf_life_field.isHidden()
        assert (
            "Автоматически читается поле УНФ «Комментарий»."
            in dialog.description_hint.text()
        )
        assert (
            "Автоматически читаются поля УНФ «СрокГодности» и "
            "«ЕдиницаИзмеренияСрокаГодности»."
        ) in dialog.shelf_life_hint.text()
        assert dialog.proposal() == existing

        dialog.title_edit.setText("Изменено без новых ключей")
        dialog.accept()
        accepted = dialog.accepted_mapping
        assert accepted is not None
        assert accepted["title"] == "Изменено без новых ключей"
        assert not (
            {
                "description_field",
                "shelf_life_field",
                "shelf_life_unit_field",
                "shelf_life_unit",
            }
            & set(accepted)
        )
    finally:
        dialog.deleteLater()

    reopened = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=accepted
    )
    try:
        assert reopened.description_mode.currentData() == "auto"
        assert reopened.shelf_life_mode.currentData() == "auto"
        assert reopened.proposal() == accepted
    finally:
        reopened.deleteLater()


def test_optional_controls_non_unf_auto_does_not_read_defaults(
    qt: QApplication,
) -> None:
    existing = optional_mapping(entity="Catalog_Товары")
    dialog = MappingEditorDialog(
        optional_schema("Catalog_Товары"), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.description_mode.currentData() == "auto"
        assert dialog.shelf_life_mode.currentData() == "auto"
        assert "нет поля УНФ" in dialog.description_hint.text()
        assert "нет полей УНФ" in dialog.shelf_life_hint.text()
        assert dialog.proposal() == existing
    finally:
        dialog.deleteLater()


def test_optional_controls_load_disabled_and_custom_and_reopen(
    qt: QApplication,
) -> None:
    disabled = optional_mapping(
        description_field=False,
        shelf_life_field=False,
    )
    dialog = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=disabled
    )
    try:
        assert dialog.description_mode.currentData() == "disabled"
        assert dialog.shelf_life_mode.currentData() == "disabled"
        assert dialog.description_field.isHidden()
        assert dialog.shelf_life_field.isHidden()
        assert "явно отключено" in dialog.description_hint.text()
        assert "явно отключено" in dialog.shelf_life_hint.text()
        assert dialog.proposal() == disabled
    finally:
        dialog.deleteLater()

    custom_unit = optional_mapping(
        description_field="ОписаниеТовара",
        shelf_life_field="СрокДней",
        shelf_life_unit_field="ЕдиницаСрока",
    )
    dialog = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=custom_unit
    )
    try:
        assert dialog.description_mode.currentData() == "custom"
        assert dialog.shelf_life_mode.currentData() == "custom"
        assert dialog.description_field.currentData() == "ОписаниеТовара"
        assert dialog.shelf_life_field.currentData() == "СрокДней"
        assert dialog.shelf_life_unit_mode.currentData() == "field"
        assert dialog.shelf_life_unit_field.currentData() == "ЕдиницаСрока"
        assert not dialog.description_field.isHidden()
        assert not dialog.shelf_life_field.isHidden()
        assert not dialog.shelf_life_unit_field.isHidden()
        assert dialog.shelf_life_unit.isHidden()
        assert "ОписаниеТовара" in dialog.description_hint.text()
        assert "СрокДней" in dialog.shelf_life_hint.text()
        assert "ЕдиницаСрока" in dialog.shelf_life_hint.text()
        assert dialog.proposal() == custom_unit
        dialog.accept()
        accepted = dialog.accepted_mapping
        assert accepted is not None
    finally:
        dialog.deleteLater()

    reopened = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=accepted
    )
    try:
        assert reopened.description_mode.currentData() == "custom"
        assert reopened.description_field.currentData() == "ОписаниеТовара"
        assert reopened.shelf_life_mode.currentData() == "custom"
        assert reopened.shelf_life_field.currentData() == "СрокДней"
        assert reopened.shelf_life_unit_mode.currentData() == "field"
        assert reopened.shelf_life_unit_field.currentData() == "ЕдиницаСрока"
        assert reopened.proposal() == accepted
    finally:
        reopened.deleteLater()

    fixed_unit = optional_mapping(
        description_field=False,
        shelf_life_field="СрокДней",
        shelf_life_unit="months",
    )
    dialog = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=fixed_unit
    )
    try:
        assert dialog.description_mode.currentData() == "disabled"
        assert dialog.shelf_life_mode.currentData() == "custom"
        assert dialog.shelf_life_unit_mode.currentData() == "fixed"
        assert dialog.shelf_life_unit.currentData() == "months"
        assert not dialog.shelf_life_unit.isHidden()
        assert dialog.shelf_life_unit_field.isHidden()
        assert "месяцы" in dialog.shelf_life_hint.text()
        assert dialog.proposal() == fixed_unit
    finally:
        dialog.deleteLater()


def test_optional_controls_select_modes_and_metadata_aware_options(
    qt: QApplication,
) -> None:
    dialog = MappingEditorDialog(optional_schema(), "shop", "Описание")
    try:
        description_values = {
            dialog.description_field.itemData(index)
            for index in range(dialog.description_field.count())
        }
        assert "ОписаниеТовара" in description_values
        assert "Комментарий" in description_values
        assert "PLU" not in description_values
        assert "Дата" not in description_values
        assert "СрокДней" not in description_values

        shelf_values = {
            dialog.shelf_life_field.itemData(index)
            for index in range(dialog.shelf_life_field.count())
        }
        assert "СрокГодности" in shelf_values
        assert "СрокДней" in shelf_values
        assert "Дата" not in shelf_values
        assert "Ref_Key" not in shelf_values

        unit_values = {
            dialog.shelf_life_unit_field.itemData(index)
            for index in range(dialog.shelf_life_unit_field.count())
        }
        assert "ЕдиницаИзмеренияСрокаГодности" in unit_values
        assert "ЕдиницаСрока" in unit_values
        assert "СрокДней" not in unit_values
        assert "PLU" not in unit_values
        assert "Дата" not in unit_values

        for combo in (
            dialog.description_mode,
            dialog.description_field,
            dialog.shelf_life_mode,
            dialog.shelf_life_field,
            dialog.shelf_life_unit_mode,
            dialog.shelf_life_unit_field,
            dialog.shelf_life_unit,
        ):
            assert combo.accessibleName()

        dialog.description_mode.setCurrentIndex(
            dialog.description_mode.findData("disabled")
        )
        assert dialog.description_field.isHidden()
        assert dialog.proposal()["description_field"] is False
        assert "shelf_life_field" not in dialog.proposal()

        dialog.description_mode.setCurrentIndex(
            dialog.description_mode.findData("custom")
        )
        assert not dialog.description_field.isHidden()
        dialog.description_field.setCurrentIndex(
            dialog.description_field.findData("ОписаниеТовара")
        )
        assert dialog.proposal()["description_field"] == "ОписаниеТовара"

        dialog.description_mode.setCurrentIndex(
            dialog.description_mode.findData("auto")
        )
        assert "description_field" not in dialog.proposal()

        dialog.shelf_life_mode.setCurrentIndex(
            dialog.shelf_life_mode.findData("custom")
        )
        assert not dialog.shelf_life_field.isHidden()
        assert not dialog.shelf_life_unit_mode.isHidden()
        assert dialog.shelf_life_unit_mode.currentData() == "field"
        assert (
            dialog.shelf_life_unit_field.currentData()
            == "ЕдиницаИзмеренияСрокаГодности"
        )
        dialog.shelf_life_field.setCurrentIndex(
            dialog.shelf_life_field.findData("СрокДней")
        )
        assert dialog.proposal() == optional_mapping(
            shelf_life_field="СрокДней",
            shelf_life_unit_field="ЕдиницаИзмеренияСрокаГодности",
        )

        dialog.shelf_life_unit_mode.setCurrentIndex(
            dialog.shelf_life_unit_mode.findData("fixed")
        )
        assert dialog.shelf_life_unit_field.isHidden()
        assert not dialog.shelf_life_unit.isHidden()
        assert dialog.shelf_life_unit.currentData() == "days"
        dialog.shelf_life_unit.setCurrentIndex(
            dialog.shelf_life_unit.findData("months")
        )
        assert dialog.proposal() == optional_mapping(
            shelf_life_field="СрокДней",
            shelf_life_unit="months",
        )

        dialog.shelf_life_unit_mode.setCurrentIndex(
            dialog.shelf_life_unit_mode.findData("field")
        )
        dialog.shelf_life_unit_field.setCurrentIndex(
            dialog.shelf_life_unit_field.findData("ЕдиницаСрока")
        )
        assert dialog.proposal() == optional_mapping(
            shelf_life_field="СрокДней",
            shelf_life_unit_field="ЕдиницаСрока",
        )

        dialog.shelf_life_mode.setCurrentIndex(
            dialog.shelf_life_mode.findData("disabled")
        )
        assert dialog.shelf_life_field.isHidden()
        assert dialog.shelf_life_unit_mode.isHidden()
        assert dialog.proposal() == optional_mapping(shelf_life_field=False)
        assert "shelf_life_unit_field" not in dialog.proposal()
        assert "shelf_life_unit" not in dialog.proposal()

        dialog.shelf_life_mode.setCurrentIndex(dialog.shelf_life_mode.findData("auto"))
        assert "shelf_life_field" not in dialog.proposal()
    finally:
        dialog.deleteLater()


def test_optional_missing_custom_field_is_explained_and_can_be_reselected(
    qt: QApplication,
) -> None:
    existing = optional_mapping(
        description_field="НетОписания",
        shelf_life_field="НетСрока",
        shelf_life_unit_field="НетЕдиницы",
    )
    dialog = MappingEditorDialog(
        optional_schema(), "shop", "Основная 1С", mapping=existing
    )
    try:
        assert dialog.description_field.currentData() == "НетОписания"
        assert "нет в источнике" in dialog.description_field.currentText()
        assert dialog.shelf_life_field.currentData() == "НетСрока"
        assert "нет в источнике" in dialog.shelf_life_field.currentText()
        assert dialog.shelf_life_unit_field.currentData() == "НетЕдиницы"
        assert "нет в источнике" in dialog.shelf_life_unit_field.currentText()
        assert "отсутствует" in dialog.description_hint.text()
        assert "отсутствует" in dialog.shelf_life_hint.text()
        assert not dialog.error.isHidden()
        assert "отсутствует" in dialog.error.text()
        with pytest.raises(ValueError, match="отсутствует"):
            dialog.proposal()
        dialog.accept()
        assert dialog.accepted_mapping is None
        assert dialog.accepted_mapping is None

        dialog.description_field.setCurrentIndex(
            dialog.description_field.findData("ОписаниеТовара")
        )
        dialog.shelf_life_field.setCurrentIndex(
            dialog.shelf_life_field.findData("СрокДней")
        )
        dialog.shelf_life_unit_field.setCurrentIndex(
            dialog.shelf_life_unit_field.findData("ЕдиницаСрока")
        )
        assert dialog.error.isHidden()
        assert (
            dialog.description_hint.text()
            == "Описание товара читается из поля «ОписаниеТовара»."
        )
        dialog.accept()
        accepted = dialog.accepted_mapping
        assert accepted is not None
        assert accepted["description_field"] == "ОписаниеТовара"
        assert accepted["shelf_life_field"] == "СрокДней"
        assert accepted["shelf_life_unit_field"] == "ЕдиницаСрока"
    finally:
        dialog.deleteLater()

    wrong_type = MappingEditorDialog(
        optional_schema(),
        "shop",
        "Основная 1С",
        mapping=optional_mapping(description_field="PLU"),
    )
    try:
        assert "неподходящий тип" in wrong_type.description_field.currentText()
        assert "неподходящий тип" in wrong_type.description_hint.text()
        with pytest.raises(ValueError, match="неподходящий тип"):
            wrong_type.proposal()
    finally:
        wrong_type.deleteLater()


def test_validate_mapping_optional_description_and_shelf_life_contract(
    qt: QApplication,
) -> None:
    schema = optional_schema()
    base = optional_mapping()
    assert validate_mapping(base, schema) == base
    assert validate_mapping(base, catalog_schema()) == base

    custom = optional_mapping(
        description_field="ОписаниеТовара",
        shelf_life_field="СрокДней",
        shelf_life_unit_field="ЕдиницаСрока",
    )
    assert validate_mapping(custom, schema) == custom
    fixed = optional_mapping(
        shelf_life_field="СрокДней",
        shelf_life_unit="days",
    )
    assert validate_mapping(fixed, schema) == fixed
    disabled = optional_mapping(
        description_field=False,
        shelf_life_field=False,
    )
    assert validate_mapping(disabled, schema) == disabled

    with pytest.raises(ValueError, match="ровно одну"):
        validate_mapping(optional_mapping(shelf_life_field="СрокДней"), schema)
    with pytest.raises(ValueError, match="ровно одну"):
        validate_mapping(
            optional_mapping(
                shelf_life_field="СрокДней",
                shelf_life_unit_field="ЕдиницаСрока",
                shelf_life_unit="days",
            ),
            schema,
        )
    with pytest.raises(ValueError, match="только вместе"):
        validate_mapping(optional_mapping(shelf_life_unit="days"), schema)
    with pytest.raises(ValueError, match="days и months"):
        validate_mapping(
            optional_mapping(shelf_life_field="СрокДней", shelf_life_unit="weeks"),
            schema,
        )
    with pytest.raises(ValueError, match="false"):
        validate_mapping(optional_mapping(description_field=True), schema)
    with pytest.raises(ValueError, match="неподходящий тип"):
        validate_mapping(optional_mapping(description_field="PLU"), schema)
    with pytest.raises(ValueError, match="неподходящий тип"):
        validate_mapping(
            optional_mapping(shelf_life_field="Дата", shelf_life_unit="days"),
            schema,
        )
    with pytest.raises(ValueError, match="неподходящий тип"):
        validate_mapping(
            optional_mapping(
                shelf_life_field="СрокДней",
                shelf_life_unit_field="СрокДней",
            ),
            schema,
        )
    with pytest.raises(ValueError, match="неподходящий тип"):
        validate_mapping(
            base,
            optional_schema(fields={**CATALOG_FIELDS, "Комментарий": "Edm.Int32"}),
        )


def test_optional_editor_output_matches_config_mapping_format(
    qt: QApplication,
) -> None:
    dialog = MappingEditorDialog(optional_schema(), "shop", "Основная 1С")
    try:
        dialog.description_mode.setCurrentIndex(
            dialog.description_mode.findData("custom")
        )
        dialog.description_field.setCurrentIndex(
            dialog.description_field.findData("ОписаниеТовара")
        )
        dialog.shelf_life_mode.setCurrentIndex(
            dialog.shelf_life_mode.findData("custom")
        )
        dialog.shelf_life_field.setCurrentIndex(
            dialog.shelf_life_field.findData("СрокДней")
        )
        dialog.shelf_life_unit_mode.setCurrentIndex(
            dialog.shelf_life_unit_mode.findData("fixed")
        )
        dialog.shelf_life_unit.setCurrentIndex(
            dialog.shelf_life_unit.findData("months")
        )
        proposal = dialog.proposal()
    finally:
        dialog.deleteLater()
    normalized = normalize_mappings(
        {
            "sources": {
                "shop": {
                    "url": "https://example.com/shop",
                    "username_env": "SHOP_USER",
                    "password_env": "SHOP_PASSWORD",
                }
            },
            "mappings": {"optional": proposal},
            "profiles": {},
        }
    )
    assert normalized["mappings"] == {"optional": proposal}


def test_sample_mapping_reads_optional_fields_auto_disabled_custom(
    qt: QApplication,
) -> None:
    base_fields = ("PLU", "КодДляЭтикетки", "Description", "ЦенаЗаКг")
    infobase = OptionalFakeInfobase()
    sample = asyncio.run(sample_mapping(cast(Infobase, infobase), optional_mapping()))
    section = sample.main
    assert section is not None
    assert section.fields == (
        *base_fields,
        "Комментарий",
        "СрокГодности",
        "ЕдиницаИзмеренияСрокаГодности",
    )
    assert section.rows[0]["Комментарий"] == "Описание 101"
    assert section.rows[0]["СрокГодности"] == 30
    assert section.rows[0]["ЕдиницаИзмеренияСрокаГодности"] == "День"
    assert set(infobase.get_calls[0]["select"]) >= {
        "Комментарий",
        "СрокГодности",
        "ЕдиницаИзмеренияСрокаГодности",
    }

    infobase = FakeInfobase()
    sample = asyncio.run(
        sample_mapping(
            cast(Infobase, infobase),
            optional_mapping(description_field=False, shelf_life_field=False),
        )
    )
    section = sample.main
    assert section is not None
    assert section.fields == base_fields
    assert not (
        {
            "Комментарий",
            "СрокГодности",
            "ЕдиницаИзмеренияСрокаГодности",
            "ОписаниеТовара",
            "СрокДней",
            "ЕдиницаСрока",
        }
        & set(infobase.get_calls[0]["select"])
    )

    infobase = OptionalFakeInfobase()
    sample = asyncio.run(
        sample_mapping(
            cast(Infobase, infobase),
            optional_mapping(
                description_field="ОписаниеТовара",
                shelf_life_field="СрокДней",
                shelf_life_unit_field="ЕдиницаСрока",
            ),
        )
    )
    section = sample.main
    assert section is not None
    assert section.fields == (
        *base_fields,
        "ОписаниеТовара",
        "СрокДней",
        "ЕдиницаСрока",
    )
    assert section.rows[0]["ОписаниеТовара"] == "Текст 101"
    assert section.rows[0]["СрокДней"] == "45"
    assert section.rows[0]["ЕдиницаСрока"] == "days"

    infobase = OptionalFakeInfobase()
    sample = asyncio.run(
        sample_mapping(
            cast(Infobase, infobase),
            optional_mapping(shelf_life_field="СрокДней", shelf_life_unit="months"),
        )
    )
    section = sample.main
    assert section is not None
    assert section.fields == (*base_fields, "Комментарий", "СрокДней")
    assert "ЕдиницаСрока" not in infobase.get_calls[0]["select"]

    infobase = OptionalFakeInfobase()
    with pytest.raises(ValueError, match="отсутствует"):
        asyncio.run(
            sample_mapping(
                cast(Infobase, infobase),
                optional_mapping(description_field="НетПоля"),
            )
        )
    assert infobase.get_calls == []
