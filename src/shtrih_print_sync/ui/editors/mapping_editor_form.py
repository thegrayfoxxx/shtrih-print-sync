"""Секции формы сопоставления полей и область результатов проверки."""

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...application.mapping import _text
from ..widgets.icons import icon_button
from ..widgets.operator import ActionRow
from .mapping_options import SHELF_LIFE_UNITS

HINT = (
    "Поля выбираются из уже прочитанных метаданных источника. "
    "Сохранение меняет только сопоставление в настройках, а не данные 1С."
)
LEGACY_RULE_HINT = (
    "Сохранённое правило обмена УНФ используется вместо полей ПЛУ и кода "
    "этикетки и сохранится при записи."
)
SKU_HINT = "ПЛУ и код этикетки берутся из регистра SKU УНФ."


def _form(parent: QWidget | None = None) -> QFormLayout:
    form = QFormLayout(parent)
    form.setContentsMargins(0, 0, 0, 0)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    return form


class MappingEditorForm(QWidget):
    def _build_form(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.source_label = QLabel()
        self.source_label.setObjectName("subtitle")
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)
        hint = QLabel(HINT)
        hint.setObjectName("subtitle")
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.scroll_area = scroll
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        body.addWidget(hint)

        general = _form()
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Например, «Основные поля»")
        self.title_edit.setAccessibleName("Название сопоставления")
        general.addRow("Название сопоставления", self.title_edit)
        body.addLayout(general)

        self._build_goods(body)
        self._build_optional(body)
        self._build_prices(body)
        self._build_status(body)
        body.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        self._build_actions(layout)

    def _build_goods(self, body: QVBoxLayout) -> None:
        goods_group = QGroupBox("Товары")
        goods_layout = QVBoxLayout(goods_group)
        goods_layout.setContentsMargins(10, 10, 10, 10)
        goods_layout.setSpacing(6)
        self._catalog_form = _form()
        self.catalog = QComboBox()
        self.catalog.setAccessibleName("Справочник товаров")
        self._catalog_form.addRow("Справочник товаров", self.catalog)
        self.goods: dict[str, QComboBox] = {}
        for role, caption in (
            ("name", "Название товара"),
            ("plu", "Номер на весах (ПЛУ)"),
            ("code", "Код товара для этикетки"),
        ):
            combo = QComboBox()
            combo.setAccessibleName(caption)
            self.goods[role] = combo
            self._catalog_form.addRow(caption, combo)
        self.plu = self.goods["plu"]
        self.code = self.goods["code"]
        self.use_sku = QCheckBox("Брать ПЛУ и код этикетки из SKU УНФ")
        self.use_sku.setAccessibleName("Брать ПЛУ и код из SKU УНФ")
        self._catalog_form.addRow(self.use_sku)
        self.sku_hint = QLabel(SKU_HINT)
        self.sku_hint.setObjectName("subtitle")
        self.sku_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.sku_hint.setWordWrap(True)
        self._catalog_form.addRow(self.sku_hint)

        self.exchange_rule_label = QLabel("Правило обмена УНФ")
        self.exchange_rule = QLineEdit()
        self.exchange_rule.setReadOnly(True)
        self.exchange_rule.setAccessibleName("Сохранённое правило обмена УНФ")
        self._catalog_form.addRow(self.exchange_rule_label, self.exchange_rule)
        self.legacy_hint = QLabel(LEGACY_RULE_HINT)
        self.legacy_hint.setObjectName("subtitle")
        self.legacy_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.legacy_hint.setWordWrap(True)
        self._catalog_form.addRow(self.legacy_hint)

        self.product_key = QComboBox()
        self.product_key.setAccessibleName("Ключ товара в справочнике")
        self._catalog_form.addRow("Ключ товара в справочнике", self.product_key)
        goods_layout.addLayout(self._catalog_form)
        body.addWidget(goods_group)

    def _build_optional(self, body: QVBoxLayout) -> None:
        optional_group = QGroupBox("Описание и срок годности")
        optional_layout = QVBoxLayout(optional_group)
        optional_layout.setContentsMargins(10, 10, 10, 10)
        optional_layout.setSpacing(6)
        self._description_form = _form()
        self.description_mode = QComboBox()
        self.description_mode.addItem("Автоматически (правила УНФ)", "auto")
        self.description_mode.addItem("Не читать (явно отключено)", "disabled")
        self.description_mode.addItem("Поле источника", "custom")
        self.description_mode.setAccessibleName("Режим чтения описания товара")
        self._description_form.addRow("Описание товара", self.description_mode)
        self.description_field = QComboBox()
        self.description_field.setAccessibleName("Поле описания товара")
        self._description_form.addRow("Поле описания", self.description_field)
        self.description_hint = QLabel()
        self.description_hint.setObjectName("subtitle")
        self.description_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.description_hint.setWordWrap(True)
        self._description_form.addRow(self.description_hint)
        optional_layout.addLayout(self._description_form)

        self._shelf_life_form = _form()
        self.shelf_life_mode = QComboBox()
        self.shelf_life_mode.addItem("Автоматически (правила УНФ)", "auto")
        self.shelf_life_mode.addItem("Не читать (явно отключено)", "disabled")
        self.shelf_life_mode.addItem("Поле источника", "custom")
        self.shelf_life_mode.setAccessibleName("Режим чтения срока годности")
        self._shelf_life_form.addRow("Срок годности", self.shelf_life_mode)
        self.shelf_life_field = QComboBox()
        self.shelf_life_field.setAccessibleName("Поле срока годности")
        self._shelf_life_form.addRow("Поле срока годности", self.shelf_life_field)
        self.shelf_life_unit_mode = QComboBox()
        self.shelf_life_unit_mode.addItem("Не выбрано", "")
        self.shelf_life_unit_mode.addItem("Поле единицы в источнике", "field")
        self.shelf_life_unit_mode.addItem("Фиксированная единица", "fixed")
        self.shelf_life_unit_mode.setAccessibleName(
            "Способ определения единицы срока годности"
        )
        self._shelf_life_form.addRow(
            "Единица срока годности", self.shelf_life_unit_mode
        )
        self.shelf_life_unit_field = QComboBox()
        self.shelf_life_unit_field.setAccessibleName("Поле единицы срока годности")
        self._shelf_life_form.addRow("Поле единицы", self.shelf_life_unit_field)
        self.shelf_life_unit = QComboBox()
        self._set_shelf_life_unit_options(self.shelf_life_unit, "")
        self.shelf_life_unit.setAccessibleName("Фиксированная единица срока годности")
        self._shelf_life_form.addRow("Фиксированная единица", self.shelf_life_unit)
        self.shelf_life_hint = QLabel()
        self.shelf_life_hint.setObjectName("subtitle")
        self.shelf_life_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.shelf_life_hint.setWordWrap(True)
        self._shelf_life_form.addRow(self.shelf_life_hint)
        optional_layout.addLayout(self._shelf_life_form)
        body.addWidget(optional_group)

    def _set_shelf_life_unit_options(self, combo: QComboBox, current: str = "") -> None:
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem("Дни (days)", "days")
            combo.addItem("Месяцы (months)", "months")
            preferred = _text(current)
            if preferred and preferred not in SHELF_LIFE_UNITS:
                combo.addItem(f"{preferred} — недопустимо", preferred)
                combo.setCurrentIndex(combo.count() - 1)
            elif preferred:
                combo.setCurrentIndex(combo.findData(preferred))
            else:
                combo.setCurrentIndex(0)

    def _build_prices(self, body: QVBoxLayout) -> None:
        price_group = QGroupBox("Цена за кг")
        price_layout = QVBoxLayout(price_group)
        price_layout.setContentsMargins(10, 10, 10, 10)
        price_layout.setSpacing(6)
        price_form = _form()
        self.price_mode = QComboBox()
        self.price_mode.addItem("Цена в карточке товара", "inline")
        self.price_mode.addItem("Отдельный набор цен", "separate")
        self.price_mode.setAccessibleName("Источник цены")
        price_form.addRow("Источник цены", self.price_mode)
        price_layout.addLayout(price_form)

        self.inline = QWidget()
        inline_form = _form(self.inline)
        self.inline_price = QComboBox()
        self.inline_price.setAccessibleName("Поле с ценой")
        inline_form.addRow("Поле с ценой", self.inline_price)
        price_layout.addWidget(self.inline)

        self.separate = QWidget()
        separate_form = _form(self.separate)
        self.register = QComboBox()
        self.register.setAccessibleName("Набор цен")
        separate_form.addRow("Набор цен", self.register)
        self.price_product_key = QComboBox()
        self.price_product_key.setAccessibleName("Ссылка на товар в ценах")
        separate_form.addRow("Ссылка на товар в ценах", self.price_product_key)
        self.price_value = QComboBox()
        self.price_value.setAccessibleName("Поле с ценой")
        separate_form.addRow("Поле с ценой", self.price_value)
        self.period = QComboBox()
        self.period.setAccessibleName("Период цены")
        separate_form.addRow("Период цены", self.period)
        price_layout.addWidget(self.separate)
        body.addWidget(price_group)

    def _build_status(self, body: QVBoxLayout) -> None:
        self.error = QLabel()
        self.error.setObjectName("inlineError")
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.setAccessibleName("Ошибка полей сопоставления")
        self.error.hide()
        body.addWidget(self.error)

        self.sample_success = QLabel()
        self.sample_success.setObjectName("status")
        self.sample_success.setTextFormat(Qt.TextFormat.PlainText)
        self.sample_success.setWordWrap(True)
        self.sample_success.setAccessibleName("Результат проверки полей")
        self.sample_success.hide()
        body.addWidget(self.sample_success)

        self.sample_error = QLabel()
        self.sample_error.setObjectName("inlineError")
        self.sample_error.setTextFormat(Qt.TextFormat.PlainText)
        self.sample_error.setWordWrap(True)
        self.sample_error.setAccessibleName("Ошибка проверки полей")
        self.sample_error.hide()
        body.addWidget(self.sample_error)

    def _build_actions(self, layout: QVBoxLayout) -> None:
        row = ActionRow()
        row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        actions = row.controls
        actions.setSpacing(6)
        self.check_button = icon_button("Проверить поля", "view", "secondaryButton")
        self.check_button.setToolTip(
            "Прочитать до 3 первых строк из 1С только для проверки полей. "
            "Данные в 1С не записываются."
        )
        self.check_button.setAccessibleName("Проверить поля по образцу")
        actions.addWidget(self.check_button)
        actions.addStretch(1)
        self.save_button = icon_button("Сохранить", "save", "primaryButton")
        actions.addWidget(self.save_button)
        self.cancel_button = icon_button("Отмена", "back", "secondaryButton")
        actions.addWidget(self.cancel_button)
        layout.addWidget(row)
