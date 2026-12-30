import os

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from shtrih_print_sync.ui.settings.settings_map import (
    ScaleMapAction,
    ScaleMapCheck,
    ScaleMapCheckStatus,
    ScaleMapEntry,
    ScaleMapPage,
    scale_map_entries,
)


@pytest.fixture(scope="module")
def qt() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def entry(
    key: str,
    *,
    enabled: bool = True,
    state: str = "Готовы",
    mapping_title: str = "Основной ассортимент",
    price_kind: str = "",
    checks: tuple[ScaleMapCheck, ...] = (),
) -> ScaleMapEntry:
    return ScaleMapEntry(
        key,
        f"Весы {key}",
        "Основная 1С",
        "Молочные товары",
        state,
        enabled,
        mapping_title,
        price_kind,
        checks,
    )


def test_rows_show_saved_scales_and_disabled_state(qt: QApplication) -> None:
    first = entry(
        "front",
        checks=(
            ScaleMapCheck(
                "1С", "OK", "20.12.2026 10:00", status=ScaleMapCheckStatus.PASSED
            ),
            ScaleMapCheck("Весы", "Не проверялись", status=ScaleMapCheckStatus.PENDING),
        ),
    )
    second = entry("back", enabled=False, state="Ошибка связи")
    dialog = ScaleMapPage([first, second])
    try:
        assert dialog.windowTitle() == "Карта выгрузки"
        assert dialog.table.rowCount() == 2
        headers = []
        for column in range(dialog.table.columnCount()):
            header = dialog.table.horizontalHeaderItem(column)
            assert header is not None
            headers.append(header.text())
        assert headers == ["Весы", "1С", "Ассортимент", "Состояние"]
        front_id = dialog.table.item(0, 0)
        back_id = dialog.table.item(1, 0)
        assert front_id is not None
        assert back_id is not None
        assert front_id.data(Qt.ItemDataRole.UserRole) == "front"
        assert back_id.data(Qt.ItemDataRole.UserRole) == "back"
        disabled_state = dialog.table.item(1, 3)
        enabled_state = dialog.table.item(0, 3)
        assert disabled_state is not None
        assert enabled_state is not None
        assert "Отключены" in disabled_state.text()
        assert not enabled_state.text().startswith("Отключены")
    finally:
        dialog.deleteLater()


def test_details_and_selection_use_stable_ids(qt: QApplication) -> None:
    first = entry(
        "front",
        checks=(
            ScaleMapCheck(
                "1С", "OK", "20.12.2026 10:00", status=ScaleMapCheckStatus.PASSED
            ),
            ScaleMapCheck("Весы", "Не проверялись", status=ScaleMapCheckStatus.PENDING),
        ),
    )
    second = entry(
        "back",
        enabled=False,
        mapping_title="Складской ассортимент",
        price_kind="Розничная",
        state="Ошибка связи",
    )
    dialog = ScaleMapPage([first, second])
    try:
        assert dialog.selected_entry == first
        assert "Сопоставление полей: Основной ассортимент" in dialog.details.text()
        assert "Цена: по отбору" in dialog.details.text()
        assert "1С: OK · 20.12.2026 10:00" in dialog.details.text()
        assert "Весы: Не проверялись" in dialog.details.text()

        dialog.table.selectRow(1)
        assert dialog.selected_entry == second
        assert "Сопоставление полей: Складской ассортимент" in dialog.details.text()
        assert "Цена: Розничная" in dialog.details.text()
        assert "Весы отключены в настройках." in dialog.details.text()
        assert dialog.open_source_button.isEnabled()
        assert dialog.open_assortment_button.isEnabled()
        assert dialog.open_scale_button.isEnabled()
        assert not dialog.plan_button.isEnabled()
    finally:
        dialog.deleteLater()


def test_choose_returns_action_for_selected_entry(qt: QApplication) -> None:
    first = entry("front")
    second = entry("back", enabled=False)
    dialog = ScaleMapPage([first, second])
    choices = []
    dialog.chosen.connect(choices.append)
    try:
        assert dialog.choose(ScaleMapAction.SOURCE)
        assert choices == [dialog.choice]
        assert dialog.choice is not None
        assert dialog.choice.action is ScaleMapAction.SOURCE
        assert dialog.choice.entry.id == "front"
    finally:
        dialog.deleteLater()

    dialog = ScaleMapPage([first, second])
    dialog.chosen.connect(choices.append)
    try:
        dialog.table.selectRow(1)
        assert not dialog.choose(ScaleMapAction.PLAN)
        assert dialog.choice is None
        assert len(choices) == 1
    finally:
        dialog.deleteLater()


def test_uuid_price_kind_falls_back_to_selection(qt: QApplication) -> None:
    value = "12345678-1234-1234-1234-123456789abc"
    item = ScaleMapEntry(
        "saved",
        "Прилавок",
        "Основная 1С",
        "Молочные товары",
        "Готовы",
        True,
        "Основной ассортимент",
        value,
    )
    dialog = ScaleMapPage([item])
    try:
        assert "Сопоставление полей: Основной ассортимент" in dialog.details.text()
        assert value not in dialog.details.text()
        assert "Цена: по отбору" in dialog.details.text()
    finally:
        dialog.deleteLater()


def test_geometry_buttons_fit_and_dialog_is_resizable(qt: QApplication) -> None:
    dialog = ScaleMapPage([entry("front"), entry("back", enabled=False)])
    try:
        dialog.show()
        qt.processEvents()
        # Windows округляет геометрию рамки при пересчёте физического DPI.
        assert abs(dialog.width() - 620) <= 1
        assert abs(dialog.height() - 450) <= 1
        assert dialog.minimumWidth() <= 620
        assert dialog.minimumWidth() < dialog.maximumWidth()
        buttons = (
            dialog.open_source_button,
            dialog.open_assortment_button,
            dialog.open_scale_button,
            dialog.plan_button,
            dialog.close_button,
        )
        for button in buttons:
            position = button.mapTo(dialog, QPoint(0, 0))
            assert position.x() >= 0
            assert position.y() >= 0
            assert position.x() + button.width() <= dialog.width()
            assert position.y() + button.height() <= dialog.height()
        assert dialog.plan_button.mapTo(dialog, QPoint(0, 0)).y() > (
            dialog.open_source_button.mapTo(dialog, QPoint(0, 0)).y()
        )
        dialog.resize(860, 560)
        qt.processEvents()
        assert abs(dialog.width() - 860) <= 1
        assert abs(dialog.height() - 560) <= 1
        dialog.resize(520, 360)
        qt.processEvents()
        assert dialog.width() <= 620
        assert dialog.width() >= dialog.minimumWidth()
    finally:
        dialog.deleteLater()


def test_adapter_resolves_canonical_relationships_and_disabled(
    qt: QApplication,
) -> None:
    uuid_price_kind = "12345678-1234-1234-1234-123456789abc"
    sources = {
        "retail": {
            "title": "Основная 1С",
            "url": "https://endpoint.invalid/secret",
        },
        "stock": {"title": "Складская 1С"},
    }
    mappings = {
        "milk-map": {
            "source": "retail",
            "title": "Сопоставление молочных",
            "entity": "Catalog_Goods",
        },
        "dry-map": {"source": "stock", "title": "Сопоставление бакалеи"},
    }
    profiles = {
        "milk": {
            "source": "retail",
            "mapping": "milk-map",
            "title": "Молочные товары",
            "price_kind_title": "  Розничная  ",
        },
        "dry": {
            "source": "stock",
            "mapping": "dry-map",
            "title": "Бакалея",
            "price_kind_title": uuid_price_kind,
        },
    }
    scales = {
        "front": {
            "name": "Прилавок",
            "profile": "milk",
            "host": "10.0.0.10",
            "password_env": "SECRET_PASSWORD",
        },
        "back": {"name": "Склад", "profile": "dry", "enabled": False},
    }
    back_check = ScaleMapCheck(
        "Весы", "Ошибка связи", status=ScaleMapCheckStatus.FAILED
    )
    checks = {
        "front": (
            ScaleMapCheck(
                "1С", "OK", "20.12.2026 10:00", status=ScaleMapCheckStatus.PASSED
            ),
        ),
        "back": (back_check,),
    }

    entries = scale_map_entries(sources, mappings, profiles, scales, checks)
    assert [item.id for item in entries] == ["front", "back"]

    front, back = entries
    assert front.scale == "Прилавок"
    assert front.source == "Основная 1С"
    assert front.assortment == "Молочные товары"
    assert front.state == "Проверено"
    assert front.enabled
    assert front.mapping_title == "Сопоставление молочных"
    assert front.price_kind == "Розничная"
    assert front.checks == checks["front"]

    assert back.enabled is False
    assert back.state == "Отключены"
    assert back.source == "Складская 1С"
    assert back.assortment == "Бакалея"
    assert back.mapping_title == "Сопоставление бакалеи"
    assert back.price_kind == "по отбору"
    assert back.checks == (back_check,)

    shown = repr(entries)
    for hidden in (
        "10.0.0.10",
        "SECRET_PASSWORD",
        "endpoint.invalid",
        "password_env",
        uuid_price_kind,
    ):
        assert hidden not in shown


def test_adapter_missing_and_wrong_refs_have_safe_fallbacks(
    qt: QApplication,
) -> None:
    sources = {"default": {}, "other": {"title": "Другая 1С"}}
    mappings = {
        "ok": {"source": "default", "title": "Рабочее сопоставление"},
        "untitled": {"source": "default", "title": ""},
        "no-source": {"title": "Без источника"},
        "ghost-source": {"source": "ghost", "title": "Несуществующий источник"},
        "other-map": {"source": "other", "title": "Другое сопоставление"},
    }
    profiles = {
        "no-map": {"source": "default", "title": "Без сопоставления"},
        "bad-map": {
            "source": "default",
            "mapping": "ghost",
            "title": "Битое сопоставление",
        },
        "no-profile-source": {
            "mapping": "ok",
            "title": "Без источника в профиле",
        },
        "no-mapping-source": {
            "source": "default",
            "mapping": "no-source",
            "title": "Без источника в сопоставлении",
        },
        "mismatch": {
            "source": "default",
            "mapping": "other-map",
            "title": "Чужой источник",
        },
        "missing-source": {
            "source": "default",
            "mapping": "ghost-source",
            "title": "Пропавший источник",
        },
        "untitled": {
            "source": "default",
            "mapping": "untitled",
            "title": "",
        },
        "good": {"source": "default", "mapping": "ok", "title": ""},
    }
    scales = {
        "missing-profile": {"name": "", "profile": "ghost"},
        "no-profile-ref": {"name": "Без ассортимента"},
        "profile-no-map": {"name": "1", "profile": "no-map"},
        "profile-bad-map": {"name": "2", "profile": "bad-map"},
        "profile-no-source": {"name": "3", "profile": "no-profile-source"},
        "mapping-no-source": {"name": "4", "profile": "no-mapping-source"},
        "source-mismatch": {"name": "5", "profile": "mismatch"},
        "source-missing": {"name": "6", "profile": "missing-source"},
        "untitled": {"name": "7", "profile": "untitled"},
        "pending": {"name": "8", "profile": "good"},
        "ok": {"name": "9", "profile": "good"},
    }
    failed_for_broken = ScaleMapCheck("1С", "OK", status=ScaleMapCheckStatus.FAILED)
    checks = {
        "pending": (
            ScaleMapCheck("1С", "Не проверялись", status=ScaleMapCheckStatus.PENDING),
        ),
        "ok": (ScaleMapCheck("1С", "OK", status=ScaleMapCheckStatus.PASSED),),
        "profile-bad-map": (failed_for_broken,),
    }

    entries = {
        item.id: item
        for item in scale_map_entries(sources, mappings, profiles, scales, checks)
    }

    missing = entries["missing-profile"]
    assert missing.scale == "Весы без названия"
    assert missing.source == "Источник не указан"
    assert missing.assortment == "Ассортимент не найден"
    assert missing.mapping_title == "Сопоставление не указано"
    assert missing.price_kind == "по отбору"
    assert missing.state == "Не настроено: ассортимент не найден"

    assert entries["no-profile-ref"].state == "Не настроено: не указан ассортимент"
    assert entries["no-profile-ref"].assortment == "Ассортимент не указан"

    no_map = entries["profile-no-map"]
    assert no_map.assortment == "Без сопоставления"
    assert no_map.mapping_title == "Сопоставление не указано"
    assert no_map.source == "Основная 1С"
    assert no_map.state == "Не настроено: не указано сопоставление полей"

    bad_map = entries["profile-bad-map"]
    assert bad_map.assortment == "Битое сопоставление"
    assert bad_map.mapping_title == "Сопоставление не найдено"
    assert bad_map.state == "Не настроено: сопоставление полей не найдено"
    assert bad_map.checks == (failed_for_broken,)

    no_profile_source = entries["profile-no-source"]
    assert no_profile_source.source == "Основная 1С"
    assert no_profile_source.mapping_title == "Рабочее сопоставление"
    assert no_profile_source.state == "Не настроено: не указан источник 1С"

    no_mapping_source = entries["mapping-no-source"]
    assert no_mapping_source.source == "Основная 1С"
    assert no_mapping_source.state == "Не настроено: не указан источник 1С"

    mismatch = entries["source-mismatch"]
    assert mismatch.source == "Другая 1С"
    assert mismatch.mapping_title == "Другое сопоставление"
    assert mismatch.state == "Не настроено: сопоставление от другого источника 1С"

    missing_source = entries["source-missing"]
    assert missing_source.source == "Источник не найден"
    assert missing_source.state == "Не настроено: источник 1С не найден"

    untitled = entries["untitled"]
    assert untitled.assortment == "Ассортимент без названия"
    assert untitled.mapping_title == "Без названия"
    assert untitled.state == "Ожидание проверки"

    pending = entries["pending"]
    assert pending.state == "Ожидание проверки"
    assert pending.checks == (
        ScaleMapCheck("1С", "Не проверялись", status=ScaleMapCheckStatus.PENDING),
    )
    assert entries["ok"].state == "Проверено"


def test_check_status_controls_row_state_separately_from_text(
    qt: QApplication,
) -> None:
    sources = {"default": {"title": "Основная 1С"}}
    mappings = {"m": {"source": "default", "title": "Сопоставление"}}
    profiles = {
        "p": {
            "source": "default",
            "mapping": "m",
            "title": "Молочные товары",
            "price_kind_title": "Розничная",
        }
    }
    scales = {
        key: {"name": key, "profile": "p"}
        for key in (
            "failed",
            "failed_two",
            "stale",
            "pending",
            "passed",
            "label_ignored",
        )
    }
    checks = {
        "failed": (
            ScaleMapCheck(
                "1С",
                "Ошибка связи",
                "20.12.2026 10:00",
                status=ScaleMapCheckStatus.FAILED,
            ),
            ScaleMapCheck(
                "Весы",
                "Устарело",
                "20.12.2026 09:00",
                status=ScaleMapCheckStatus.STALE,
            ),
            ScaleMapCheck(
                "Ассортимент", "Ожидание", status=ScaleMapCheckStatus.PENDING
            ),
        ),
        "failed_two": (
            ScaleMapCheck("1С", "OK", status=ScaleMapCheckStatus.FAILED),
            ScaleMapCheck("Весы", "OK", status=ScaleMapCheckStatus.FAILED),
            ScaleMapCheck("Прочее", "OK", status=ScaleMapCheckStatus.PASSED),
        ),
        "stale": (
            ScaleMapCheck(
                "1С", "Устарело", "20.12.2026 08:00", status=ScaleMapCheckStatus.STALE
            ),
            ScaleMapCheck("Весы", "Ожидание", status=ScaleMapCheckStatus.PENDING),
            ScaleMapCheck("Ассортимент", "OK", status=ScaleMapCheckStatus.PASSED),
        ),
        "pending": (
            ScaleMapCheck("1С", "Не проверялись", status=ScaleMapCheckStatus.PENDING),
            ScaleMapCheck("Весы", "OK", status=ScaleMapCheckStatus.PASSED),
        ),
        "passed": (
            ScaleMapCheck(
                "1С", "Произвольная подпись", status=ScaleMapCheckStatus.PASSED
            ),
            ScaleMapCheck("Весы", "OK", status=ScaleMapCheckStatus.PASSED),
        ),
        "label_ignored": (
            ScaleMapCheck("1С", "Ожидание проверки", status=ScaleMapCheckStatus.PASSED),
        ),
    }

    entries = {
        item.id: item
        for item in scale_map_entries(sources, mappings, profiles, scales, checks)
    }

    assert entries["failed"].state == "Ошибка проверки: 1С"
    assert entries["failed_two"].state == "Ошибка проверки: 1С, Весы"
    assert entries["stale"].state == "Проверки устарели"
    assert entries["pending"].state == "Ожидание проверки"
    assert entries["passed"].state == "Проверено"
    assert entries["label_ignored"].state == "Проверено"

    dialog = ScaleMapPage([entries["failed"], entries["stale"]])
    try:
        assert "1С: Ошибка связи · 20.12.2026 10:00" in dialog.details.text()
        assert "Весы: Устарело · 20.12.2026 09:00" in dialog.details.text()
        dialog.table.selectRow(1)
        assert "1С: Устарело · 20.12.2026 08:00" in dialog.details.text()
    finally:
        dialog.deleteLater()


def test_narrow_580_table_has_no_horizontal_scroll_and_short_error(
    qt: QApplication,
) -> None:
    failed = entry(
        "front",
        state="Ошибка проверки: 1С, Весы",
        checks=(
            ScaleMapCheck("1С", "Ошибка связи", status=ScaleMapCheckStatus.FAILED),
            ScaleMapCheck("Весы", "Нет связи", status=ScaleMapCheckStatus.FAILED),
        ),
    )
    dialog = ScaleMapPage([failed, entry("back")])
    try:
        dialog.resize(580, 420)
        dialog.show()
        qt.processEvents()
        assert abs(dialog.width() - 580) <= 1
        assert abs(dialog.height() - 420) <= 1
        table = dialog.table
        assert table.horizontalScrollBar().maximum() == 0
        assert not table.horizontalScrollBar().isVisible()
        assert (
            sum(table.columnWidth(column) for column in range(table.columnCount()))
            <= table.viewport().width()
        )
        status = table.item(0, 3)
        assert status is not None
        assert status.text() == "Ошибка: 1С +1"
        assert status.toolTip() == "Ошибка проверки: 1С, Весы"
        assert "1С: Ошибка связи" in dialog.details.text()
        assert "Весы: Нет связи" in dialog.details.text()
    finally:
        dialog.deleteLater()


def test_empty_state_disables_actions(qt: QApplication) -> None:
    dialog = ScaleMapPage([])
    try:
        assert dialog.table.rowCount() == 0
        assert not dialog.empty.isHidden()
        assert dialog.details.isHidden()
        assert dialog.selected_entry is None
        assert not dialog.open_source_button.isEnabled()
        assert not dialog.open_assortment_button.isEnabled()
        assert not dialog.open_scale_button.isEnabled()
        assert not dialog.plan_button.isEnabled()
        assert dialog.close_button.isEnabled()
        assert not dialog.choose(ScaleMapAction.SOURCE)
        assert dialog.choice is None
    finally:
        dialog.deleteLater()
