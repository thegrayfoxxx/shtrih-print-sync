"""Встроенный мастер сопоставления товаров УНФ."""

from collections.abc import Iterable

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .catalog import Product
from .profile_discovery import (
    BOOLEAN,
    CATALOG_NAMES,
    LINK,
    NUMBER_OR_TEXT,
    PRICE_REGISTER_NAMES,
    ROLE_FIELDS,
    TEXT,
    Fields,
    PublishedSchema,
    unambiguous,
    weight_filter,
)

type DraftProfile = tuple[str, dict[str, object]]


def product_table() -> QTableWidget:
    table = QTableWidget(0, 4)
    table.setHorizontalHeaderLabels(["ПЛУ", "Код", "Цена за кг", "Название"])
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    for column, width in enumerate((64, 84, 110)):
        table.setColumnWidth(column, width)
    return table


def fill_product_table(table: QTableWidget, products: list[Product]) -> str:
    sample = products[:10]
    table.setRowCount(len(sample))
    for row, product in enumerate(sample):
        rubles, kopecks = divmod(product.price_kopecks, 100)
        values = (
            str(product.plu),
            str(product.code),
            f"{rubles}.{kopecks:02d} ₽",
            product.name,
        )
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(row, column, item)
    table.setFixedHeight(
        min(180, 39 + sum(table.rowHeight(row) for row in range(len(sample))))
    )
    table.show()
    return f"Проверено товаров: {len(products)}. Показано: {len(sample)}."


def set_options(
    combo: QComboBox, values: Iterable[tuple[str, str]], preferred: str = ""
) -> None:
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItem("Выберите значение", "")
        for key, title in values:
            combo.addItem(title, key)
        combo.setCurrentIndex(max(0, combo.findData(preferred)))


def selected(combo: QComboBox) -> str:
    value = combo.currentData()
    return value if isinstance(value, str) else ""


class ProfileWizard(QWidget):
    preview_requested = Signal()
    profile_confirmed = Signal()
    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._schema = PublishedSchema({}, {})
        self.reviewed: DraftProfile | None = None
        stages = QVBoxLayout(self)
        stages.setContentsMargins(0, 0, 0, 0)
        self.mapping = QWidget()
        stages.addWidget(self.mapping)
        layout = QVBoxLayout(self.mapping)
        layout.setContentsMargins(0, 0, 0, 0)
        intro = QLabel(
            "1. Проверьте сопоставление. Поля предложены по метаданным 1С. "
            "Выберите значения там, где подсказки нет."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = self._form()
        self.profile_name = QLineEdit()
        self.catalog = QComboBox()
        self.goods: dict[str, QComboBox] = {}
        form.addRow("Имя профиля", self.profile_name)
        form.addRow("Справочник товаров", self.catalog)
        layout.addLayout(form)
        self.goods_mapping = QPushButton("Поля товара")
        self.goods_mapping.setCheckable(True)
        layout.addWidget(self.goods_mapping)
        goods = QWidget()
        goods_form = self._form(goods)
        for key, title in (
            ("weight", "Признак весового товара"),
            ("plu", "Номер на весах (ПЛУ)"),
            ("code", "Код товара для этикетки"),
            ("name", "Название товара"),
        ):
            combo = QComboBox()
            self.goods[key] = combo
            goods_form.addRow(title, combo)
        self.goods_mapping.toggled.connect(goods.setVisible)
        goods.hide()
        layout.addWidget(goods)

        price_source = self._form()
        self.price_mode = QComboBox()
        self.price_mode.addItems(["Цена в карточке товара", "Отдельный набор цен"])
        price_source.addRow("Откуда берём цену за кг", self.price_mode)
        layout.addLayout(price_source)

        self.inline = QWidget()
        self.inline_price = QComboBox()
        self._form(self.inline).addRow("Цена за кг", self.inline_price)
        layout.addWidget(self.inline)

        self.separate = QWidget()
        external = self._form(self.separate)
        self.register = QComboBox()
        self.price_kind = QComboBox()
        self.external: dict[str, QComboBox] = {}
        external.addRow("Набор цен", self.register)
        external.addRow("Вид цены", self.price_kind)
        self.kind_hint = QLabel()
        self.kind_hint.setWordWrap(True)
        external.addRow(self.kind_hint)
        self.price_mapping = QPushButton("Поля набора цен")
        self.price_mapping.setCheckable(True)
        external.addRow(self.price_mapping)
        price_fields = QWidget()
        external_fields = self._form(price_fields)
        for key, title in (
            ("product_key", "Ключ товара в справочнике"),
            ("price_product_key", "Ссылка на товар в ценах"),
            ("price_value", "Поле с ценой"),
        ):
            combo = QComboBox()
            self.external[key] = combo
            external_fields.addRow(title, combo)
        external.addRow(price_fields)
        self.price_mapping.toggled.connect(price_fields.setVisible)
        price_fields.hide()
        layout.addWidget(self.separate)

        self.advanced_button = QPushButton("Расширенные настройки")
        self.advanced_button.setCheckable(True)
        layout.addWidget(self.advanced_button)
        self.advanced = QWidget()
        advanced = self._form(self.advanced)
        self.custom_goods = QLineEdit()
        self.custom_goods.setPlaceholderText("Вместо автоматического отбора")
        advanced.addRow("Отбор товаров OData", self.custom_goods)
        self.custom_prices = QLineEdit()
        advanced.addRow("Дополнительный отбор цен OData", self.custom_prices)
        layout.addWidget(self.advanced)
        self.advanced.hide()
        self.advanced_button.toggled.connect(self.advanced.setVisible)

        self.navigation = QWidget()
        controls = QHBoxLayout(self.navigation)
        controls.setContentsMargins(0, 0, 0, 0)
        preview = QPushButton("Проверить и посмотреть товары")
        preview.setObjectName("primaryButton")
        preview.clicked.connect(self.preview_requested.emit)
        self.next = preview
        controls.addWidget(preview)

        self.confirm = QPushButton("Добавить профиль")
        self.confirm.setObjectName("primaryButton")
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self.profile_confirmed.emit)
        self.confirm.hide()
        controls.addWidget(self.confirm)
        self.back = QPushButton("Назад к полям")
        self.back.clicked.connect(self.invalidate)
        self.back.hide()
        controls.addWidget(self.back)
        cancel = QPushButton("Отменить мастер")
        cancel.clicked.connect(self.cancelled.emit)
        controls.addWidget(cancel)

        self.result = QWidget()
        results = QVBoxLayout(self.result)
        results.setContentsMargins(0, 0, 0, 0)
        heading = QLabel("2. Сверьте результат со штатной выгрузкой УНФ")
        heading.setWordWrap(True)
        results.addWidget(heading)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        results.addWidget(self.summary)
        self.table = product_table()
        results.addWidget(self.table)
        self.agreed = QCheckBox("ПЛУ, код для этикетки и цена совпадают")
        results.addWidget(self.agreed)
        self.agreed.toggled.connect(self.confirm.setEnabled)
        self.result.hide()
        stages.addWidget(self.result)

        self.catalog.currentIndexChanged.connect(self._catalog_changed)
        self.register.currentIndexChanged.connect(self._register_changed)
        self.price_mode.currentIndexChanged.connect(self._mode_changed)
        for combo in (
            *self.goods.values(),
            *self.external.values(),
            self.inline_price,
            self.price_kind,
        ):
            combo.currentIndexChanged.connect(self.invalidate)
        for field in (self.profile_name, self.custom_goods, self.custom_prices):
            field.textChanged.connect(self.invalidate)

    @staticmethod
    def _form(parent: QWidget | None = None) -> QFormLayout:
        form = QFormLayout(parent)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        return form

    def begin(self, schema: PublishedSchema, name: str) -> None:
        self._schema = schema
        self.profile_name.setText(name)
        self.custom_goods.clear()
        self.custom_prices.clear()
        self.advanced_button.setChecked(False)
        set_options(
            self.catalog,
            ((key, key) for key in sorted(schema.catalogs)),
            unambiguous(CATALOG_NAMES, schema.catalogs)
            or (next(iter(schema.catalogs)) if len(schema.catalogs) == 1 else ""),
        )
        set_options(
            self.register,
            ((key, key) for key in sorted(schema.registers)),
            unambiguous(PRICE_REGISTER_NAMES, schema.registers),
        )
        self._catalog_changed()
        self._register_changed()
        self.price_mode.setCurrentIndex(
            int(not selected(self.inline_price) and bool(selected(self.register)))
        )
        self._mode_changed()

    def invalidate(self) -> None:
        self.reviewed = None
        self.agreed.setChecked(False)
        self.result.hide()
        self.mapping.show()
        self.next.show()
        self.confirm.hide()
        self.back.hide()

    def _catalog_changed(self) -> None:
        fields = self._schema.catalogs.get(selected(self.catalog), {})
        for role, combo in self.goods.items():
            types = (
                BOOLEAN
                if role == "weight"
                else TEXT
                if role == "name"
                else NUMBER_OR_TEXT
            )
            self._field_options(combo, fields, role, types)
        self._field_options(self.inline_price, fields, "price", NUMBER_OR_TEXT)
        self._field_options(self.external["product_key"], fields, "product_key", LINK)
        self.goods_mapping.setChecked(
            not all(selected(combo) for combo in self.goods.values())
        )
        self.price_mapping.setChecked(
            not all(selected(combo) for combo in self.external.values())
        )
        self.invalidate()

    def _register_changed(self) -> None:
        fields = self._schema.registers.get(selected(self.register), {})
        self._field_options(
            self.external["price_product_key"], fields, "price_product_key", LINK
        )
        self._field_options(
            self.external["price_value"], fields, "price_value", NUMBER_OR_TEXT
        )
        self.price_mapping.setChecked(
            not all(selected(combo) for combo in self.external.values())
        )
        kind_fields = [
            field
            for field in ROLE_FIELDS["price_kind"]
            if fields.get(field) == "Edm.Guid"
        ]
        kinds = self._schema.price_kinds if len(kind_fields) == 1 else ()
        set_options(self.price_kind, ((kind.key, kind.title) for kind in kinds))
        self.price_kind.setEnabled(bool(kinds))
        if kinds:
            self.kind_hint.setText("Выберите нужный вид цены, например розничный.")
        elif kind_fields:
            self.kind_hint.setText(
                "Список видов цен недоступен. Укажите отбор цен в расширенных настройках."
            )
        else:
            self.kind_hint.setText(
                "Набор должен возвращать одну актуальную цену за кг на товар."
            )
        self.invalidate()

    @staticmethod
    def _field_options(
        combo: QComboBox, fields: Fields, role: str, types: frozenset[str]
    ) -> None:
        options = sorted(name for name, kind in fields.items() if kind in types)
        set_options(
            combo,
            ((name, name) for name in options),
            unambiguous(ROLE_FIELDS[role], options),
        )

    def _mode_changed(self) -> None:
        external = self.price_mode.currentIndex() == 1
        self.inline.setVisible(not external)
        self.separate.setVisible(external)
        self.custom_prices.setEnabled(external)
        self.invalidate()

    def proposal(self) -> DraftProfile:
        entity = selected(self.catalog)
        if not entity:
            raise ValueError("Выберите справочник товаров.")
        product_fields = {
            role: selected(self.goods[role]) for role in ("plu", "code", "name")
        }
        if not all(product_fields.values()):
            raise ValueError("Выберите поля для ПЛУ, кода этикетки и названия.")
        candidate: dict[str, object] = {
            "entity": entity,
            "filter": weight_filter(
                self._schema.catalogs[entity],
                selected(self.goods["weight"]),
                self.custom_goods.text().strip(),
            ),
            **product_fields,
        }
        if self.price_mode.currentIndex() == 0:
            price = selected(self.inline_price)
            if not price:
                raise ValueError("Выберите в карточке поле с актуальной ценой за кг.")
            candidate["price"] = price
        else:
            candidate.update(self._separate_prices())
        return self.profile_name.text().strip(), candidate

    def _separate_prices(self) -> dict[str, object]:
        register = selected(self.register)
        keys = {role: selected(combo) for role, combo in self.external.items()}
        if not register or not all(keys.values()):
            raise ValueError("Выберите набор цен, ключи для связи и поле с ценой.")
        fields = self._schema.registers[register]
        kind_fields = [
            field
            for field in ROLE_FIELDS["price_kind"]
            if fields.get(field) == "Edm.Guid"
        ]
        custom = self.custom_prices.text().strip()
        kind = selected(self.price_kind)
        if kind_fields and not (kind or custom):
            raise ValueError(
                "Выберите вид цены или добавьте отбор цен в расширенных настройках."
            )
        prices = {
            "entity": register,
            "product_key": keys["price_product_key"],
            "value": keys["price_value"],
        }
        if kind:
            predicate = f"{kind_fields[0]} eq guid'{kind}'"
            prices["filter"] = f"{predicate} and ({custom})" if custom else predicate
        elif custom:
            prices["filter"] = custom
        return {"product_key": keys["product_key"], "prices": prices}

    def show_review(self, draft: DraftProfile, products: list[Product]) -> None:
        self.reviewed = draft
        self.agreed.setChecked(False)
        self.summary.setText(fill_product_table(self.table, products))
        self.mapping.hide()
        self.next.hide()
        self.confirm.show()
        self.back.show()
        self.result.show()
