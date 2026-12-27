"""Встроенный мастер сопоставления полей товаров из 1С."""

from collections.abc import Iterable
from copy import deepcopy
from uuid import UUID

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .catalog import LABEL_NAME_LENGTH, CatalogResult, Product
from .config import (
    MAPPING_PRICE_FIELDS,
    MAPPING_TECHNICAL_FIELDS,
    MissingPrice,
    MissingSku,
    MultipleSku,
    load_price_policies,
)
from .icons import glyph_icon, icon_button
from .odata import (
    UNF_CATALOG,
    UNF_PRICES,
    UNF_SKU,
    UNIT_CATALOG,
    has_product_hierarchy,
    unf_price_problem,
)
from .product_groups import ProductGroupFields
from .profile_discovery import (
    BOOLEAN,
    CATALOG_NAMES,
    LINK,
    NUMBER,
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


def _product_key(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return str(UUID(text))
    except ValueError:
        return text


def _product_keys(value: object) -> set[str]:
    if not isinstance(value, (list, tuple)):
        return set()
    keys = {_product_key(item) for item in value}
    return {key for key in keys if key is not None}


ZERO_PRICE_HELP = (
    "Прежний режим: разрешает явную нулевую цену и подставляет 0,00 ₽/кг, "
    "если цена отсутствует. Ноль может заменить прежнюю цену ПЛУ; "
    "при нулевой стоимости обычная этикетка не печатается."
)
ALLOW_ZERO_PRICE_HELP = (
    "Разрешает только явную нулевую цену из 1С. Если цена отсутствует, "
    "действует выбранное правило выше; при нулевой стоимости обычная этикетка "
    "не печатается."
)
LEGACY_ZERO_LABEL = "Записать 0,00 ₽/кг (прежний режим)"
MISSING_SKU_HELP = (
    "Если в 1С нет SKU без характеристики и партии. При пропуске прежняя "
    "запись ПЛУ сохраняется. Некорректный или неоднозначный SKU блокирует выгрузку."
)

_OWN_PROFILE_FIELDS = frozenset(
    {
        *MAPPING_TECHNICAL_FIELDS,
        "filter",
        "upload_zero_price",
        "missing_price",
        "missing_sku",
        "multiple_sku",
        "prices",
        "long_names",
        "selected_products",
        "excluded_products",
        "product_groups",
        "include_subgroups",
        "price_kind_title",
        "mapping_title",
    }
)
_OWN_PRICE_FIELDS = frozenset({"filter", *MAPPING_PRICE_FIELDS})


class PricePolicyFields(QWidget):
    """Одинаковый выбор действий с ценами в мастере и ручном редакторе."""

    def __init__(self) -> None:
        super().__init__()
        self._legacy_zero = False
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.missing = QComboBox()
        self.missing.addItem("Остановить выгрузку", MissingPrice.STOP.value)
        self.missing.addItem("Пропустить товар", MissingPrice.SKIP.value)
        self.form.addRow("Если цена отсутствует", self.missing)
        self.allow_zero = QCheckBox("Разрешить нулевую цену из 1С")
        self.allow_zero.setToolTip(ALLOW_ZERO_PRICE_HELP)
        self.form.addRow(self.allow_zero)
        self.wrong_unit = QComboBox()
        self.wrong_unit.addItem("Остановить выгрузку", "stop")
        self.wrong_unit.addItem("Пропустить товар", "skip")
        self.wrong_unit.setToolTip(
            "Цена в другой единице не заменяется нулём. "
            "При пропуске прежняя запись ПЛУ на весах сохраняется."
        )
        self.form.addRow("Если цена не за кг", self.wrong_unit)
        self.missing_sku = QComboBox()
        self.missing_sku.addItem("Остановить выгрузку", MissingSku.STOP.value)
        self.missing_sku.addItem("Пропустить товар", MissingSku.SKIP.value)
        self.missing_sku.setToolTip(MISSING_SKU_HELP)
        self.form.addRow("Если нет подходящего SKU", self.missing_sku)
        self.multiple_sku = QComboBox()
        self.multiple_sku.addItem("Остановить выгрузку", MultipleSku.STOP.value)
        self.multiple_sku.addItem(
            "Использовать единственное назначение ПЛУ", MultipleSku.ASSIGNED.value
        )
        self.multiple_sku.setToolTip(
            "Если у товара несколько SKU без характеристики и партии, можно выбрать "
            "SKU по единственному назначению ПЛУ в правиле УНФ. Общий SKU двух "
            "товаров или несколько назначений всегда блокируют выгрузку."
        )
        self.form.addRow("Если у товара несколько SKU", self.multiple_sku)
        self.hint = QLabel()
        self.hint.setObjectName("subtitle")
        self.hint.setWordWrap(True)
        self.form.addRow(self.hint)
        self.missing.currentIndexChanged.connect(self._missing_changed)
        self.allow_zero.toggled.connect(self._update_hint)
        self._update_hint()
        self.show_units(False)
        self.show_sku(False)

    def _legacy_active(self) -> bool:
        return (
            self._legacy_zero and self.missing.currentData() == MissingPrice.ZERO.value
        )

    def _missing_changed(self) -> None:
        legacy = self._legacy_active()
        if legacy:
            with QSignalBlocker(self.allow_zero):
                self.allow_zero.setChecked(True)
        self.allow_zero.setEnabled(not legacy)
        self.allow_zero.setToolTip(ZERO_PRICE_HELP if legacy else ALLOW_ZERO_PRICE_HELP)
        self._update_hint()

    def _update_hint(self, *_args: object) -> None:
        parts: list[str] = []
        missing = self.missing.currentData()
        if self._legacy_active():
            parts.append(ZERO_PRICE_HELP)
        else:
            if missing == MissingPrice.SKIP:
                parts.append("При пропуске прежняя запись ПЛУ на весах сохраняется.")
            if self.allow_zero.isChecked():
                parts.append(ALLOW_ZERO_PRICE_HELP)
        hint = " ".join(parts)
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))

    def show_units(self, visible: bool) -> None:
        self.form.setRowVisible(self.wrong_unit, visible)

    def show_sku(self, visible: bool, *, exchange_rule: bool = False) -> None:
        self.form.setRowVisible(self.missing_sku, visible)
        self.form.setRowVisible(self.multiple_sku, exchange_rule)

    def load(self, profile: dict[str, object]) -> None:
        prices = profile.get("prices")
        missing, skip_wrong_unit = load_price_policies(
            profile, prices if isinstance(prices, dict) else {}
        )
        legacy = missing is MissingPrice.ZERO
        allow_zero = profile.get("allow_zero_price") is True
        zero_index = self.missing.findData(MissingPrice.ZERO.value)
        missing_sku = profile.get("missing_sku")
        if missing_sku not in (MissingSku.STOP.value, MissingSku.SKIP.value):
            missing_sku = MissingSku.STOP.value
        with (
            QSignalBlocker(self.missing),
            QSignalBlocker(self.allow_zero),
            QSignalBlocker(self.missing_sku),
            QSignalBlocker(self.multiple_sku),
        ):
            if legacy:
                if zero_index < 0:
                    self.missing.addItem(LEGACY_ZERO_LABEL, MissingPrice.ZERO.value)
            elif zero_index >= 0:
                self.missing.removeItem(zero_index)
            self.missing.setCurrentIndex(self.missing.findData(missing.value))
            self.allow_zero.setChecked(True if legacy else allow_zero)
            self.missing_sku.setCurrentIndex(
                max(0, self.missing_sku.findData(missing_sku))
            )
            default = (
                MultipleSku.ASSIGNED
                if profile.get("exchange_rule")
                else MultipleSku.STOP
            )
            policy = profile.get("multiple_sku", default.value)
            self.multiple_sku.setCurrentIndex(
                max(0, self.multiple_sku.findData(policy))
            )
        self._legacy_zero = legacy
        self.wrong_unit.setCurrentIndex(1 if skip_wrong_unit else 0)
        self._missing_changed()

    def save_to(self, profile: dict[str, object]) -> None:
        if profile.get("exchange_rule"):
            profile["multiple_sku"] = self.multiple_sku.currentData()
        else:
            profile.pop("multiple_sku", None)
        profile.pop("upload_zero_price", None)
        if self._legacy_active():
            profile["missing_price"] = MissingPrice.ZERO.value
            if profile.get("allow_zero_price") is not True:
                profile.pop("allow_zero_price", None)
        else:
            missing = self.missing.currentData()
            if missing == MissingPrice.SKIP:
                profile["missing_price"] = MissingPrice.SKIP.value
            else:
                profile.pop("missing_price", None)
            if self.allow_zero.isChecked():
                profile["allow_zero_price"] = True
            else:
                profile.pop("allow_zero_price", None)

        if self.missing_sku.currentData() == MissingSku.SKIP.value:
            profile["missing_sku"] = MissingSku.SKIP.value
        else:
            profile.pop("missing_sku", None)

        prices = profile.get("prices")
        if isinstance(prices, dict):
            prices.pop("missing_kg_price", None)
            if (
                prices.get("entity") == UNF_PRICES
                and self.wrong_unit.currentData() == "skip"
            ):
                prices["wrong_unit_price"] = "skip"
            else:
                prices.pop("wrong_unit_price", None)
            if not prices:
                profile.pop("prices")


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


def fill_product_table(table: QTableWidget, products: list[Product]) -> None:
    table.setRowCount(len(products))
    for row, product in enumerate(products):
        rubles, kopecks = divmod(product.price_kopecks, 100)
        values = (
            str(product.plu),
            str(product.code),
            f"{rubles},{kopecks:02d} ₽",
            product.name,
        )
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(row, column, item)
    table.setFixedHeight(
        min(220, 48 + sum(table.rowHeight(row) for row in range(min(8, len(products)))))
    )


class CatalogPreview(QWidget):
    """Таблица проверенных товаров и отдельная вкладка пропущенных."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.tabs = QTabWidget()
        products_page = QWidget()
        products_layout = QVBoxLayout(products_page)
        products_layout.setContentsMargins(0, 0, 0, 0)
        self.table = product_table()
        products_layout.addWidget(self.table)
        self.tabs.addTab(products_page, glyph_icon("catalog"), "Товары")
        skipped_page = QWidget()
        skipped_layout = QVBoxLayout(skipped_page)
        skipped_layout.setContentsMargins(0, 0, 0, 0)
        self.skipped_hint = QLabel()
        self.skipped_hint.setWordWrap(True)
        skipped_layout.addWidget(self.skipped_hint)
        self.skipped = QListWidget()
        self.skipped.setAlternatingRowColors(True)
        self.skipped.setFixedHeight(180)
        skipped_layout.addWidget(self.skipped)
        self.tabs.addTab(skipped_page, glyph_icon("error", "#a84e44"), "Пропущено")
        excluded_page = QWidget()
        excluded_layout = QVBoxLayout(excluded_page)
        excluded_layout.setContentsMargins(0, 0, 0, 0)
        self.excluded_hint = QLabel()
        self.excluded_hint.setWordWrap(True)
        excluded_layout.addWidget(self.excluded_hint)
        self.excluded = QListWidget()
        self.excluded.setAlternatingRowColors(True)
        self.excluded.setFixedHeight(180)
        excluded_layout.addWidget(self.excluded)
        self.tabs.addTab(excluded_page, glyph_icon("remove", "#a84e44"), "Исключено")
        layout.addWidget(self.tabs)

    @staticmethod
    def _issue_lines(catalog: CatalogResult) -> tuple[list[str], int, int]:
        skipped = [
            issue.message() for issue in catalog.issues if issue.action == "skip"
        ]
        warnings = [
            issue.message() for issue in catalog.issues if issue.action == "warning"
        ]
        return (
            [*(skipped or catalog.skipped), *warnings],
            len(catalog.skipped),
            len(warnings),
        )

    def show_catalog(self, catalog: CatalogResult) -> None:
        fill_product_table(self.table, catalog.products)
        price_periods = dict(catalog.price_periods)
        for row, product in enumerate(catalog.products):
            if period := price_periods.get(product.plu):
                item = self.table.item(row, 2)
                if item is not None:
                    item.setToolTip(f"Цена действует с {period}")
        issue_lines, skipped_count, warning_count = self._issue_lines(catalog)
        summary = f"К выгрузке: {len(catalog.products)}. Пропущено: {skipped_count}."
        if catalog.excluded:
            summary += f" Исключено вручную: {len(catalog.excluded)}."
        if catalog.inactive_exclusions:
            summary += (
                f" Исключений вне текущего отбора: {catalog.inactive_exclusions}."
            )
        if zero_price_count := catalog.zero_price_count:
            summary += (
                f" С ценой 0,00 ₽/кг: {zero_price_count}. "
                "Обычная этикетка для них не печатается, пока стоимость равна нулю."
            )
        if warning_count:
            summary += f" Предупреждений: {warning_count}."
        self.skipped.clear()
        self.skipped.addItems(issue_lines)
        for index, line in enumerate(issue_lines):
            item = self.skipped.item(index)
            if item is not None:
                item.setToolTip(line)
        self.skipped.setVisible(bool(issue_lines))
        if issue_lines:
            details = []
            if skipped_count:
                details.append(
                    f"Пропущено товаров: {skipped_count}. "
                    "Их прежние данные на весах сохранятся."
                )
            if warning_count:
                details.append(f"Предупреждений: {warning_count}.")
            self.skipped_hint.setText(" ".join(details))
        else:
            self.skipped_hint.setText("Пропущенных товаров нет.")
        self.excluded.clear()
        self.excluded.addItems(list(catalog.excluded))
        self.excluded.setVisible(bool(catalog.excluded))
        excluded_hint = (
            f"Исключено вручную товаров: {len(catalog.excluded)}. "
            "Они не отправляются на весы; их прежние данные на весах сохранятся."
            if catalog.excluded
            else "Исключённых вручную товаров нет."
        )
        if catalog.inactive_exclusions:
            excluded_hint += (
                " Исключений вне текущего отбора: "
                f"{catalog.inactive_exclusions}. Они не входят в текущую выборку "
                "и не перечисляются."
            )
        self.excluded_hint.setText(excluded_hint)
        self.tabs.setTabText(0, f"К выгрузке ({len(catalog.products)})")
        skipped_tab = (
            f"Пропущено ({len(issue_lines)})"
            if not warning_count
            else f"Пропущено ({skipped_count}) · предупреждений: {warning_count}"
        )
        self.tabs.setTabText(1, skipped_tab)
        self.tabs.setTabText(2, f"Исключено ({len(catalog.excluded)})")
        self.tabs.setCurrentIndex(0)
        self.summary.setText(summary)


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
    products_requested = Signal()
    groups_requested = Signal()
    source_change_requested = Signal()
    open_source_requested = Signal()
    profile_confirmed = Signal()
    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._schema = PublishedSchema({}, {})
        self._existing: dict[str, object] = {}
        self._products: list[tuple[str, str]] = []
        self._selected_products: set[str] = set()
        self._excluded_products: set[str] = set()
        self._products_loaded = False
        self._group_catalog = ""
        self.reviewed: DraftProfile | None = None
        self._initial_inputs: tuple[object, ...] = ()
        self.fixed_mapping = False
        self._fixed_source_conflict = False
        self.source_id = ""
        self.source_title = ""
        stages = QVBoxLayout(self)
        stages.setContentsMargins(0, 0, 0, 0)
        source_panel = QWidget()
        source_layout = QHBoxLayout(source_panel)
        source_layout.setContentsMargins(0, 0, 0, 0)
        self.source_label = QLabel()
        self.source_label.setObjectName("wizardSourceLabel")
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        source_layout.addWidget(self.source_label, 1)
        self.open_source = icon_button("Открыть в 1С", "source", "secondaryButton")
        self.open_source.setObjectName("wizardOpenSourceButton")
        self.open_source.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "этого ассортимента."
        )
        self.open_source.clicked.connect(self.open_source_requested.emit)
        self.open_source.hide()
        source_layout.addWidget(self.open_source)
        self.source_change = icon_button(
            "Сменить источник или сопоставление…", "source"
        )
        self.source_change.setObjectName("wizardSourceChangeButton")
        self.source_change.setToolTip(
            "Загрузить поля другого источника 1С или сопоставления полей. "
            "Выбранные товары и отборы цен будут сброшены, результат "
            "потребуется проверить заново."
        )
        self.source_change.clicked.connect(self.source_change_requested.emit)
        source_layout.addWidget(self.source_change)
        source_panel.hide()
        self.source_panel = source_panel
        stages.addWidget(source_panel)
        self.mapping_context = QLabel()
        self.mapping_context.setObjectName("wizardMappingContext")
        self.mapping_context.setTextFormat(Qt.TextFormat.PlainText)
        self.mapping_context.setWordWrap(True)
        self.mapping_context.hide()
        stages.addWidget(self.mapping_context)
        self.fixed_warning = QLabel()
        self.fixed_warning.setObjectName("inlineError")
        self.fixed_warning.setWordWrap(True)
        self.fixed_warning.hide()
        stages.addWidget(self.fixed_warning)
        self.mapping = QWidget()
        stages.addWidget(self.mapping)
        layout = QVBoxLayout(self.mapping)
        layout.setContentsMargins(0, 0, 0, 0)
        intro = QLabel(
            "Выберите товары и вид цены. Перед сохранением проверьте результат."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = self._form()
        self.profile_name = QLineEdit()
        self.catalog = QComboBox()
        self.goods: dict[str, QComboBox] = {}
        form.addRow("Название ассортимента", self.profile_name)
        layout.addLayout(form)
        self.fixed_filters = QWidget()
        self.fixed_filters_layout = QVBoxLayout(self.fixed_filters)
        self.fixed_filters_layout.setContentsMargins(0, 0, 0, 0)
        self.fixed_filters.hide()
        layout.addWidget(self.fixed_filters)
        technical = QWidget()
        self.technical = technical
        technical_layout = QVBoxLayout(technical)
        technical_layout.setContentsMargins(0, 0, 0, 0)
        technical_form = self._form()
        technical_form.addRow("Справочник товаров", self.catalog)
        self.use_sku = QCheckBox("Брать ПЛУ и код этикетки из SKU УНФ")
        technical_form.addRow(self.use_sku)
        technical_layout.addLayout(technical_form)
        self.sku_hint = QLabel("ПЛУ и код этикетки берутся из SKU УНФ.")
        self.sku_hint.setWordWrap(True)
        self.sku_hint.setObjectName("subtitle")
        self.goods_mapping = icon_button("Поля товара", "prepare")
        self.goods_mapping.setCheckable(True)
        technical_layout.addWidget(self.goods_mapping)
        goods = QWidget()
        self.goods_widget = goods
        goods_layout = QVBoxLayout(goods)
        self.goods_layout = goods_layout
        goods_layout.setContentsMargins(0, 0, 0, 0)
        self.weight_panel = QWidget()
        weight_form = self._form(self.weight_panel)
        self.goods["weight"] = QComboBox()
        weight_form.addRow("Признак весового товара", self.goods["weight"])
        goods_form = self._form()
        for key, title in (
            ("plu", "Номер на весах (ПЛУ)"),
            ("code", "Код товара для этикетки"),
            ("name", "Название товара"),
        ):
            combo = QComboBox()
            self.goods[key] = combo
            goods_form.addRow(title, combo)
        goods_layout.addWidget(self.weight_panel)
        goods_layout.addLayout(goods_form)
        self.goods_mapping.toggled.connect(goods.setVisible)
        goods.hide()
        technical_layout.addWidget(goods)
        assortment_form = self._form()
        self.assortment_mode = QComboBox()
        self.assortment_mode.addItem("Все подходящие весовые товары", "all")
        self.assortment_mode.addItem("Только отмеченные", "specific")
        self.assortment_mode.addItem("Все по отбору, кроме выбранных", "exclude")
        assortment_form.addRow("Что выгружать", self.assortment_mode)
        layout.addLayout(assortment_form)
        self.assortment_hint = QLabel()
        self.assortment_hint.setWordWrap(True)
        layout.addWidget(self.assortment_hint)
        self.product_groups = ProductGroupFields()
        self.product_groups.load_requested.connect(self.groups_requested.emit)
        self.product_groups.changed.connect(self._groups_changed)
        layout.addWidget(self.product_groups)
        self.assortment_panel = QWidget()
        panel = QVBoxLayout(self.assortment_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        search_row = QHBoxLayout()
        self.product_search = QLineEdit()
        self.product_search.setPlaceholderText("Поиск по названию или идентификатору")
        self.load_products = icon_button("Загрузить товары", "export")
        self.load_products.clicked.connect(self._request_products)
        search_row.addWidget(self.product_search, 1)
        search_row.addWidget(self.load_products)
        panel.addLayout(search_row)
        self.only_marked = QCheckBox("Только отмеченные")
        self.only_marked.setToolTip(
            "Показывать в списке только отмеченные товары, включая недоступные "
            "в текущем списке."
        )
        panel.addWidget(self.only_marked)
        self.product_list = QListWidget()
        self.product_list.setAlternatingRowColors(True)
        self.product_list.setFixedHeight(220)
        self.product_list.itemChanged.connect(self._product_checked)
        panel.addWidget(self.product_list)
        self.product_count = QLabel()
        self.product_count.setWordWrap(True)
        panel.addWidget(self.product_count)
        self.assortment_panel.hide()
        layout.addWidget(self.assortment_panel)

        price_section = QGroupBox("Цена за кг")
        price_layout = QVBoxLayout(price_section)
        self.price_mode_panel = QWidget()
        price_source = self._form(self.price_mode_panel)
        self.price_mode = QComboBox()
        self.price_mode.addItems(["Цена в карточке товара", "Отдельный набор цен"])
        price_source.addRow("Источник цены", self.price_mode)
        price_layout.addWidget(self.price_mode_panel)

        self.inline = QWidget()
        self.inline_price = QComboBox()
        self._form(self.inline).addRow("Поле с ценой", self.inline_price)
        price_layout.addWidget(self.inline)

        self.separate = QWidget()
        self.separate_form = self._form(self.separate)
        self.register = QComboBox()
        self.price_kind = QComboBox()
        self.external: dict[str, QComboBox] = {}
        self.separate_form.addRow("Набор цен", self.register)
        self.separate_form.addRow("Вид цены", self.price_kind)
        self.kind_hint = QLabel()
        self.kind_hint.setWordWrap(True)
        self.separate_form.addRow(self.kind_hint)
        self.latest_price = QCheckBox("Брать последнюю цену на текущую дату")
        self.separate_form.addRow(self.latest_price)
        self.price_technical = QWidget()
        price_settings = QVBoxLayout(self.price_technical)
        price_settings.setContentsMargins(0, 0, 0, 0)
        self.price_mapping = icon_button("Поля набора цен", "prepare")
        self.price_mapping.setCheckable(True)
        price_settings.addWidget(self.price_mapping)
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
        price_settings.addWidget(price_fields)
        self.price_mapping.toggled.connect(price_fields.setVisible)
        price_fields.hide()
        technical_layout.addWidget(self.price_technical)
        price_layout.addWidget(self.separate)
        layout.addWidget(price_section)
        rules = QGroupBox("Правила выгрузки")
        self.price_policies = PricePolicyFields()
        QVBoxLayout(rules).addWidget(self.price_policies)
        layout.addWidget(rules)

        self.shorten_names = QCheckBox(
            f"Сокращать названия длиннее {LABEL_NAME_LENGTH} символов для этикеток"
        )
        layout.addWidget(self.shorten_names)
        layout.addWidget(self.sku_hint)
        self.advanced_button = icon_button("Расширенные настройки", "settings")
        self.advanced_button.setCheckable(True)
        layout.addWidget(self.advanced_button)
        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.addWidget(technical)
        advanced = self._form()
        self.advanced_form = advanced
        advanced_layout.addLayout(advanced)
        self.custom_goods = QLineEdit()
        self.custom_goods.setPlaceholderText("Вместо автоматического отбора")
        advanced.addRow("Отбор товаров OData", self.custom_goods)
        self.custom_prices = QLineEdit()
        advanced.addRow("Дополнительный отбор цен OData", self.custom_prices)
        self.exchange_rule = QLineEdit()
        self.exchange_rule.setPlaceholderText("UUID правила обмена для старых профилей")
        self.exchange_rule_label = QLabel("Правило обмена УНФ")
        advanced.addRow(self.exchange_rule_label, self.exchange_rule)
        layout.addWidget(self.advanced)
        self.advanced.hide()
        self.advanced_button.toggled.connect(self.advanced.setVisible)

        self.navigation = QWidget()
        controls = QHBoxLayout(self.navigation)
        controls.setContentsMargins(0, 0, 0, 0)
        preview = icon_button("Проверить ассортимент", "view", "primaryButton")
        preview.clicked.connect(self.preview_requested.emit)
        self.next = preview
        controls.addWidget(preview)

        self.confirm = icon_button("Сохранить ассортимент", "save", "primaryButton")
        self.confirm.setEnabled(False)
        self.confirm.clicked.connect(self.profile_confirmed.emit)
        self.confirm.hide()
        controls.addWidget(self.confirm)
        self.back = icon_button("Назад", "back")
        self.back.clicked.connect(self.invalidate)
        self.back.hide()
        controls.addWidget(self.back)
        cancel = icon_button("Отмена", "back")
        cancel.clicked.connect(self.cancelled.emit)
        controls.addWidget(cancel)

        self.result = QWidget()
        results = QVBoxLayout(self.result)
        results.setContentsMargins(0, 0, 0, 0)
        heading = QLabel("Сверьте ПЛУ, код для этикетки и цену за кг")
        heading.setWordWrap(True)
        results.addWidget(heading)
        self.review_sources = QLabel()
        self.review_sources.setTextFormat(Qt.TextFormat.PlainText)
        self.review_sources.setWordWrap(True)
        self.review_sources.setObjectName("subtitle")
        results.addWidget(self.review_sources)
        self.preview = CatalogPreview()
        self.summary = self.preview.summary
        self.table = self.preview.table
        self.skipped_hint = self.preview.skipped_hint
        self.skipped = self.preview.skipped
        self.preview_tabs = self.preview.tabs
        results.addWidget(self.preview)
        self.agreed = QCheckBox("ПЛУ, код для этикетки и цена совпадают")
        results.addWidget(self.agreed)
        self.agreed.toggled.connect(self.confirm.setEnabled)
        self.result.hide()
        stages.addWidget(self.result)

        self.catalog.currentIndexChanged.connect(self._catalog_changed)
        self.register.currentIndexChanged.connect(self._register_changed)
        self.price_mode.currentIndexChanged.connect(self._mode_changed)
        self.assortment_mode.currentIndexChanged.connect(self._assortment_changed)
        self.product_search.textChanged.connect(self._render_products)
        self.only_marked.toggled.connect(self._render_products)
        self.use_sku.toggled.connect(self._sku_changed)
        self.exchange_rule.textChanged.connect(self._sku_changed)
        self.latest_price.toggled.connect(self.invalidate)
        self.shorten_names.toggled.connect(self.invalidate)
        self.price_policies.allow_zero.toggled.connect(self.invalidate)
        for combo in (
            *self.goods.values(),
            *self.external.values(),
            self.inline_price,
            self.price_kind,
            self.price_policies.missing,
            self.price_policies.missing_sku,
            self.price_policies.multiple_sku,
            self.price_policies.wrong_unit,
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

    @staticmethod
    def _text(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    @staticmethod
    def _choose(combo: QComboBox, value: object) -> None:
        text = ProfileWizard._text(value)
        if not text:
            return
        index = combo.findData(text)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _existing_prices(self) -> dict[str, object]:
        value = self._existing.get("prices")
        return value if isinstance(value, dict) else {}

    def _assortment_kind(self) -> str:
        value = self.assortment_mode.currentData()
        return value if isinstance(value, str) else "all"

    def _specific(self) -> bool:
        return self._assortment_kind() == "specific"

    def _exclude(self) -> bool:
        return self._assortment_kind() == "exclude"

    def _selectable_assortment(self) -> bool:
        return self._specific() or self._exclude()

    def _marked_products(self) -> set[str]:
        if self._specific():
            return self._selected_products
        if self._exclude():
            return self._excluded_products
        return set()

    def _draft_inputs(self) -> tuple[object, ...]:
        fields = (
            self.profile_name,
            self.exchange_rule,
            self.custom_goods,
            self.custom_prices,
        )
        options = (
            self.catalog,
            self.assortment_mode,
            self.price_mode,
            self.register,
            self.inline_price,
            self.price_kind,
            self.price_policies.missing,
            self.price_policies.missing_sku,
            self.price_policies.multiple_sku,
            self.price_policies.wrong_unit,
            *self.goods.values(),
            *self.external.values(),
        )
        switches = (
            self.use_sku,
            self.latest_price,
            self.shorten_names,
            self.price_policies.allow_zero,
        )
        return (
            self.source_id,
            self.fixed_mapping,
            *(field.text() for field in fields),
            *(option.currentIndex() for option in options),
            *(switch.isChecked() for switch in switches),
            frozenset(self._selected_products),
            frozenset(self._excluded_products),
            self.product_groups.state(),
        )

    @property
    def has_changes(self) -> bool:
        return self._draft_inputs() != self._initial_inputs

    def begin(
        self,
        schema: PublishedSchema,
        name: str,
        *,
        existing: dict[str, object] | None = None,
        source_id: str = "",
        source_title: str = "",
        can_change_source: bool = False,
        fixed_mapping: bool = False,
    ) -> None:
        self._schema = schema
        self._existing = dict(existing) if existing else {}
        self.fixed_mapping = fixed_mapping is True
        existing_source = self._text(self._existing.get("source"))
        source_arg = source_id if isinstance(source_id, str) else ""
        self._fixed_source_conflict = bool(
            self.fixed_mapping
            and existing_source
            and source_arg
            and source_arg != existing_source
        )
        self.source_id = (
            existing_source if self.fixed_mapping and existing_source else source_arg
        )
        self.source_title = (
            source_title.strip() if isinstance(source_title, str) else ""
        )
        fixed_error = self._fixed_problem() if self.fixed_mapping else ""
        label = self.source_title or self.source_id
        self.source_label.setText(
            f"Источник 1С: {label}" if label else "Источник 1С не выбран."
        )
        self.source_change.setVisible(
            can_change_source and bool(self.source_id) and not self.fixed_mapping
        )
        self.open_source.setVisible(self.fixed_mapping and bool(self.source_id))
        self.open_source.setEnabled(self.fixed_mapping and bool(self.source_id))
        self.source_panel.show()
        self.mapping_context.setVisible(self.fixed_mapping)
        self.mapping_context.setText(
            self._mapping_identity_text() if self.fixed_mapping else ""
        )
        self.fixed_warning.setText(fixed_error)
        self.fixed_warning.setVisible(self.fixed_mapping and bool(fixed_error))
        if self.fixed_mapping:
            self.fixed_filters_layout.addWidget(self.weight_panel)
            self.fixed_filters.show()
            self.goods_widget.hide()
            self.technical.hide()
            self.sku_hint.hide()
            self.price_mode_panel.hide()
            self.inline.hide()
            self.price_technical.hide()
            self.separate_form.setRowVisible(self.register, False)
            self.separate_form.setRowVisible(self.latest_price, False)
            self.latest_price.hide()
        else:
            self.goods_layout.addWidget(self.weight_panel)
            self.fixed_filters.hide()
            self.technical.show()
            self.goods_widget.setVisible(self.goods_mapping.isChecked())
            self.price_mode_panel.show()
            self.price_technical.show()
            self.separate_form.setRowVisible(self.register, True)
            self.separate_form.setRowVisible(self.latest_price, True)
        legacy = bool(self._existing.get("exchange_rule"))
        show_legacy = legacy and not self.fixed_mapping
        self.advanced_form.setRowVisible(self.exchange_rule, show_legacy)
        self.exchange_rule.setVisible(show_legacy)
        self.exchange_rule_label.setVisible(show_legacy)
        self._products = []
        self._selected_products = set()
        self._excluded_products = set()
        self._products_loaded = False
        self.profile_name.setText(name)
        self.custom_goods.clear()
        self.custom_prices.clear()
        self.exchange_rule.clear()
        self.shorten_names.setChecked(False)
        self.price_policies.load(self._existing)
        self.advanced_button.setChecked(False)
        with QSignalBlocker(self.product_search):
            self.product_search.clear()
        with QSignalBlocker(self.only_marked):
            self.only_marked.setChecked(False)
        self.product_list.clear()
        self.product_count.clear()
        self.assortment_mode.setCurrentIndex(0)
        self._assortment_changed()
        entity = self._text(self._existing.get("entity"))
        register = self._text(self._existing_prices().get("entity"))
        set_options(
            self.catalog,
            (
                (key, "Номенклатура" if key == UNF_CATALOG else key)
                for key in sorted(schema.catalogs)
            ),
            entity
            if self.fixed_mapping
            else (
                entity
                or unambiguous(CATALOG_NAMES, schema.catalogs)
                or (next(iter(schema.catalogs)) if len(schema.catalogs) == 1 else "")
            ),
        )
        set_options(
            self.register,
            (
                (key, "Цены номенклатуры" if key == UNF_PRICES else key)
                for key in sorted(schema.registers)
            ),
            register
            if self.fixed_mapping
            else (
                register
                or (
                    UNF_PRICES
                    if UNF_SKU in schema.registers and UNF_PRICES in schema.registers
                    else unambiguous(PRICE_REGISTER_NAMES, schema.registers)
                )
            ),
        )
        self._catalog_changed()
        self._register_changed()
        if self._existing or self.fixed_mapping:
            self._apply_existing()
        else:
            self.price_mode.setCurrentIndex(
                int(
                    bool(selected(self.register))
                    and (self.use_sku.isChecked() or not selected(self.inline_price))
                )
            )
            self._mode_changed()
        self.product_groups.load(self._existing)
        if self.fixed_mapping:
            self.goods_widget.hide()
        else:
            self.goods_widget.setVisible(self.goods_mapping.isChecked())
        self.invalidate()
        if not self.fixed_mapping and (
            not selected(self.catalog)
            or self.goods_mapping.isChecked()
            or (self.price_mode.currentIndex() == 1 and self.price_mapping.isChecked())
        ):
            self.advanced_button.setChecked(True)
        if self._selectable_assortment() and (
            self._selected_products or self._excluded_products
        ):
            QTimer.singleShot(0, lambda: self.products_requested.emit())
        self._initial_inputs = self._draft_inputs()

    def _has_external_prices(self) -> bool:
        prices = self._existing_prices()
        return any(key in prices for key in ("entity", "product_key", "value"))

    def _fixed_problem(self) -> str:
        if self._fixed_source_conflict:
            return (
                "Соответствие полей 1С относится к другому источнику. "
                "Откройте ассортимент через его соответствие или измените источник."
            )
        return self._fixed_validation_error()

    @staticmethod
    def _missing_field(where: str, label: str, name: object) -> str:
        return (
            f"Соответствие полей 1С: {where} недоступно поле «{name}» "
            f"({label}). Дополните публикацию OData или измените соответствие."
        )

    def _fixed_validation_error(self) -> str:
        existing = self._existing
        schema = self._schema
        entity = existing.get("entity")
        if not isinstance(entity, str) or not entity.strip():
            return (
                "Соответствие полей 1С: не указан справочник товаров. "
                "Выберите другое соответствие полей."
            )
        fields = schema.catalogs.get(entity)
        if fields is None:
            return (
                f"Соответствие полей 1С: в метаданных 1С не найден справочник "
                f"товаров «{entity}». Дополните публикацию OData или измените "
                "соответствие."
            )
        name = existing.get("name")
        if (
            not isinstance(name, str)
            or not name.strip()
            or fields.get(name) not in TEXT
        ):
            return self._missing_field(
                f"в справочнике «{entity}»", "название товара", name
            )
        has_rule = "exchange_rule" in existing
        has_sku = "code_source" in existing
        rule = existing.get("exchange_rule")
        sku = existing.get("code_source")
        product_key = existing.get("product_key")
        if has_rule and has_sku:
            return (
                "Соответствие полей 1С: одновременно указаны правило обмена и "
                "SKU. Исправьте соответствие полей."
            )
        if has_rule:
            if not isinstance(rule, str) or not rule.strip():
                return (
                    "Соответствие полей 1С: не указано правило обмена УНФ. "
                    "Измените соответствие полей."
                )
            try:
                UUID(rule)
            except ValueError:
                return (
                    "Соответствие полей 1С: правило обмена УНФ должно быть "
                    "идентификатором UUID. Исправьте соответствие полей."
                )
            if (
                not isinstance(product_key, str)
                or not product_key.strip()
                or fields.get(product_key) not in LINK
            ):
                return self._missing_field(
                    f"в справочнике «{entity}»",
                    "ключ товара для правила обмена",
                    product_key,
                )
        elif has_sku:
            if sku != "unf_sku":
                return (
                    "Соответствие полей 1С: поддерживается только источник "
                    "кодов SKU УНФ. Исправьте соответствие полей."
                )
            if (
                not isinstance(product_key, str)
                or not product_key.strip()
                or fields.get(product_key) not in LINK
            ):
                return self._missing_field(
                    f"в справочнике «{entity}»", "ключ товара для SKU", product_key
                )
            sku_fields = schema.registers.get(UNF_SKU)
            if (
                sku_fields is None
                or sku_fields.get("SKU") not in NUMBER
                or any(
                    sku_fields.get(field) not in LINK
                    for field in (
                        "Номенклатура_Key",
                        "Характеристика_Key",
                        "Партия_Key",
                    )
                )
            ):
                return (
                    "Соответствие полей 1С: в метаданных 1С недоступны поля "
                    "регистра SKU УНФ. Дополните публикацию OData или измените "
                    "соответствие."
                )
        else:
            for role, label in (("plu", "номер ПЛУ"), ("code", "код этикетки")):
                value = existing.get(role)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or value not in fields
                    or fields.get(value) not in NUMBER_OR_TEXT
                ):
                    return self._missing_field(
                        f"в справочнике «{entity}»", label, value
                    )
        prices = self._existing_prices()
        price = existing.get("price")
        if self._has_external_prices():
            if price is not None:
                return (
                    "Соответствие полей 1С: одновременно указаны цена в товаре и "
                    "отдельный набор цен. Исправьте соответствие полей."
                )
            register = prices.get("entity")
            register_fields = (
                schema.registers.get(register) if isinstance(register, str) else None
            )
            if not isinstance(register, str) or register_fields is None:
                return (
                    f"Соответствие полей 1С: в метаданных 1С не найден набор цен "
                    f"«{register}». Дополните публикацию OData или измените "
                    "соответствие."
                )
            if problem := unf_price_problem(
                register, register_fields, schema.catalogs.get(UNIT_CATALOG)
            ):
                return problem
            for key, label, types in (
                ("product_key", "ссылка на товар", LINK),
                ("value", "поле цены", NUMBER_OR_TEXT),
            ):
                value = prices.get(key)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or value not in register_fields
                    or register_fields.get(value) not in types
                ):
                    return self._missing_field(
                        f"в наборе цен «{register}»", label, value
                    )
            period = prices.get("period")
            if period is not None and (
                not isinstance(period, str)
                or not period.strip()
                or period not in register_fields
                or register_fields.get(period)
                not in {"Edm.DateTime", "Edm.DateTimeOffset"}
            ):
                return self._missing_field(
                    f"в наборе цен «{register}»", "дата цены", period
                )
            if (
                not isinstance(product_key, str)
                or not product_key.strip()
                or product_key not in fields
                or fields.get(product_key) not in LINK
            ):
                return self._missing_field(
                    f"в справочнике «{entity}»",
                    "ключ товара для связи с ценами",
                    product_key,
                )
        else:
            if not isinstance(price, str) or not price.strip():
                return (
                    "Соответствие полей 1С: не указан источник цены за кг. "
                    "Измените соответствие полей."
                )
            if price not in fields or fields.get(price) not in NUMBER_OR_TEXT:
                return self._missing_field(
                    f"в справочнике «{entity}»", "цена за кг", price
                )
        return ""

    def _mapping_identity_text(self) -> str:
        existing = self._existing
        mapping = self._text(existing.get("mapping_title")) or self._text(
            existing.get("mapping")
        )
        return (
            f"Сопоставление полей: {mapping}"
            if mapping
            else "Сопоставление полей закреплено за ассортиментом."
        )

    def _apply_existing(self) -> None:
        existing = self._existing
        self._choose(self.goods["name"], existing.get("name"))
        use_sku = existing.get("code_source") == "unf_sku"
        self.use_sku.setChecked(use_sku)
        if use_sku:
            self.use_sku.setVisible(True)
        else:
            for role in ("plu", "code"):
                self._choose(self.goods[role], existing.get(role))
        saved_filter = self._text(existing.get("filter"))
        marker = ""
        if self.fixed_mapping and saved_filter:
            fields = self._schema.catalogs.get(self._text(existing.get("entity")), {})
            for index in range(1, self.goods["weight"].count()):
                candidate = self._text(self.goods["weight"].itemData(index))
                try:
                    standard = weight_filter(fields, candidate, "")
                except ValueError:
                    continue
                if standard == saved_filter:
                    marker = candidate
                    break
        if marker:
            self._choose(self.goods["weight"], marker)
            self.custom_goods.clear()
        else:
            self.custom_goods.setText(saved_filter)
        self.shorten_names.setChecked(existing.get("long_names") == "shorten")
        rule = self._text(existing.get("exchange_rule"))
        if rule:
            self.exchange_rule.setText(rule)
        prices = self._existing_prices()
        if self._has_external_prices() if self.fixed_mapping else prices:
            self.price_mode.setCurrentIndex(1)
            self._choose(self.register, prices.get("entity"))
            self._register_changed()
            self._choose(self.external["product_key"], existing.get("product_key"))
            self._choose(self.external["price_product_key"], prices.get("product_key"))
            self._choose(self.external["price_value"], prices.get("value"))
            self._apply_price_filter(prices.get("filter"))
            self.latest_price.setChecked(bool(self._text(prices.get("period"))))
        else:
            self.price_mode.setCurrentIndex(0)
            self._choose(self.inline_price, existing.get("price"))
        self._mode_changed()
        self._selected_products = _product_keys(existing.get("selected_products"))
        self._excluded_products = _product_keys(existing.get("excluded_products"))
        if self._excluded_products:
            mode = "exclude"
        elif self._selected_products:
            mode = "specific"
        else:
            mode = "all"
        index = self.assortment_mode.findData(mode)
        self.assortment_mode.setCurrentIndex(index if index >= 0 else 0)
        self._assortment_changed()

    def _apply_price_filter(self, value: object) -> None:
        filt = self._text(value)
        if not filt:
            self.price_kind.setCurrentIndex(0)
            self.custom_prices.clear()
            return
        fields = self._schema.registers.get(selected(self.register), {})
        kind_fields = [
            field
            for field in ROLE_FIELDS["price_kind"]
            if fields.get(field) == "Edm.Guid"
        ]
        for kind in self._schema.price_kinds:
            index = self.price_kind.findData(kind.key)
            if index < 0:
                continue
            for field in kind_fields:
                predicate = f"{field} eq guid'{kind.key}'"
                if filt.casefold() == predicate.casefold():
                    self.price_kind.setCurrentIndex(index)
                    self.custom_prices.clear()
                    return
                prefix = f"{predicate} and ("
                if filt.casefold().startswith(prefix.casefold()) and filt.endswith(")"):
                    self.price_kind.setCurrentIndex(index)
                    self.custom_prices.setText(filt[len(prefix) : -1])
                    return
        self.price_kind.setCurrentIndex(0)
        self.custom_prices.setText(filt)

    def invalidate(self) -> None:
        self.reviewed = None
        self.agreed.setChecked(False)
        self.result.hide()
        self.mapping.show()
        self.next.show()
        self.confirm.hide()
        self.back.hide()

    def _catalog_changed(self) -> None:
        entity = selected(self.catalog)
        fields = self._schema.catalogs.get(entity, {})
        if entity != self._group_catalog:
            self.product_groups.load({})
            self._group_catalog = entity
        self.product_groups.set_hierarchy_available(has_product_hierarchy(fields))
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
        sku_fields = self._schema.registers.get(UNF_SKU, {})
        can_use_sku = (
            selected(self.catalog) == UNF_CATALOG
            and fields.get("Ref_Key") == "Edm.Guid"
            and sku_fields.get("SKU") in NUMBER
            and all(
                sku_fields.get(field) == "Edm.Guid"
                for field in ("Номенклатура_Key", "Характеристика_Key", "Партия_Key")
            )
        )
        self.use_sku.setVisible(can_use_sku)
        self.use_sku.setChecked(can_use_sku)
        self._sku_changed()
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
        retail = [
            kind.key for kind in kinds if kind.title.casefold() == "розничная цена"
        ]
        unf = selected(self.register) == UNF_PRICES
        self.price_policies.show_units(unf and self.price_mode.currentIndex() == 1)
        set_options(
            self.price_kind,
            ((kind.key, kind.title) for kind in kinds),
            retail[0] if unf and len(retail) == 1 else "",
        )
        self.price_kind.setEnabled(bool(kinds))
        supports_period = fields.get("Period") in {"Edm.DateTime", "Edm.DateTimeOffset"}
        if not self.fixed_mapping:
            self.latest_price.setVisible(supports_period)
            self.latest_price.setChecked(supports_period and unf)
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

    def _sku_changed(self) -> None:
        rule = bool(self.exchange_rule.text().strip())
        self.use_sku.setEnabled(not rule)
        use_sku = self.use_sku.isChecked() and not rule
        self.sku_hint.setText(
            "В этом сохранённом ассортименте ПЛУ берётся из правила УНФ."
            if rule
            else "ПЛУ и код этикетки берутся из SKU УНФ."
        )
        self.sku_hint.setVisible(not self.fixed_mapping and (use_sku or rule))
        self.price_policies.show_sku(use_sku, exchange_rule=rule)
        self.external["product_key"].setEnabled(not use_sku)
        for role in ("plu", "code"):
            self.goods[role].setEnabled(not use_sku and not rule)
        self.goods_mapping.setChecked(
            not all(
                selected(combo)
                for role, combo in self.goods.items()
                if not (use_sku or rule) or role not in {"plu", "code"}
            )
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
        if self.fixed_mapping:
            self.price_mode_panel.hide()
            self.inline.hide()
            self.separate.setVisible(external)
            self.price_technical.hide()
            self.custom_prices.setEnabled(external)
            self.advanced_form.setRowVisible(self.custom_prices, external)
        else:
            self.price_mode_panel.show()
            self.inline.setVisible(not external)
            self.separate.setVisible(external)
            self.price_technical.setVisible(external)
            self.custom_prices.setEnabled(external)
            self.advanced_form.setRowVisible(self.custom_prices, True)
        self.price_policies.show_units(
            external and selected(self.register) == UNF_PRICES
        )
        self.invalidate()

    def _assortment_changed(self) -> None:
        selectable = self._selectable_assortment()
        self.assortment_panel.setVisible(selectable)
        if self._exclude():
            hint = (
                "Отметьте товары, которые нужно исключить. Остальные товары, "
                "подходящие под отбор профиля, войдут в выгрузку. Исключения не "
                "считаются пропусками и не удаляют прежние записи на весах. "
                "Недоступные в текущем списке исключения сохраняются по UUID. "
                "Отметки этого режима хранятся отдельно от режима «Только "
                "отмеченные»."
            )
        elif self._specific():
            hint = (
                "Отметьте товары, которые нужно выгрузить. Поиск и обновление "
                "списка сохраняют отметки. Отметки этого режима хранятся "
                "отдельно от режима «Все по отбору, кроме выбранных»."
            )
        else:
            hint = "В выгрузку войдут все товары, подходящие под отбор профиля."
        self.assortment_hint.setText(hint)
        if selectable:
            self._render_products()
        self.invalidate()

    def _request_products(self) -> None:
        if self._selectable_assortment():
            self.products_requested.emit()

    def _groups_changed(self) -> None:
        self._products.clear()
        self._products_loaded = False
        if self._selectable_assortment():
            self._render_products()
        self.invalidate()

    def show_products(self, products: list[tuple[str, str]]) -> None:
        unique: dict[str, str] = {}
        for key, name in products:
            text = _product_key(key)
            if text:
                unique.setdefault(text, str(name).strip())
        self._products = list(unique.items())
        self._products_loaded = True
        self._render_products()

    @staticmethod
    def _matches(key: str, name: str, query: str) -> bool:
        return not query or query in name.casefold() or query in key.casefold()

    def _render_products(self, *_args: object) -> None:
        query = self.product_search.text().strip().casefold()
        marked = self._marked_products()
        only_marked = self.only_marked.isChecked()
        shown = [
            (key, name)
            for key, name in self._products
            if self._matches(key, name, query) and (not only_marked or key in marked)
        ]
        available = {key for key, _ in self._products}
        missing = sorted(marked - available)
        with QSignalBlocker(self.product_list):
            self.product_list.clear()
            for key, name in shown:
                self._add_product_item(key, name)
            for key in missing:
                self._add_product_item(
                    key,
                    "Товар больше не доступен",
                    tooltip=f"{key}\nТовар не найден в текущем отборе.",
                )
        self._update_product_count()

    def _add_product_item(self, key: str, name: str, *, tooltip: str = "") -> None:
        item = QListWidgetItem(name)
        item.setData(Qt.ItemDataRole.UserRole, key)
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(
            Qt.CheckState.Checked
            if key in self._marked_products()
            else Qt.CheckState.Unchecked
        )
        item.setToolTip(tooltip or f"{name}\n{key}")
        self.product_list.addItem(item)

    def _update_product_count(self) -> None:
        query = self.product_search.text().strip().casefold()
        mode = self._assortment_kind()
        marked = self._marked_products()
        total = len(self._products)
        available = {key for key, _ in self._products}
        only_marked = self.only_marked.isChecked()
        shown = sum(
            1
            for key, name in self._products
            if self._matches(key, name, query) and (not only_marked or key in marked)
        )
        missing = len(marked - available)
        parts: list[str] = []
        if not self._products_loaded:
            parts.append("Список товаров ещё не загружен.")
            if marked:
                label = (
                    "Отмечено к исключению"
                    if mode == "exclude"
                    else "Отмечено к выгрузке"
                )
                parts.append(f"{label}: {len(marked)}.")
        elif not total and not missing:
            parts.append("Подходящих товаров не найдено.")
        else:
            if mode == "exclude":
                parts.append(
                    f"Отмечено к исключению: {len(marked)} из {total + missing}."
                )
                if marked:
                    parts.append("Остальные подходящие товары будут выгружены.")
                else:
                    parts.append("Будут выгружены все товары по отбору.")
            elif mode == "specific":
                parts.append(
                    f"Отмечено к выгрузке: {len(marked)} из {total + missing}."
                )
            else:
                parts.append(f"Товаров в списке: {total}.")
            if total:
                parts.append(f"Доступно в списке: {total}.")
            if shown != total:
                parts.append(f"Показано: {shown}.")
            if missing:
                if mode == "exclude":
                    parts.append(
                        f"Недоступных исключений: {missing} — они сохранены по UUID."
                    )
                else:
                    parts.append(
                        f"Нет в текущем списке: {missing} — отметки сохранены."
                    )
        self.product_count.setText(" ".join(parts))

    def _product_checked(self, item: QListWidgetItem) -> None:
        key = _product_key(item.data(Qt.ItemDataRole.UserRole))
        if key is None or not self._selectable_assortment():
            return
        marked = self._marked_products()
        if item.checkState() == Qt.CheckState.Checked:
            marked.add(key)
        else:
            marked.discard(key)
        self.invalidate()
        available = {item_key for item_key, _ in self._products}
        if key not in available or self.only_marked.isChecked():
            QTimer.singleShot(0, self._render_products)
        else:
            self._update_product_count()

    def product_catalog(self) -> tuple[str, str]:
        if self.fixed_mapping:
            problem = self._fixed_problem()
            if problem:
                raise ValueError(problem)
            entity = self._text(self._existing.get("entity"))
            name = self._text(self._existing.get("name"))
        else:
            entity = selected(self.catalog)
            if not entity:
                raise ValueError("Выберите справочник товаров.")
            name = selected(self.goods["name"])
            if not name:
                raise ValueError("Выберите поле с названием товара.")
        return entity, name

    def product_query(self) -> tuple[str, str, str]:
        entity, name = self.product_catalog()
        product_filter = weight_filter(
            self._schema.catalogs.get(entity, {}),
            selected(self.goods["weight"]),
            self.custom_goods.text().strip(),
        )
        return entity, name, product_filter

    def _selected_price_kind_title(self) -> str:
        if self.price_mode.currentIndex() != 1:
            return ""
        kind = selected(self.price_kind)
        title = self.price_kind.currentText().strip()
        if not kind or not title:
            return ""
        try:
            UUID(title)
        except ValueError:
            return title
        return ""

    def proposal(self, require_selection: bool = True) -> DraftProfile:
        if not self.source_id:
            raise ValueError("Выберите источник 1С для ассортимента.")
        if self.fixed_mapping:
            problem = self._fixed_problem()
            if problem:
                raise ValueError(problem)
        entity, name, product_filter = self.product_query()
        candidate: dict[str, object] = {
            key: deepcopy(value)
            for key, value in self._existing.items()
            if key not in _OWN_PROFILE_FIELDS
        }
        candidate["source"] = self.source_id
        if self.fixed_mapping:
            for field in MAPPING_TECHNICAL_FIELDS:
                if field in self._existing:
                    candidate[field] = deepcopy(self._existing[field])
            candidate["filter"] = product_filter
        else:
            candidate.update(entity=entity, filter=product_filter, name=name)
            rule = self.exchange_rule.text().strip()
            if rule:
                try:
                    rule = str(UUID(rule))
                except ValueError:
                    raise ValueError(
                        "Правило обмена УНФ: укажите идентификатор (UUID)."
                    ) from None
                product_key = self._text(self._existing.get("product_key")) or "Ref_Key"
                candidate.update(exchange_rule=rule, product_key=product_key)
            elif self.use_sku.isChecked():
                candidate.update(code_source="unf_sku", product_key="Ref_Key")
            else:
                product_fields = {
                    role: selected(self.goods[role]) for role in ("plu", "code")
                }
                if not all(product_fields.values()):
                    raise ValueError("Выберите поля для ПЛУ и кода этикетки.")
                candidate.update(product_fields)
        if self.shorten_names.isChecked():
            candidate["long_names"] = "shorten"
        if self.price_mode.currentIndex() == 0:
            if not self.fixed_mapping:
                price = selected(self.inline_price)
                if not price:
                    raise ValueError(
                        "Выберите в карточке поле с актуальной ценой за кг."
                    )
                candidate["price"] = price
        else:
            if self.fixed_mapping:
                candidate["prices"] = self._fixed_prices()
            else:
                if rule:
                    product_key = (
                        self._text(self._existing.get("product_key")) or "Ref_Key"
                    )
                elif self.use_sku.isChecked():
                    product_key = "Ref_Key"
                else:
                    product_key = None
                candidate.update(self._separate_prices(product_key))
            kind_title = self._selected_price_kind_title()
            if kind_title:
                candidate["price_kind_title"] = kind_title
        self.price_policies.save_to(candidate)
        group_ids, include_subgroups = self.product_groups.selection()
        if group_ids:
            candidate["product_groups"] = list(group_ids)
            if include_subgroups:
                candidate["include_subgroups"] = True
        if self._specific():
            if require_selection and not self._selected_products:
                raise ValueError(
                    "Отметьте хотя бы один товар или выберите весь ассортимент "
                    "по отбору."
                )
            if self._selected_products:
                candidate["selected_products"] = sorted(self._selected_products)
        elif self._exclude():
            if require_selection and not self._excluded_products:
                raise ValueError(
                    "Отметьте хотя бы один товар для исключения или выберите "
                    "весь ассортимент по отбору."
                )
            if self._excluded_products:
                candidate["excluded_products"] = sorted(self._excluded_products)
        return self.profile_name.text().strip(), candidate

    def _fixed_prices(self) -> dict[str, object]:
        source = self._existing_prices()
        prices = {
            key: deepcopy(value)
            for key, value in source.items()
            if key not in _OWN_PRICE_FIELDS
        }
        for field in MAPPING_PRICE_FIELDS:
            if field in source:
                prices[field] = deepcopy(source[field])
        register = self._text(source.get("entity"))
        fields = self._schema.registers.get(register, {})
        kind_fields = [
            field
            for field in ROLE_FIELDS["price_kind"]
            if fields.get(field) == "Edm.Guid"
        ]
        custom = self.custom_prices.text().strip()
        kind = selected(self.price_kind)
        if kind and not kind_fields:
            raise ValueError(
                "В наборе цен недоступен вид цены. Измените соответствие полей."
            )
        if kind_fields and not (kind or custom):
            raise ValueError(
                "Выберите вид цены или добавьте отбор цен в расширенных настройках."
            )
        if kind:
            predicate = f"{kind_fields[0]} eq guid'{kind}'"
            prices["filter"] = f"{predicate} and ({custom})" if custom else predicate
        elif custom:
            prices["filter"] = custom
        else:
            prices.pop("filter", None)
        return prices

    def _separate_prices(self, product_key: str | None = None) -> dict[str, object]:
        register = selected(self.register)
        keys = {role: selected(combo) for role, combo in self.external.items()}
        link_key = product_key or keys["product_key"]
        if not register or not all(
            (keys["price_product_key"], keys["price_value"], link_key)
        ):
            raise ValueError("Выберите набор цен, ключи для связи и поле с ценой.")
        fields = self._schema.registers[register]
        if problem := unf_price_problem(
            register, fields, self._schema.catalogs.get(UNIT_CATALOG)
        ):
            raise ValueError(problem)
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
        source = self._existing_prices()
        prices: dict[str, object] = {
            key: value for key, value in source.items() if key not in _OWN_PRICE_FIELDS
        }
        prices.update(
            entity=register,
            product_key=keys["price_product_key"],
            value=keys["price_value"],
        )
        if self.latest_price.isChecked():
            period = "Period"
            if self._text(source.get("entity")) == register and self._text(
                source.get("period")
            ):
                period = self._text(source.get("period"))
            prices["period"] = period
        if kind:
            predicate = f"{kind_fields[0]} eq guid'{kind}'"
            prices["filter"] = f"{predicate} and ({custom})" if custom else predicate
        elif custom:
            prices["filter"] = custom
        return {"product_key": link_key, "prices": prices}

    def show_review(self, draft: DraftProfile, catalog: CatalogResult) -> None:
        self.reviewed = draft
        self.agreed.setChecked(False)
        profile = draft[1]
        if profile.get("code_source") == "unf_sku":
            codes = "ПЛУ и код этикетки: SKU УНФ"
        elif profile.get("exchange_rule"):
            codes = "ПЛУ: правило обмена УНФ · Код этикетки: SKU УНФ"
        else:
            codes = f"ПЛУ: {profile.get('plu')} · Код этикетки: {profile.get('code')}"
        prices = profile.get("prices")
        if isinstance(prices, dict):
            price = f"{prices.get('entity')} → {prices.get('value')}"
            if selected(self.price_kind):
                price += f" ({self.price_kind.currentText()})"
        else:
            price = f"поле товара {profile.get('price')}"
        if profile.get("missing_price") == MissingPrice.ZERO:
            price += (
                "\nПрежний режим: если цены нет, на весы уйдёт "
                "0,00 ₽/кг взамен прежней цены ПЛУ."
            )
        elif profile.get("allow_zero_price") is True:
            price += (
                "\nЯвная нулевая цена из 1С разрешена; отсутствующая цена "
                "не заменяется нулём."
            )
        lines = [codes, f"Цена за кг: {price}"]
        if profile.get("exchange_rule"):
            lines.append(
                "При нескольких SKU используется единственное назначение ПЛУ."
                if profile.get("multiple_sku") == MultipleSku.ASSIGNED
                else "При нескольких SKU выгрузка останавливается."
            )
        groups = profile.get("product_groups")
        if isinstance(groups, list) and groups:
            subgroups = " с вложенными" if profile.get("include_subgroups") else ""
            lines.append(f"Групп в отборе{subgroups}: {len(groups)}.")
        if profile.get("code_source") == "unf_sku":
            if profile.get("missing_sku") == MissingSku.SKIP.value:
                lines.append(
                    "Если подходящий SKU не найден, товар пропускается; "
                    "прежняя запись ПЛУ на весах сохраняется."
                )
            else:
                lines.append("Если подходящий SKU не найден, выгрузка останавливается.")
        selected_products = profile.get("selected_products")
        if isinstance(selected_products, list) and selected_products:
            lines.append(f"Выгружаются только отмеченные: {len(selected_products)}.")
        self.review_sources.setText("\n".join(lines))
        self.preview.show_catalog(catalog)
        self.mapping.hide()
        self.next.hide()
        self.confirm.show()
        self.back.show()
        self.result.show()
