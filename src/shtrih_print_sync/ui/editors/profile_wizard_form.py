"""Сборка формы мастера ассортимента и навигации по шагам."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QVBoxLayout,
    QWidget,
)

from ...domain.labels import LABEL_NAME_LENGTH
from ..widgets.icons import icon_button
from ..widgets.operator import ActionRow
from .catalog_preview import CatalogPreview
from .price_policy_fields import PricePolicyFields
from .product_groups import ProductGroupFields


class ProfileWizardForm(QWidget):
    def _build_form(self) -> None:
        stages = QVBoxLayout(self)
        stages.setContentsMargins(0, 0, 0, 0)
        self._build_source(stages)
        self._build_mapping(stages)
        self._build_navigation()
        self._build_review(stages)

    def _build_source(self, stages: QVBoxLayout) -> None:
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

    def _build_mapping(self, stages: QVBoxLayout) -> None:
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
        self.profile_name.setAccessibleName("Название ассортимента")
        self.catalog = QComboBox()
        self.goods: dict[str, QComboBox] = {}
        form.addRow("Название ассортимента", self.profile_name)
        layout.addLayout(form)
        self.fixed_filters = QWidget()
        self.fixed_filters_layout = QVBoxLayout(self.fixed_filters)
        self.fixed_filters_layout.setContentsMargins(0, 0, 0, 0)
        self.fixed_filters.hide()
        layout.addWidget(self.fixed_filters)
        technical_layout = self._build_goods()
        self._build_assortment(layout)
        self._build_prices(layout, technical_layout)
        self._build_advanced(layout)

    def _build_goods(self) -> QVBoxLayout:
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
        return technical_layout

    def _build_assortment(self, layout: QVBoxLayout) -> None:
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
        layout.addWidget(self.product_groups)
        self.assortment_panel = QWidget()
        panel = QVBoxLayout(self.assortment_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        search_row = QHBoxLayout()
        self.product_search = QLineEdit()
        self.product_search.setAccessibleName("Поиск товаров в ассортименте")
        self.product_search.setPlaceholderText("Поиск по названию или идентификатору")
        self.load_products = icon_button("Загрузить товары", "export")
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
        panel.addWidget(self.product_list)
        self.product_count = QLabel()
        self.product_count.setWordWrap(True)
        panel.addWidget(self.product_count)
        self.assortment_panel.hide()
        layout.addWidget(self.assortment_panel)

    def _build_prices(self, layout: QVBoxLayout, technical_layout: QVBoxLayout) -> None:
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

    def _build_advanced(self, layout: QVBoxLayout) -> None:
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
        advanced_layout.addWidget(self.technical)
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

    def _build_navigation(self) -> None:
        self.navigation = ActionRow()
        controls = self.navigation.controls
        self.next = icon_button("Проверить ассортимент", "view", "primaryButton")
        controls.addWidget(self.next)

        self.confirm = icon_button("Сохранить ассортимент", "save", "primaryButton")
        self.confirm.setEnabled(False)
        self.confirm.hide()
        controls.addWidget(self.confirm)
        self.back = icon_button("Назад", "back")
        self.back.hide()
        secondary = QHBoxLayout()
        secondary.addWidget(self.back)
        self.cancel_button = icon_button("Отмена", "back")
        secondary.addWidget(self.cancel_button)
        controls.addLayout(secondary)

    def _build_review(self, stages: QVBoxLayout) -> None:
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

    @staticmethod
    def _form(parent: QWidget | None = None) -> QFormLayout:
        form = QFormLayout(parent)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        return form
