"""Редактор именованного сопоставления полей 1С и проверка его образцом.

Компонент не читает настройки, не открывает подключение и ничего не
записывает. Администратор передаёт уже прочитанную схему ``PublishedSchema``,
идентификатор и название источника, а также текущее сопоставление, если оно
редактируется. Редактор возвращает канонический словарь технических полей:

``source``, ``title``, ``entity``, ``plu``, ``code``, ``name``, ``price``,
``product_key``, ``code_source``, ``exchange_rule`` и вложенный раздел
``prices`` с полями ``entity``, ``product_key``, ``value``, ``period``.

Бизнес-настройки ассортимента (отборы, выбранные товары, вид цены, правила
цен и сокращения названий) в сопоставление не входят. Форму и миграцию
сопоставлений по-прежнему определяет :mod:`shtrih_print_sync.config`, а
встраивание окна и выполнение асинхронной проверки — администратор.

Проверка «Проверить поля» необязательна. Администратор подключается к
сигналу :attr:`MappingEditorDialog.sample_requested`, сам читает схему и
вызывает :func:`sample_mapping`, затем показывает результат через
:meth:`MappingEditorDialog.show_sample_result` либо
:meth:`MappingEditorDialog.show_sample_error`.
"""

from collections.abc import Mapping, Sequence

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .application.drafts import MappingDraft
from .application.mapping import (
    _SHELF_LIFE_FIELD_TYPES,
    _SHELF_LIFE_UNIT_TYPES,
    PERIOD_TYPES,
    UNF_DEFAULT_DESCRIPTION_FIELD,
    UNF_DEFAULT_SHELF_LIFE_FIELD,
    UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD,
    _text,
)
from .application.mapping import validate_mapping as validate_mapping
from .application.mapping_sample import PRICE_REGISTER_NOTE as PRICE_REGISTER_NOTE
from .application.mapping_sample import SAMPLE_LIMIT as SAMPLE_LIMIT
from .application.mapping_sample import MappingSample as MappingSample
from .application.mapping_sample import MappingSampleSection as MappingSampleSection
from .application.mapping_sample import _entity_title
from .domain.schema import (
    CATALOG_NAMES,
    LINK,
    NUMBER_OR_TEXT,
    PRICE_REGISTER_NAMES,
    ROLE_FIELDS,
    TEXT,
    UNF_CATALOG,
    UNF_PRICES,
    UNF_SKU,
    Fields,
    PublishedSchema,
    can_use_sku,
    unambiguous,
)
from .domain.settings import (
    SHELF_LIFE_UNITS as SHELF_LIFE_UNIT_VALUES,
)
from .icons import icon_button
from .infrastructure.mapping_sample import sample_mapping as sample_mapping
from .presentation.mapping_sample import format_mapping_sample as format_mapping_sample

TITLE = "Сопоставление полей 1С"
HINT = (
    "Поля выбираются из уже прочитанных метаданных источника. "
    "Сохранение меняет только сопоставление в настройках, а не данные 1С."
)
LEGACY_RULE_HINT = (
    "Сохранённое правило обмена УНФ используется вместо полей ПЛУ и кода "
    "этикетки и сохранится при записи."
)
SKU_HINT = "ПЛУ и код этикетки берутся из регистра SKU УНФ."
SHELF_LIFE_UNITS = tuple(sorted(SHELF_LIFE_UNIT_VALUES))
_DESCRIPTION_SUGGESTIONS = (
    "Комментарий",
    "Описание",
    "ОписаниеТовара",
    "Description",
)
_SHELF_LIFE_SUGGESTIONS = (
    "СрокГодности",
    "СрокГодностиДней",
    "СрокДней",
    "ShelfLife",
    "ShelfLifeDays",
)
_SHELF_LIFE_UNIT_SUGGESTIONS = (
    "ЕдиницаИзмеренияСрокаГодности",
    "ЕдиницаСрока",
    "ЕдиницаИзмеренияСрокаГодности_Key",
    "ShelfLifeUnit",
)


def _form(parent: QWidget | None = None) -> QFormLayout:
    form = QFormLayout(parent)
    form.setContentsMargins(0, 0, 0, 0)
    form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    return form


def _selected(combo: QComboBox) -> str:
    value = combo.currentData()
    return value if isinstance(value, str) else ""


def _set_field_options(
    combo: QComboBox,
    fields: Fields,
    role: str,
    types: frozenset[str],
    current: str = "",
    *,
    preferred_names: Sequence[str] = (),
) -> None:
    options = sorted(name for name, kind in fields.items() if kind in types)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Выберите значение", "")
        for name in options:
            combo.addItem(name, name)
        preferred = _text(current)
        if preferred and preferred not in options:
            if preferred in fields:
                combo.addItem(
                    f"{preferred} — неподходящий тип {fields[preferred]}", preferred
                )
            else:
                combo.addItem(f"{preferred} — нет в источнике", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            suggested = unambiguous(
                tuple(preferred_names) or ROLE_FIELDS[role], options
            )
            combo.setCurrentIndex(combo.findData(suggested) if suggested else 0)


def _set_entity_options(
    combo: QComboBox,
    names: Mapping[str, object],
    current: str = "",
    *,
    register: bool = False,
) -> None:
    options = sorted(names)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Выберите значение", "")
        for name in options:
            combo.addItem(_entity_title(name), name)
        preferred = _text(current)
        if preferred and preferred not in options:
            combo.addItem(f"{_entity_title(preferred)} — нет в метаданных", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            if register:
                suggested = (
                    UNF_PRICES
                    if UNF_SKU in options and UNF_PRICES in options
                    else unambiguous(PRICE_REGISTER_NAMES, options)
                )
            else:
                suggested = unambiguous(CATALOG_NAMES, options)
            if not suggested and len(options) == 1:
                suggested = options[0]
            combo.setCurrentIndex(combo.findData(suggested) if suggested else 0)


def _set_period_options(combo: QComboBox, fields: Fields, current: str = "") -> None:
    options = sorted(name for name, kind in fields.items() if kind in PERIOD_TYPES)
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Без периода", "")
        for name in options:
            combo.addItem(name, name)
        preferred = _text(current)
        if preferred and preferred not in options:
            combo.addItem(f"{preferred} — нет в источнике", preferred)
            combo.setCurrentIndex(combo.count() - 1)
        elif preferred:
            combo.setCurrentIndex(combo.findData(preferred))
        else:
            combo.setCurrentIndex(0)


class MappingEditorDialog(QDialog):
    """Редактор одного сопоставления полей для уже выбранного источника 1С."""

    sample_requested = Signal()

    def __init__(
        self,
        schema: PublishedSchema,
        source_id: str,
        source_title: str = "",
        mapping: Mapping[str, object] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.schema = schema
        self.source_id = _text(source_id)
        self.source_title = _text(source_title)
        self._existing: dict[str, object] = (
            dict(mapping) if isinstance(mapping, Mapping) else {}
        )
        self._input_source = _text(self._existing.get("source"))
        self._source_conflict = bool(
            self._input_source and self._input_source != self.source_id
        )
        self._legacy_rule = _text(self._existing.get("exchange_rule"))
        self._existing_sku = _text(self._existing.get("code_source")) == "unf_sku"
        prices = self._existing.get("prices")
        self._has_prices = "prices" in self._existing
        self._existing_prices: Mapping[str, object] = (
            prices if isinstance(prices, Mapping) else {}
        )
        self._loading = True
        self._pending_mapping: dict[str, object] | None = None
        self._sample_stale = False
        self._accepted_mapping: dict[str, object] | None = None
        self.setWindowTitle(TITLE)
        self.setMinimumSize(460, 320)
        self.resize(600, 680)
        self._build()
        self._load()
        self._loading = False
        self._sync_visibility()
        self._validate_live(force=bool(self._existing))
        self.title_edit.setFocus()

    @property
    def accepted_mapping(self) -> dict[str, object] | None:
        return (
            dict(self._accepted_mapping) if self._accepted_mapping is not None else None
        )

    def _build(self) -> None:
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
        layout.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.scroll_area = scroll
        content = QWidget()
        body = QVBoxLayout(content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)

        general = _form()
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Например, «Основные поля»")
        self.title_edit.setAccessibleName("Название сопоставления")
        general.addRow("Название сопоставления", self.title_edit)
        body.addLayout(general)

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
        body.addStretch(1)

        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.check_button = icon_button("Проверить поля", "view", "secondaryButton")
        self.check_button.setToolTip(
            "Прочитать до 3 первых строк из 1С только для проверки полей. "
            "Данные в 1С не записываются."
        )
        self.check_button.setAccessibleName("Проверить поля по образцу")
        self.check_button.clicked.connect(self._check_fields)
        actions.addWidget(self.check_button)
        actions.addStretch(1)
        self.save_button = icon_button("Сохранить", "save", "primaryButton")
        self.save_button.clicked.connect(self.accept)
        actions.addWidget(self.save_button)
        self.cancel_button = icon_button("Отмена", "back", "secondaryButton")
        self.cancel_button.clicked.connect(self.reject)
        actions.addWidget(self.cancel_button)
        layout.addLayout(actions)

        self.catalog.currentIndexChanged.connect(self._catalog_changed)
        self.register.currentIndexChanged.connect(self._register_changed)
        self.price_mode.currentIndexChanged.connect(self._mode_changed)
        self.use_sku.toggled.connect(self._sku_changed)
        self.title_edit.textChanged.connect(self._changed)
        self.description_mode.currentIndexChanged.connect(
            self._description_mode_changed
        )
        self.description_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_mode.currentIndexChanged.connect(self._shelf_life_mode_changed)
        self.shelf_life_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_unit_mode.currentIndexChanged.connect(
            self._shelf_life_unit_mode_changed
        )
        self.shelf_life_unit_field.currentIndexChanged.connect(self._changed)
        self.shelf_life_unit.currentIndexChanged.connect(self._changed)
        for combo in (
            *self.goods.values(),
            self.product_key,
            self.inline_price,
            self.price_product_key,
            self.price_value,
            self.period,
        ):
            combo.currentIndexChanged.connect(self._changed)

    def _load(self) -> None:
        label = self.source_title or self.source_id
        self.source_label.setText(
            f"Источник 1С: {label}" if label else "Источник 1С не выбран."
        )
        existing_title = self._existing.get("title")
        title = existing_title.strip() if isinstance(existing_title, str) else ""
        self.title_edit.setText(title or self.source_title)
        self.exchange_rule.setText(self._legacy_rule)
        self.price_mode.setCurrentIndex(1 if self._has_prices else 0)
        self._load_optional_modes()
        entity = _text(self._existing.get("entity"))
        _set_entity_options(self.catalog, self.schema.catalogs, entity)
        _populate_current = {
            role: _text(self._existing.get(role))
            for role in ("name", "plu", "code", "price", "product_key")
        }
        for key in ("description_field", "shelf_life_field", "shelf_life_unit_field"):
            raw = self._existing.get(key)
            if isinstance(raw, str):
                _populate_current[key] = raw
        sku_checked = self._existing_sku if self._existing else None
        self._populate_catalog_fields(_populate_current, sku_checked=sku_checked)
        register = _text(self._existing_prices.get("entity"))
        _set_entity_options(
            self.register, self.schema.registers, register, register=True
        )
        register_current = (
            {
                "product_key": _text(self._existing_prices.get("product_key")),
                "value": _text(self._existing_prices.get("value")),
                "price_product_key": _text(self._existing_prices.get("product_key")),
                "price_value": _text(self._existing_prices.get("value")),
                "period": _text(self._existing_prices.get("period")),
            }
            if self._existing_prices
            else None
        )
        self._populate_register_fields(register_current)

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

    def _load_optional_modes(self) -> None:
        self._shelf_unit_conflict: tuple[str, str] | None = None
        existing = self._existing

        def mode_value(key: str) -> str:
            if key not in existing:
                return "auto"
            value = existing[key]
            if value is False:
                return "disabled"
            if isinstance(value, str):
                return "custom"
            return "auto"

        description_mode = mode_value("description_field")
        shelf_life_mode = mode_value("shelf_life_field")
        with QSignalBlocker(self.description_mode):
            self.description_mode.setCurrentIndex(
                max(self.description_mode.findData(description_mode), 0)
            )
        with QSignalBlocker(self.shelf_life_mode):
            self.shelf_life_mode.setCurrentIndex(
                max(self.shelf_life_mode.findData(shelf_life_mode), 0)
            )

        unit_index = self.shelf_life_unit_mode.findData("")
        if shelf_life_mode == "custom":
            has_unit_field = "shelf_life_unit_field" in existing
            has_fixed_unit = "shelf_life_unit" in existing
            if has_unit_field and has_fixed_unit:
                raw_field = existing.get("shelf_life_unit_field")
                raw_fixed = existing.get("shelf_life_unit")
                self._shelf_unit_conflict = (
                    _text(raw_field),
                    _text(raw_fixed),
                )
                self.shelf_life_unit_mode.addItem(
                    "Заданы оба варианта — выберите один", "conflict"
                )
                unit_index = self.shelf_life_unit_mode.findData("conflict")
            elif has_unit_field:
                unit_index = self.shelf_life_unit_mode.findData("field")
            elif has_fixed_unit:
                unit_index = self.shelf_life_unit_mode.findData("fixed")
                raw_fixed = existing.get("shelf_life_unit")
                self._set_shelf_life_unit_options(
                    self.shelf_life_unit,
                    raw_fixed if isinstance(raw_fixed, str) else "",
                )
        with QSignalBlocker(self.shelf_life_unit_mode):
            self.shelf_life_unit_mode.setCurrentIndex(max(unit_index, 0))

    def _populate_optional_fields(self, values: Mapping[str, str]) -> None:
        fields = self.schema.catalogs.get(_selected(self.catalog), {})
        _set_field_options(
            self.description_field,
            fields,
            "name",
            TEXT,
            values.get("description_field", ""),
            preferred_names=_DESCRIPTION_SUGGESTIONS,
        )
        _set_field_options(
            self.shelf_life_field,
            fields,
            "name",
            _SHELF_LIFE_FIELD_TYPES,
            values.get("shelf_life_field", ""),
            preferred_names=_SHELF_LIFE_SUGGESTIONS,
        )
        _set_field_options(
            self.shelf_life_unit_field,
            fields,
            "name",
            _SHELF_LIFE_UNIT_TYPES,
            values.get("shelf_life_unit_field", ""),
            preferred_names=_SHELF_LIFE_UNIT_SUGGESTIONS,
        )

    def _populate_catalog_fields(
        self,
        current: Mapping[str, str] | None = None,
        *,
        sku_checked: bool | None = None,
    ) -> None:
        fields = self.schema.catalogs.get(_selected(self.catalog), {})
        values = current or {}
        _set_field_options(
            self.goods["name"], fields, "name", TEXT, values.get("name", "")
        )
        _set_field_options(
            self.goods["plu"],
            fields,
            "plu",
            NUMBER_OR_TEXT,
            values.get("plu", ""),
        )
        _set_field_options(
            self.goods["code"],
            fields,
            "code",
            NUMBER_OR_TEXT,
            values.get("code", ""),
        )
        _set_field_options(
            self.inline_price,
            fields,
            "price",
            NUMBER_OR_TEXT,
            values.get("price", ""),
        )
        _set_field_options(
            self.product_key,
            fields,
            "product_key",
            LINK,
            values.get("product_key", ""),
        )
        self._populate_optional_fields(values)
        can_use_sku = self._can_use_sku()
        if self._legacy_rule:
            target_sku = False
            visible_sku = False
        elif sku_checked is not None:
            target_sku = sku_checked
            visible_sku = can_use_sku or sku_checked
        else:
            target_sku = can_use_sku
            visible_sku = can_use_sku
        with QSignalBlocker(self.use_sku):
            self.use_sku.setChecked(bool(target_sku))
            self.use_sku.setVisible(visible_sku)

    def _populate_register_fields(
        self, current: Mapping[str, str] | None = None
    ) -> None:
        fields = self.schema.registers.get(_selected(self.register), {})
        values = current or {}
        _set_field_options(
            self.price_product_key,
            fields,
            "price_product_key",
            LINK,
            values.get("price_product_key", ""),
        )
        _set_field_options(
            self.price_value,
            fields,
            "price_value",
            NUMBER_OR_TEXT,
            values.get("price_value", ""),
        )
        _set_period_options(self.period, fields, values.get("period", ""))

    def _can_use_sku(self) -> bool:
        return can_use_sku(self.schema, _selected(self.catalog))

    def _catalog_changed(self) -> None:
        if self._loading:
            return
        self._populate_catalog_fields(None)
        self._changed()

    def _register_changed(self) -> None:
        if self._loading:
            return
        self._populate_register_fields(None)
        self._changed()

    def _mode_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _sku_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _description_mode_changed(self) -> None:
        if self._loading:
            return
        self._changed()

    def _shelf_life_mode_changed(self) -> None:
        if self._loading:
            return
        if _selected(self.shelf_life_mode) == "custom" and not _selected(
            self.shelf_life_unit_mode
        ):
            fields = self._catalog_fields()
            if fields.get(UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD) in _SHELF_LIFE_UNIT_TYPES:
                with QSignalBlocker(self.shelf_life_unit_mode):
                    self.shelf_life_unit_mode.setCurrentIndex(
                        self.shelf_life_unit_mode.findData("field")
                    )
                if not _selected(self.shelf_life_unit_field):
                    index = self.shelf_life_unit_field.findData(
                        UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD
                    )
                    if index >= 0:
                        with QSignalBlocker(self.shelf_life_unit_field):
                            self.shelf_life_unit_field.setCurrentIndex(index)
            else:
                with QSignalBlocker(self.shelf_life_unit_mode):
                    self.shelf_life_unit_mode.setCurrentIndex(
                        self.shelf_life_unit_mode.findData("fixed")
                    )
                if _selected(self.shelf_life_unit) not in SHELF_LIFE_UNITS:
                    with QSignalBlocker(self.shelf_life_unit):
                        self.shelf_life_unit.setCurrentIndex(0)
        self._changed()

    def _shelf_life_unit_mode_changed(self) -> None:
        if self._loading:
            return
        unit_mode = _selected(self.shelf_life_unit_mode)
        if unit_mode != "conflict":
            self._shelf_unit_conflict = None
        if (
            unit_mode == "fixed"
            and _selected(self.shelf_life_unit) not in SHELF_LIFE_UNITS
        ):
            with QSignalBlocker(self.shelf_life_unit):
                self.shelf_life_unit.setCurrentIndex(0)
        self._changed()

    def _catalog_fields(self) -> Fields:
        return self.schema.catalogs.get(_selected(self.catalog), {})

    def _description_hint_text(self) -> str:
        fields = self._catalog_fields()
        mode = _selected(self.description_mode)
        if mode == "disabled":
            return "Описание товара не читается: чтение явно отключено."
        if mode == "auto":
            if _selected(self.catalog) != UNF_CATALOG:
                return (
                    "Автоматически описание не читается: для выбранного "
                    "справочника нет поля УНФ по умолчанию."
                )
            field = UNF_DEFAULT_DESCRIPTION_FIELD
            if field not in fields:
                return (
                    f"Поле УНФ «{field}» отсутствует в метаданных источника — "
                    "описание автоматически не читается."
                )
            if fields[field] not in TEXT:
                return (
                    f"Поле УНФ «{field}» имеет неподходящий тип {fields[field]} — "
                    "описание не будет прочитано."
                )
            return f"Автоматически читается поле УНФ «{field}»."
        if mode == "custom":
            field = _selected(self.description_field)
            if not field:
                return "Выберите поле описания товара в источнике."
            if field not in fields:
                return f"Поле «{field}» отсутствует в метаданных источника."
            if fields[field] not in TEXT:
                return (
                    f"Поле «{field}» имеет неподходящий тип {fields[field]} "
                    "для описания товара."
                )
            return f"Описание товара читается из поля «{field}»."
        return ""

    def _shelf_life_hint_text(self) -> str:
        fields = self._catalog_fields()
        mode = _selected(self.shelf_life_mode)
        if mode == "disabled":
            return "Срок годности не читается: чтение явно отключено."
        if mode == "auto":
            if _selected(self.catalog) != UNF_CATALOG:
                return (
                    "Автоматически срок годности не читается: для выбранного "
                    "справочника нет полей УНФ по умолчанию."
                )
            field = UNF_DEFAULT_SHELF_LIFE_FIELD
            unit = UNF_DEFAULT_SHELF_LIFE_UNIT_FIELD
            if field not in fields and unit not in fields:
                return (
                    f"Поля УНФ «{field}» и «{unit}» отсутствуют в метаданных "
                    "источника — срок годности автоматически не читается."
                )
            if field not in fields:
                return (
                    f"Поле УНФ «{field}» отсутствует в метаданных источника — "
                    "срок годности автоматически не читается."
                )
            if unit not in fields:
                return (
                    f"Поле УНФ «{unit}» отсутствует в метаданных источника — "
                    "срок годности автоматически не читается."
                )
            if fields[field] not in _SHELF_LIFE_FIELD_TYPES:
                return (
                    f"Поле УНФ «{field}» имеет неподходящий тип {fields[field]} — "
                    "срок годности не будет прочитан."
                )
            if fields[unit] not in _SHELF_LIFE_UNIT_TYPES:
                return (
                    f"Поле УНФ «{unit}» имеет неподходящий тип {fields[unit]} — "
                    "срок годности не будет прочитан."
                )
            return f"Автоматически читаются поля УНФ «{field}» и «{unit}»."
        if mode == "custom":
            field = _selected(self.shelf_life_field)
            if not field:
                return "Выберите поле срока годности в источнике."
            if field not in fields:
                return f"Поле «{field}» отсутствует в метаданных источника."
            if fields[field] not in _SHELF_LIFE_FIELD_TYPES:
                return (
                    f"Поле «{field}» имеет неподходящий тип {fields[field]} "
                    "для срока годности."
                )
            unit_mode = _selected(self.shelf_life_unit_mode)
            if unit_mode == "field":
                unit_field = _selected(self.shelf_life_unit_field)
                if not unit_field:
                    return "Выберите поле единицы срока годности в источнике."
                if unit_field not in fields:
                    return (
                        f"Поле единицы «{unit_field}» отсутствует в метаданных "
                        "источника."
                    )
                if fields[unit_field] not in _SHELF_LIFE_UNIT_TYPES:
                    return (
                        f"Поле единицы «{unit_field}» имеет неподходящий тип "
                        f"{fields[unit_field]}."
                    )
                return (
                    f"Срок годности читается из поля «{field}», единица — "
                    f"из поля «{unit_field}»."
                )
            if unit_mode == "fixed":
                unit = _selected(self.shelf_life_unit)
                if unit not in SHELF_LIFE_UNITS:
                    return "Выберите фиксированную единицу: дни или месяцы."
                label = "дни" if unit == "days" else "месяцы"
                return (
                    f"Срок годности читается из поля «{field}», единица "
                    f"фиксированная: {label}."
                )
            if unit_mode == "conflict":
                return (
                    "В сохранённом сопоставлении заданы оба варианта единицы — "
                    "выберите один."
                )
            return (
                "Выберите единицу срока годности: поле источника или "
                "фиксированную единицу."
            )
        return ""

    def _changed(self, *_args: object) -> None:
        if self._loading:
            return
        self._sync_visibility()
        self._validate_live(force=True)
        self.clear_sample()

    def _sync_visibility(self) -> None:
        legacy = bool(self._legacy_rule)
        separate = self.price_mode.currentIndex() == 1
        can_use_sku = self._can_use_sku()
        sku = self.use_sku.isChecked() and not legacy
        self.inline.setVisible(not separate)
        self.separate.setVisible(separate)
        self.use_sku.setVisible((can_use_sku or self._existing_sku) and not legacy)
        self.use_sku.setEnabled(not legacy)
        if legacy:
            with QSignalBlocker(self.use_sku):
                self.use_sku.setChecked(False)
        self.plu.setEnabled(not sku and not legacy)
        self.code.setEnabled(not sku and not legacy)
        self.exchange_rule_label.setVisible(legacy)
        self.exchange_rule.setVisible(legacy)
        self.legacy_hint.setVisible(legacy)
        if legacy:
            hint = LEGACY_RULE_HINT
            show_hint = True
        elif sku:
            hint = SKU_HINT
            show_hint = True
        else:
            hint = ""
            show_hint = False
        self.sku_hint.setText(hint)
        self.sku_hint.setVisible(show_hint)
        self._catalog_form.setRowVisible(self.product_key, legacy or sku or separate)

        description_mode = _selected(self.description_mode)
        self._description_form.setRowVisible(
            self.description_field, description_mode == "custom"
        )
        description_hint = self._description_hint_text()
        self.description_hint.setText(description_hint)
        self.description_hint.setVisible(bool(description_hint))

        shelf_life_mode = _selected(self.shelf_life_mode)
        show_shelf_life = shelf_life_mode == "custom"
        unit_mode = _selected(self.shelf_life_unit_mode)
        self._shelf_life_form.setRowVisible(self.shelf_life_field, show_shelf_life)
        self._shelf_life_form.setRowVisible(self.shelf_life_unit_mode, show_shelf_life)
        self._shelf_life_form.setRowVisible(
            self.shelf_life_unit_field,
            show_shelf_life and unit_mode == "field",
        )
        self._shelf_life_form.setRowVisible(
            self.shelf_life_unit,
            show_shelf_life and unit_mode == "fixed",
        )
        shelf_life_hint = self._shelf_life_hint_text()
        self.shelf_life_hint.setText(shelf_life_hint)
        self.shelf_life_hint.setVisible(bool(shelf_life_hint))

    def _raw_mapping(self) -> dict[str, object]:
        draft = MappingDraft(
            source=self.source_id,
            title=self.title_edit.text().strip(),
            entity=_selected(self.catalog),
            name=_selected(self.goods["name"]),
        )
        if self._legacy_rule:
            draft.exchange_rule = self._legacy_rule
        elif self.use_sku.isChecked():
            draft.code_source = "unf_sku"
        else:
            draft.plu = _selected(self.goods["plu"])
            draft.code = _selected(self.goods["code"])
        separate = self.price_mode.currentIndex() == 1
        if self._legacy_rule or self.use_sku.isChecked() or separate:
            draft.product_key = _selected(self.product_key)
        if separate:
            prices: dict[str, object] = {
                "entity": _selected(self.register),
                "product_key": _selected(self.price_product_key),
                "value": _selected(self.price_value),
            }
            if period := _selected(self.period):
                prices["period"] = period
            draft.prices = prices
        else:
            draft.price = _selected(self.inline_price)
        description_mode = _selected(self.description_mode)
        if description_mode == "disabled":
            draft.description_field = False
        elif description_mode == "custom":
            draft.description_field = _selected(self.description_field)
        shelf_life_mode = _selected(self.shelf_life_mode)
        if shelf_life_mode == "disabled":
            draft.shelf_life_field = False
        elif shelf_life_mode == "custom":
            draft.shelf_life_field = _selected(self.shelf_life_field)
            unit_mode = _selected(self.shelf_life_unit_mode)
            if unit_mode == "field":
                draft.shelf_life_unit_field = _selected(self.shelf_life_unit_field)
            elif unit_mode == "fixed":
                draft.shelf_life_unit = _selected(self.shelf_life_unit)
            elif unit_mode == "conflict" and self._shelf_unit_conflict is not None:
                field_unit, fixed_unit = self._shelf_unit_conflict
                draft.shelf_life_unit_field = field_unit
                draft.shelf_life_unit = fixed_unit
        return draft.to_table()

    def proposal(self) -> dict[str, object]:
        """Вернуть каноническое сопоставление или объяснить, что не выбрано."""
        if self._source_conflict:
            raise ValueError(
                "Сопоставление относится к другому источнику 1С. Откройте его "
                "из нужного источника или создайте новое сопоставление."
            )
        return validate_mapping(self._raw_mapping(), self.schema)

    def _set_validation_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.setVisible(bool(text))

    def _validate_live(self, *, force: bool = False) -> None:
        if not force:
            self._set_validation_error("")
            return
        try:
            self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
        else:
            self._set_validation_error("")

    def _sample_pending(self, proposal: dict[str, object]) -> None:
        self._pending_mapping = proposal
        self._sample_stale = False
        self.sample_error.hide()
        self.sample_success.setText("Проверка полей…")
        self.sample_success.show()
        self.check_button.setText("Проверка полей…")
        self.check_button.setEnabled(False)
        self.save_button.setEnabled(False)

    def _finish_sample(self) -> None:
        self._pending_mapping = None
        self.check_button.setText("Проверить поля")
        self.check_button.setEnabled(True)
        self.save_button.setEnabled(True)

    def discard_stale_sample(self, proposal: Mapping[str, object]) -> bool:
        """Завершить проверку, если поля редактировались после её запуска."""
        try:
            if not self._sample_stale and self.proposal() == proposal:
                return False
        except ValueError:
            pass  # После правки обязательное поле может оказаться пустым.
        self._finish_sample()
        self.sample_success.setText("Поля изменены. Проверьте их ещё раз.")
        return True

    def clear_sample(self) -> None:
        """Убрать устаревший результат проверки после изменения полей."""
        if self._pending_mapping is not None:
            self._sample_stale = True
            self.sample_success.setText(
                "Поля изменены. Дождитесь окончания проверки и проверьте их ещё раз."
            )
            return
        self.sample_success.hide()
        self.sample_error.hide()
        self.sample_success.clear()
        self.sample_error.clear()

    def show_sample_result(self, result: MappingSample | str) -> None:
        """Показать успешный результат проверки полей."""
        if self._pending_mapping is not None and self.discard_stale_sample(
            self._pending_mapping
        ):
            return
        self._finish_sample()
        if isinstance(result, MappingSample):
            details = format_mapping_sample(result)
            text = f"Поля проверены.\n{details}" if details else "Поля проверены."
        else:
            text = str(result).strip() or "Поля проверены."
        self.sample_error.hide()
        self.sample_success.setText(text)
        self.sample_success.show()
        self.scroll_area.ensureWidgetVisible(self.sample_success)

    def show_sample_error(self, error: str | BaseException) -> None:
        """Показать ошибку проверки полей в том же окне."""
        if self._pending_mapping is not None and self.discard_stale_sample(
            self._pending_mapping
        ):
            return
        self._finish_sample()
        message = str(error).strip() or "Не удалось прочитать пример полей."
        if not message.casefold().startswith(("ошибка", "не удалось", "проверка")):
            message = f"Ошибка проверки полей: {message}"
        self.sample_success.hide()
        self.sample_error.setText(message)
        self.sample_error.show()
        self.scroll_area.ensureWidgetVisible(self.sample_error)

    def _check_fields(self) -> None:
        if self._pending_mapping is not None:
            return
        try:
            proposal = self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
            self.show_sample_error(error)
            return
        self._set_validation_error("")
        self._sample_pending(proposal)
        self.sample_requested.emit()

    def accept(self) -> None:
        if self._pending_mapping is not None:
            return
        try:
            mapping = self.proposal()
        except ValueError as error:
            self._set_validation_error(str(error))
            return
        self._set_validation_error("")
        self._finish_sample()
        self._accepted_mapping = mapping
        super().accept()

    def reject(self) -> None:
        self._finish_sample()
        super().reject()


__all__ = [
    "MappingEditorDialog",
    "MappingSample",
    "MappingSampleSection",
    "SAMPLE_LIMIT",
    "format_mapping_sample",
    "sample_mapping",
    "validate_mapping",
]
