"""Встроенный мастер сопоставления полей товаров из 1С."""

from collections.abc import Iterable
from copy import deepcopy
from uuid import UUID

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QListWidgetItem,
)

from ...application.mapping import OPTIONAL_MAPPING_FIELDS, validate_mapping
from ...application.profile_draft import DraftProfile, profile_draft, split_price_filter
from ...domain.assortment import assortment_fields, filtered_products, product_choices
from ...domain.assortment import product_key as _product_key
from ...domain.assortment import product_keys as _product_keys
from ...domain.catalog import CatalogResult
from ...domain.schema import (
    BOOLEAN,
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
    has_product_hierarchy,
    price_kind_fields,
    unambiguous,
    weight_filter,
)
from ...domain.settings import MissingPrice, MissingSku, MultipleSku
from .profile_wizard_form import ProfileWizardForm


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


class ProfileWizard(ProfileWizardForm):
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
        self._build_form()
        self._connect_signals()

    def _connect_signals(self) -> None:
        self.open_source.clicked.connect(self.open_source_requested.emit)
        self.source_change.clicked.connect(self.source_change_requested.emit)
        self.product_groups.load_requested.connect(self.groups_requested.emit)
        self.product_groups.changed.connect(self._groups_changed)
        self.load_products.clicked.connect(self._request_products)
        self.product_list.itemChanged.connect(self._product_checked)
        self.next.clicked.connect(self.preview_requested.emit)
        self.confirm.clicked.connect(self.profile_confirmed.emit)
        self.back.clicked.connect(self.invalidate)
        self.cancel_button.clicked.connect(self.cancelled.emit)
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
    def _text(value: object) -> str:
        return value.strip() if isinstance(value, str) else ""

    @staticmethod
    def _choose(combo: QComboBox, value: object) -> None:
        text = ProfileWizard._text(value)
        if not text:
            return
        index = combo.findData(text)
        if index < 0:
            combo.addItem(f"{text} (нет в источнике)", text)
            index = combo.count() - 1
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
        self._existing = deepcopy(existing) if existing else {}
        self.fixed_mapping = fixed_mapping is True
        self._configure_source(source_id, source_title, can_change_source)
        self._configure_mapping_mode()
        self._reset_assortment(name)
        self._load_entities(schema)
        self._restore_inputs()

    def _configure_source(
        self, source_id: str, source_title: str, can_change_source: bool
    ) -> None:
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
        self._refresh_source_panel(can_change_source)

    def _refresh_source_panel(self, can_change_source: bool) -> None:
        fixed_error = self._fixed_problem() if self.fixed_mapping else ""
        label = self.source_title or self.source_id
        self.source_label.setText(
            f"Источник 1С: {label}" if label else "Источник 1С не выбран."
        )
        self.source_change.setVisible(
            can_change_source and bool(self.source_id) and not self.fixed_mapping
        )
        show_source = self.fixed_mapping and bool(self.source_id)
        self.open_source.setVisible(show_source)
        self.open_source.setEnabled(show_source)
        self.source_panel.show()
        self.mapping_context.setVisible(self.fixed_mapping)
        self.mapping_context.setText(
            self._mapping_identity_text() if self.fixed_mapping else ""
        )
        self.fixed_warning.setText(fixed_error)
        self.fixed_warning.setVisible(self.fixed_mapping and bool(fixed_error))

    def _configure_mapping_mode(self) -> None:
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

    def _reset_assortment(self, name: str) -> None:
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

    def _load_entities(self, schema: PublishedSchema) -> None:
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

    def _restore_inputs(self) -> None:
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
        try:
            validate_mapping(self._fixed_fields(), self._schema)
        except ValueError as error:
            return f"Соответствие полей 1С: {error}"
        return ""

    def _fixed_fields(self) -> dict[str, object]:
        fields = dict(self._existing, source=self.source_id)
        if not self._has_external_prices():
            fields.pop("prices", None)
        return fields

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
        kind, custom = split_price_filter(
            self._schema, selected(self.register), self._text(value)
        )
        self.price_kind.setCurrentIndex(max(0, self.price_kind.findData(kind)))
        self.custom_prices.setText(custom)

    def invalidate(self) -> None:
        self.reviewed = None
        self.agreed.setChecked(False)
        self.result.hide()
        self.mapping.show()
        self.next.show()
        self.confirm.hide()
        self.back.hide()
        self.navigation.reflow()

    def _catalog_changed(self) -> None:
        entity = selected(self.catalog)
        fields = self._schema.catalogs.get(entity, {})
        if entity != self._group_catalog:
            self.product_groups.load({})
            self._selected_products.clear()
            self._excluded_products.clear()
            self._groups_changed()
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
        sku_available = can_use_sku(self._schema, entity)
        self.use_sku.setVisible(sku_available)
        self.use_sku.setChecked(sku_available)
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
        kind_fields = price_kind_fields(fields)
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
        elif len(kind_fields) == 1 and self._schema.price_kinds_available:
            self.kind_hint.setText(
                "Справочник видов цен пуст. Укажите отбор цен в расширенных настройках."
            )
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
        self._products = product_choices(products)
        self._products_loaded = True
        self._render_products()

    def _render_products(self, *_args: object) -> None:
        shown, missing = filtered_products(
            self._products,
            self._marked_products(),
            self.product_search.text(),
            self.only_marked.isChecked(),
        )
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
        self._update_product_count(len(shown), len(missing))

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

    def _update_product_count(self, shown: int, missing: int) -> None:
        mode = self._assortment_kind()
        marked = self._marked_products()
        total = len(self._products)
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
            missing = len(marked - available)
            self._update_product_count(self.product_list.count() - missing, missing)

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
        entity, name, product_filter = self.product_query()
        mapping = (
            self._fixed_fields()
            if self.fixed_mapping
            else self._editable_fields(entity, name)
        )
        draft = profile_draft(
            self._schema,
            self._existing,
            mapping,
            product_filter=product_filter,
            kind=selected(self.price_kind),
            kind_title=self._selected_price_kind_title(),
            custom_prices=self.custom_prices.text().strip(),
            shorten_names=self.shorten_names.isChecked(),
            policies=self.price_policies.policies(),
            assortment=assortment_fields(
                self._assortment_kind(),
                self._marked_products(),
                self.product_groups.selection(),
                require_selection,
            ),
        )
        return self.profile_name.text().strip(), draft

    def _editable_fields(self, entity: str, name: str) -> dict[str, object]:
        mapping: dict[str, object] = {
            "source": self.source_id,
            "entity": entity,
            "name": name,
        }
        if self._existing.get("entity") == entity:
            for key in OPTIONAL_MAPPING_FIELDS:
                if key in self._existing:
                    mapping[key] = self._existing[key]
        rule = self.exchange_rule.text().strip()
        if rule:
            mapping.update(
                exchange_rule=rule,
                product_key=self._text(self._existing.get("product_key")) or "Ref_Key",
            )
        elif self.use_sku.isChecked():
            mapping.update(code_source="unf_sku", product_key="Ref_Key")
        else:
            mapping.update({key: selected(self.goods[key]) for key in ("plu", "code")})
        if self.price_mode.currentIndex() == 0:
            mapping["price"] = selected(self.inline_price)
        else:
            mapping.setdefault("product_key", selected(self.external["product_key"]))
            register = selected(self.register)
            prices = {
                "entity": register,
                "product_key": selected(self.external["price_product_key"]),
                "value": selected(self.external["price_value"]),
            }
            if self.latest_price.isChecked():
                source = self._existing_prices()
                period = (
                    self._text(source.get("period"))
                    if source.get("entity") == register
                    else ""
                )
                prices["period"] = period or "Period"
            mapping["prices"] = prices
        return mapping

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
        self.navigation.reflow()
        self.result.show()
