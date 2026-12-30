"""Ассортименты, мастер подбора и предпросмотр каталога."""

import asyncio
from collections.abc import Callable, Mapping
from copy import deepcopy
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...application.drafts import UNSET, ProfileDraft
from ...application.profile_draft import DraftProfile, retarget_existing
from ...domain.catalog import CatalogResult
from ...domain.schema import PublishedSchema
from ...domain.settings import Profile
from ...domain.validation import section
from ...infrastructure.jobs import (
    describe_error,
    list_product_groups,
    list_products,
    preview_catalog,
)
from ...infrastructure.odata.client import open_source
from ...infrastructure.odata.discovery import discover_schema
from ...infrastructure.odata.prices import UNF_PRICES
from ...infrastructure.storage.decoding import load_profile, load_source
from ...infrastructure.storage.migrations import bind_profile, resolve_profile
from ..editors.catalog_preview import CatalogPreview
from ..editors.price_policy_fields import PricePolicyFields
from ..editors.profile_wizard import ProfileWizard
from ..widgets.icons import icon_button
from ..widgets.step import Step, question
from .forms import FormTools, PanelContext
from .settings_map import ScaleMapCheckStatus
from .sources import Sources

PROFILE_FIELDS = (
    ("filter", "Отбор товаров OData"),
    ("long_names", "Длинные названия (shorten — разрешить сокращение)"),
    ("prices_filter", "Отбор цен OData (необязательно)"),
)


class Profiles(FormTools):
    def __init__(
        self,
        *,
        context: PanelContext,
        sources: Sources,
        scroll: Callable[[], QScrollArea],
        open_section: Callable[[str], None],
        operation_error: QLabel,
    ) -> None:
        self.context = context
        self.sources = sources
        self.scroll = scroll
        self.open_section = open_section
        self._operation_error = operation_error
        self._editing_profile: str | None = None
        self._wizard_profile: str | None = None
        self._wizard_source: str | None = None
        self._wizard_mapping: str | None = None

    def _build_profiles_panel(self) -> QFrame:
        panel, outer = self._panel("Ассортимент")
        self._profile_standard = QWidget()
        layout = QVBoxLayout(self._profile_standard)
        layout.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._profile_standard)
        self._profile_hint = QLabel()
        self._profile_hint.setWordWrap(True)
        self._profile_hint.setObjectName("subtitle")
        layout.addWidget(self._profile_hint)
        self._connect_source = icon_button(
            "Перейти к подключению 1С", "source", "primaryButton"
        )
        self._connect_source.clicked.connect(lambda: self.open_section("source"))
        layout.addWidget(self._connect_source)
        self._wizard = ProfileWizard()
        self._wizard.preview_requested.connect(self._review_wizard)
        self._wizard.products_requested.connect(self._read_product_choices)
        self._wizard.groups_requested.connect(self._read_product_groups)
        self._wizard.source_change_requested.connect(self._change_wizard_source)
        self._wizard.open_source_requested.connect(self._open_wizard_source)
        self._wizard.profile_confirmed.connect(self._confirm_wizard)
        self._wizard.cancelled.connect(self._request_cancel_wizard)
        outer.addWidget(self._wizard)
        self._wizard.hide()
        row = QHBoxLayout()
        self._profile_list = QListWidget()
        self._profile_list.setAccessibleName("Профили ассортимента")
        self._profile_list.setMinimumHeight(110)
        row.addWidget(self._profile_list, 1)
        side = QVBoxLayout()
        self._profile_wizard_button = icon_button(
            "Создать ассортимент…", "add", "primaryButton"
        )
        self._profile_wizard_button.clicked.connect(lambda: self._start_wizard())
        side.addWidget(self._profile_wizard_button)
        self._profile_edit_button = icon_button("Изменить ассортимент…", "edit")
        self._profile_edit_button.clicked.connect(self._edit_profile)
        side.addWidget(self._profile_edit_button)
        self._profile_source_change = icon_button(
            "Сменить источник или сопоставление…", "source"
        )
        self._profile_source_change.setObjectName("profileSourceChangeButton")
        self._profile_source_change.setToolTip(
            "Перепривязать ассортимент к другому источнику или сопоставлению "
            "полей. При смене источника выбор товаров, исключения, группы и "
            "отборы цен сбрасываются. После смены проверьте ассортимент заново."
        )
        self._profile_source_change.clicked.connect(self._change_profile_source)
        self._profile_open_source = icon_button("Открыть в 1С", "source")
        self._profile_open_source.setObjectName("profileOpenSourceButton")
        self._profile_open_source.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "выбранного ассортимента."
        )
        self._profile_open_source.clicked.connect(self._open_selected_profile_source)
        self._profile_copy = icon_button("Копировать ассортимент", "copy")
        self._profile_copy.clicked.connect(self._copy_profile)
        self._profile_list.itemSelectionChanged.connect(
            self.context.update_actions_enabled
        )
        advanced_button = icon_button("Ещё", "settings")
        self._more = advanced_button
        advanced_button.setCheckable(True)
        side.addWidget(advanced_button)
        manual = QWidget()
        manual_layout = QVBoxLayout(manual)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        manual.hide()
        advanced_button.toggled.connect(manual.setVisible)
        side.addWidget(manual)
        add = icon_button("Добавить вручную…", "add", "secondaryButton")
        add.clicked.connect(lambda: self._open_profile_form(None))
        edit = icon_button("Изменить поля вручную…", "edit")
        edit.clicked.connect(self._edit_profile_fields)
        remove = icon_button("Удалить из программы", "remove", "dangerButton")
        remove.clicked.connect(self._remove_profile)
        self._selected_actions = (
            self._profile_copy,
            self._profile_open_source,
            self._profile_source_change,
            edit,
            remove,
        )
        manual_layout.addWidget(self._profile_copy)
        manual_layout.addWidget(self._profile_open_source)
        manual_layout.addWidget(self._profile_source_change)
        manual_layout.addWidget(add)
        manual_layout.addWidget(edit)
        manual_layout.addSpacing(10)
        manual_layout.addWidget(remove)
        side.addStretch(1)
        row.addLayout(side)
        layout.addLayout(row)

        self._profile_form = QWidget()
        form = self._form(self._profile_form)
        self._profile_id_label = QLabel("Идентификатор профиля")
        self._profile_id = QLineEdit()
        self._profile_id.setAccessibleName(self._profile_id_label.text())
        form.addRow(self._profile_id_label, self._profile_id)
        self._profile_source = QComboBox()
        self._profile_source.setObjectName("profileSource")
        self._profile_source.currentIndexChanged.connect(
            lambda _index: self._profile_source_changed()
        )
        self._profile_source_label = QLabel("Источник 1С")
        self._describe_combo(self._profile_source, self._profile_source_label.text())
        form.addRow(self._profile_source_label, self._profile_source)
        self._profile_mapping_label = QLabel("Сопоставление полей 1С")
        self._profile_mapping = QComboBox()
        self._profile_mapping.setObjectName("profileMapping")
        self._profile_mapping.currentIndexChanged.connect(
            lambda _index: self._profile_mapping_changed()
        )
        form.addRow(self._profile_mapping_label, self._profile_mapping)
        self._describe_combo(self._profile_mapping, self._profile_mapping_label.text())
        self._profile_source_hint = QLabel(
            "Источник сохранённого ассортимента меняется отдельной командой "
            "«Сменить источник или сопоставление…», чтобы не переносить "
            "товары и цены вслепую."
        )
        self._profile_source_hint.setObjectName("subtitle")
        self._profile_source_hint.setWordWrap(True)
        form.addRow(self._profile_source_hint)
        self._profile_mapping_hint = QLabel(
            "Технические поля 1С задаются в сопоставлении полей на вкладке «1С»."
        )
        self._profile_mapping_hint.setObjectName("subtitle")
        self._profile_mapping_hint.setWordWrap(True)
        form.addRow(self._profile_mapping_hint)
        self._profile_open_source_form = icon_button(
            "Открыть в 1С", "source", "secondaryButton"
        )
        self._profile_open_source_form.setObjectName("profileFormOpenSourceButton")
        self._profile_open_source_form.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "этого ассортимента."
        )
        self._profile_open_source_form.clicked.connect(self._open_form_profile_source)
        form.addRow(self._profile_open_source_form)
        self._profile_edits: dict[str, QLineEdit] = {}
        for key, label in PROFILE_FIELDS:
            edit_field = QLineEdit()
            form.addRow(label, edit_field)
            self._profile_edits[key] = edit_field
        for field in (self._profile_id, *self._profile_edits.values()):
            field.textChanged.connect(
                lambda _text: self.context.mark_form_edited("profile")
            )
        self._profile_price_policies = PricePolicyFields()
        for policy in (
            self._profile_price_policies.missing,
            self._profile_price_policies.missing_sku,
            self._profile_price_policies.multiple_sku,
            self._profile_price_policies.wrong_unit,
        ):
            policy.currentIndexChanged.connect(
                lambda _index: self.context.mark_form_edited("profile")
            )
        self._profile_price_policies.allow_zero.toggled.connect(
            lambda _checked: self.context.mark_form_edited("profile")
        )
        form.addRow(QLabel("Правила выгрузки"))
        form.addRow(self._profile_price_policies)
        form.addRow(
            self._form_buttons(
                "Сохранить ассортимент", self._save_profile, self._cancel_profile
            )
        )
        self._profile_error = self._error_label()
        layout.addWidget(self._profile_form)
        layout.addWidget(self._profile_error)
        self._profile_form.hide()

        preview_row = QHBoxLayout()
        preview_row.addStretch(1)
        self._preview_button = icon_button(
            "Посмотреть товары", "view", "secondaryButton"
        )
        self._preview_button.clicked.connect(self._read_preview)
        preview_row.addWidget(self._preview_button)
        layout.addLayout(preview_row)
        self._preview_box = CatalogPreview()
        self._preview_box.hide()
        layout.addWidget(self._preview_box)
        self._profile_list.itemSelectionChanged.connect(self._preview_box.hide)
        return panel

    def _fill_profile_mappings(self, source_id: object, current: object = "") -> None:
        source_id = source_id if isinstance(source_id, str) else ""
        mapping_ids = (
            self.sources._mapping_ids_for_source(source_id)
            if source_id in self.context.service.sources
            else []
        )
        selected = current if isinstance(current, str) else ""
        if selected not in mapping_ids:
            selected = mapping_ids[0] if len(mapping_ids) == 1 else ""
        blocked = self._profile_mapping.blockSignals(True)
        try:
            self._profile_mapping.clear()
            self._profile_mapping.addItem("Выберите сопоставление 1С", "")
            for mapping_id in mapping_ids:
                self._profile_mapping.addItem(
                    self.sources._mapping_title(mapping_id), mapping_id
                )
            index = self._profile_mapping.findData(selected)
            self._profile_mapping.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self._profile_mapping.blockSignals(blocked)

    def _populate_profile_mapping_preview(
        self, source_id: object, mapping_id: object
    ) -> None:
        mapping = (
            self.context.service.mappings.get(mapping_id)
            if isinstance(mapping_id, str)
            else None
        )
        if not (
            isinstance(source_id, str)
            and isinstance(mapping, Mapping)
            and mapping.get("source") == source_id
        ):
            self._profile_price_policies.show_units(False)
            self._profile_price_policies.show_sku(False)
            return
        try:
            resolved = resolve_profile(
                {"source": source_id, "mapping": mapping_id},
                self.context.service.mappings,
            )
        except ValueError:
            resolved = {}
        prices = resolved.get("prices")
        if not isinstance(prices, Mapping):
            prices = {}
        self._profile_price_policies.show_units(prices.get("entity") == UNF_PRICES)
        self._profile_price_policies.show_sku(
            resolved.get("code_source") == "unf_sku"
            and not resolved.get("exchange_rule"),
            exchange_rule=bool(resolved.get("exchange_rule")),
        )

    def _profile_source_changed(self) -> None:
        self.context.mark_form_edited("profile")
        source_id = self._profile_source.currentData()
        self._fill_profile_mappings(source_id, "")
        self._populate_profile_mapping_preview(
            source_id, self._profile_mapping.currentData()
        )
        self.context.update_actions_enabled()

    def _profile_mapping_changed(self) -> None:
        self.context.mark_form_edited("profile")
        self._populate_profile_mapping_preview(
            self._profile_source.currentData(),
            self._profile_mapping.currentData(),
        )
        self.context.update_actions_enabled()

    def _open_profile_form(self, key: str | None) -> None:
        if not self._profile_form.isHidden():
            if key == self._editing_profile:
                target = (
                    self._profile_id if key is None else self._profile_edits["filter"]
                )
                target.setFocus()
            else:
                self.context.set_error(
                    self._profile_error,
                    "Сначала сохраните или закройте текущую форму.",
                )
            return
        if self.context.form_open():
            self.context.set_error(
                self._profile_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        display: dict[str, object] = {}
        try:
            if key is not None:
                business = dict(
                    section(self.context.service.profiles.get(key, {}), "Профиль")
                )
                resolved = resolve_profile(business, self.context.service.mappings)
                display = dict(resolved)
                prices = display.get("prices")
                if isinstance(prices, dict):
                    display.update(
                        {f"prices_{name}": value for name, value in prices.items()}
                    )
            self._profile_price_policies.load(display)
        except ValueError as error:
            self.context.set_error(self._profile_error, str(error))
            return
        self._editing_profile = key
        is_new = key is None
        self._profile_id_label.setVisible(is_new)
        self._profile_id.setVisible(is_new)
        self._profile_id.clear()
        current_source = (
            self.sources._profile_source_key(key)
            if key is not None
            else (
                next(iter(self.context.service.sources))
                if len(self.context.service.sources) == 1
                else ""
            )
        )
        blocked = self._profile_source.blockSignals(True)
        try:
            self._profile_source.clear()
            self._profile_source.addItem("Выберите источник 1С", "")
            for source_id in self.context.service.sources:
                self._profile_source.addItem(
                    self.sources._source_summary(source_id), source_id
                )
            index = self._profile_source.findData(current_source)
            self._profile_source.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self._profile_source.blockSignals(blocked)
        current_mapping = (
            self.sources._profile_mapping_key(key) if key is not None else ""
        )
        self._fill_profile_mappings(self._profile_source.currentData(), current_mapping)
        self._profile_source.setEnabled(is_new)
        self._profile_mapping.setEnabled(is_new)
        self._profile_source_hint.setVisible(not is_new)
        for field, edit in self._profile_edits.items():
            blocked = edit.blockSignals(True)
            edit.setText(str(display.get(field, "")))
            edit.blockSignals(blocked)
        self._populate_profile_mapping_preview(
            self._profile_source.currentData(),
            self._profile_mapping.currentData(),
        )
        self.context.edited_forms.discard("profile")
        self.context.set_error(self._profile_error, "")
        self._profile_form.show()
        self.context.update_actions_enabled()
        target = self._profile_id if is_new else self._profile_edits["filter"]
        target.setFocus()

    def _cancel_profile(self) -> None:
        self._profile_form.hide()
        self._editing_profile = None
        self.context.edited_forms.discard("profile")
        self.context.set_error(self._profile_error, "")
        self.context.update_actions_enabled()

    def _save_profile(self) -> None:
        key = self._editing_profile
        raw = {field: edit.text() for field, edit in self._profile_edits.items()}
        try:
            name = key or self._new_id(
                self._profile_id.text(), self.context.service.profiles
            )
            if key is not None:
                source_id = self.sources._profile_source_key(key)
                mapping_id = self.sources._profile_mapping_key(key)
                candidate = deepcopy(
                    dict(
                        section(
                            self.context.service.profiles.get(name, {}), "Ассортимент"
                        )
                    )
                )
                old_profile: dict[str, object] = deepcopy(candidate)
            else:
                source_id = self._profile_source.currentData()
                mapping_id = self._profile_mapping.currentData()
                candidate = {"source": source_id}
                old_profile = {}
            if (
                not isinstance(source_id, str)
                or source_id not in self.context.service.sources
            ):
                raise ValueError("Выберите источник 1С для ассортимента.")
            mapping = (
                self.context.service.mappings.get(mapping_id)
                if isinstance(mapping_id, str)
                else None
            )
            if not isinstance(mapping, Mapping):
                raise ValueError("Выберите сопоставление полей 1С для ассортимента.")
            if mapping.get("source") != source_id:
                raise ValueError(
                    "Сопоставление полей 1С относится к другому источнику. "
                    "Выберите сопоставление выбранного источника."
                )
            draft = ProfileDraft.from_table(candidate)
            draft.source = source_id
            draft.mapping = mapping_id
            draft.filter = raw.get("filter", "").strip() or UNSET
            draft.long_names = raw.get("long_names", "").strip() or UNSET
            prices = dict(draft.prices) if isinstance(draft.prices, dict) else {}
            price_filter = raw.get("prices_filter", "").strip()
            if price_filter:
                prices["filter"] = price_filter
            else:
                prices.pop("filter", None)
            draft.prices = prices or UNSET
            candidate = draft.to_table()
            old_resolved = (
                resolve_profile(old_profile, self.context.service.mappings)
                if old_profile
                else {}
            )
            new_resolved = resolve_profile(candidate, self.context.service.mappings)
            old_prices = old_resolved.get("prices")
            new_prices = new_resolved.get("prices")
            old_filter = (
                old_prices.get("filter") if isinstance(old_prices, Mapping) else None
            )
            new_filter = (
                new_prices.get("filter") if isinstance(new_prices, Mapping) else None
            )
            if old_filter != new_filter:
                candidate.pop("price_kind_title", None)
                new_resolved.pop("price_kind_title", None)
            resolved = new_resolved
            self._profile_price_policies.save_to(resolved)
            candidate = bind_profile(resolved, mapping_id)
            resolve_profile(candidate, self.context.service.mappings)
            self.context.persist(
                profiles={**self.context.service.profiles, name: candidate}
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._profile_error, describe_error(error))
            return
        self._profile_form.hide()
        self._editing_profile = None
        self.context.edited_forms.discard("profile")
        self.context.set_error(self._profile_error, "")
        self.context.saved("Ассортимент сохранён.")
        self._select_key(self._profile_list, name)

    def _open_selected_profile_source(self) -> None:
        if not self._profile_open_source.isEnabled():
            return
        key = self._selected_key(self._profile_list)
        if key is None or key not in self.context.service.profiles:
            return
        self.sources._open_mapping_in_source(
            self.sources._profile_source_key(key),
            self.sources._profile_mapping_key(key),
        )

    def _open_form_profile_source(self) -> None:
        if self._profile_form.isHidden():
            return
        self.sources._open_mapping_in_source(
            self._profile_source.currentData(),
            self._profile_mapping.currentData(),
            error_label=self._profile_error,
        )

    def _open_wizard_source(self) -> None:
        if self._wizard.isHidden():
            return
        self.sources._open_mapping_in_source(self._wizard_source, self._wizard_mapping)

    def _edit_profile(self) -> None:
        key = self._selected_key(self._profile_list)
        if key is not None:
            self._start_wizard(key)

    def _change_profile_source(self) -> None:
        if not self._profile_source_change.isEnabled():
            return
        key = self._selected_key(self._profile_list)
        if key is None:
            return
        current = self.sources._profile_source_key(key)
        current_mapping = self.sources._profile_mapping_key(key)
        chosen = self._choose_source("Сменить источник 1С", current)
        if chosen is None:
            return
        if chosen not in self.context.service.sources:
            return
        mapping_ids = self.sources._mapping_ids_for_source(chosen)
        if not mapping_ids:
            self.context.status.setText(
                f"Для источника «{self.sources._source_title(chosen)}» сначала создайте "
                "сопоставление полей 1С."
            )
            return
        mapping_id = self._choose_mapping(
            chosen,
            "Сопоставление полей 1С для ассортимента",
            current_mapping if chosen == current else None,
        )
        if mapping_id is None:
            return
        if chosen == current and mapping_id == current_mapping:
            return
        self._start_wizard(key, source_id=chosen, mapping_id=mapping_id, retarget=True)

    def _copy_profile(self) -> None:
        key = self._selected_key(self._profile_list)
        if not self._profile_copy.isEnabled() or key is None:
            return
        try:
            profile = deepcopy(section(self.context.service.profiles[key], key))
            base = f"{self.context.profile_title(key)} — копия"
            used = {
                self.context.profile_title(name).casefold()
                for name in self.context.service.profiles
            }
            title = base
            suffix = 2
            while title.casefold() in used:
                title = f"{base} {suffix}"
                suffix += 1
            name = f"assortment_{uuid4().hex}"
            self.context.persist(
                profiles={
                    **self.context.service.profiles,
                    name: {**profile, "title": title},
                }
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._profile_error, describe_error(error))
            return
        self.context.set_error(self._profile_error, "")
        self.context.saved(
            "Копия сохранена. Проверьте её товары перед назначением на весы."
        )
        self._select_key(self._profile_list, name)

    def _edit_profile_fields(self) -> None:
        key = self._selected_key(self._profile_list)
        if key is not None:
            self._open_profile_form(key)

    def _remove_profile(self) -> None:
        if self.context.form_open():
            self.context.set_error(
                self._profile_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_key(self._profile_list)
        if key is None:
            return
        assigned = False
        for entry in self.context.service.scales.values():
            scale = entry if isinstance(entry, dict) else {}
            if scale.get("profile") == key:
                assigned = True
                break
        if assigned:
            self.context.set_error(
                self._profile_error, "Этот ассортимент назначен весам."
            )
            return
        if not self.context.confirm_removal(
            f"Удалить ассортимент «{self.context.profile_title(key)}» ({key}) из программы?"
        ):
            return
        try:
            self.context.persist(
                profiles={
                    name: profile
                    for name, profile in self.context.service.profiles.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._profile_error, describe_error(error))
            return
        if self._editing_profile == key:
            self._profile_form.hide()
            self._editing_profile = None
            self.context.edited_forms.discard("profile")
        self.context.set_error(self._profile_error, "")
        self.context.saved("Ассортимент удалён из программы.")

    def _choose_source(self, title: str, current: str | None) -> str | None:
        """Явный выбор источника. При нескольких источниках нет угадывания."""
        if not self.context.service.sources:
            return None
        if len(self.context.service.sources) == 1:
            return next(iter(self.context.service.sources))
        dialog = Step(self.context.dialog_parent, title)
        dialog.setObjectName("sourceChoiceDialog")
        layout = dialog.body
        hint = QLabel(
            "Выберите источник 1С. Поля, товары и цены будут прочитаны именно из него."
        )
        hint.setWordWrap(True)
        hint.setObjectName("subtitle")
        layout.addWidget(hint)
        form = self._form()
        combo = QComboBox()
        self._describe_combo(combo, "Источник 1С")
        combo.setObjectName("sourceChoice")
        combo.addItem("Выберите источник 1С", "")
        for source_id in self.context.service.sources:
            combo.addItem(self.sources._source_summary(source_id), source_id)
        index = combo.findData(current) if current is not None else -1
        if index < 0 and len(self.context.service.sources) == 1:
            index = 1
        combo.setCurrentIndex(max(0, index))
        form.addRow("Источник 1С", combo)
        layout.addLayout(form)
        error = self._error_label()
        layout.addWidget(error)

        def submit() -> None:
            chosen = combo.currentData()
            if (
                not isinstance(chosen, str)
                or chosen not in self.context.service.sources
            ):
                self.context.set_error(error, "Выберите источник 1С.")
                return
            dialog.accept()

        layout.addWidget(self._form_buttons("Продолжить", submit, dialog.reject))
        accepted = dialog.run(combo)
        chosen = combo.currentData() if accepted else None
        dialog.deleteLater()
        return chosen if isinstance(chosen, str) else None

    def _choose_mapping(
        self, source_id: str, title: str, current: str | None = None
    ) -> str | None:
        ids = self.sources._mapping_ids_for_source(source_id)
        if not ids:
            return None
        if len(ids) == 1:
            return ids[0]
        labels = [self.sources._mapping_title(key) for key in ids]
        if len(set(labels)) != len(labels):
            labels = [f"{self.sources._mapping_title(key)} ({key})" for key in ids]
        index = ids.index(current) if current in ids else 0
        step = Step(self.context.dialog_parent, title)
        combo = QComboBox()
        self._describe_combo(combo, "Сопоставление полей 1С")
        for caption, key in zip(labels, ids, strict=True):
            combo.addItem(caption, key)
        combo.setCurrentIndex(index)
        step.body.addWidget(QLabel("Сопоставление полей 1С"))
        step.body.addWidget(combo)
        step.body.addStretch()
        step.body.addWidget(self._form_buttons("Продолжить", step.accept, step.reject))
        try:
            return combo.currentData() if step.run(combo) else None
        finally:
            step.deleteLater()

    def _start_wizard(
        self,
        key: str | None = None,
        *,
        source_id: str | None = None,
        mapping_id: str | None = None,
        retarget: bool = False,
    ) -> None:
        if not self.context.service.sources:
            self.open_section("source")
            self.sources._open_source_form(None, new=True)
            self.context.status.setText(
                "Добавьте источник 1С, адрес и учётные данные, затем сохраните."
            )
            return
        existing: dict[str, object] | None = None
        if key is not None:
            try:
                existing = dict(
                    section(self.context.service.profiles[key], "Ассортимент")
                )
            except (KeyError, ValueError) as error:
                self.context.set_error(self._operation_error, describe_error(error))
                return
            if source_id is None:
                source_id = self.sources._profile_source_key(key)
        elif source_id is None:
            source_id = self._choose_source("Источник 1С для нового ассортимента", None)
            if source_id is None:
                return
        if source_id not in self.context.service.sources:
            self.context.set_error(
                self._operation_error,
                "Источник 1С не найден. Выберите другой источник для ассортимента.",
            )
            return
        mapping_ids = self.sources._mapping_ids_for_source(source_id)
        if not mapping_ids:
            message = (
                f"Для источника «{self.sources._source_title(source_id)}» сначала создайте "
                "сопоставление полей 1С."
            )
            if not self._wizard.isHidden():
                self.context.status.setText(message)
                self.context.set_error(self._operation_error, message)
                return
            self.open_section("source")
            self.context.status.setText(message)
            self.sources._open_mapping_form(None, source_id=source_id)
            return
        if mapping_id is not None:
            if mapping_id not in mapping_ids:
                self.context.set_error(
                    self._operation_error,
                    "Сопоставление полей 1С относится к другому источнику.",
                )
                return
        elif key is not None and not retarget:
            mapping_id = self.sources._profile_mapping_key(key)
            if mapping_id not in mapping_ids:
                mapping_id = self._choose_mapping(
                    source_id,
                    "Сопоставление полей 1С для ассортимента",
                    mapping_id,
                )
        else:
            mapping_id = self._choose_mapping(
                source_id,
                "Сопоставление полей 1С для ассортимента",
                self.sources._profile_mapping_key(key) if key is not None else None,
            )
        if mapping_id is None:
            return
        if retarget and key is not None:
            active_source = self.sources._profile_source_key(key)
            active_mapping = self.sources._profile_mapping_key(key)
            if not self._wizard.isHidden() and self._wizard_profile == key:
                active_source = self._wizard_source or active_source
                active_mapping = self._wizard_mapping or active_mapping
            if source_id == active_source and mapping_id == active_mapping:
                return
        try:
            source = load_source(self.context.service.sources[source_id])
            if key is not None and not retarget:
                flat = resolve_profile(existing or {}, self.context.service.mappings)
            else:
                flat = resolve_profile(
                    {"source": source_id, "mapping": mapping_id},
                    self.context.service.mappings,
                )
                if flat.get("exchange_rule"):
                    flat["multiple_sku"] = "stop"
                if retarget and existing is not None:
                    old_mapping = (
                        self.context.service.mappings.get(
                            self.sources._profile_mapping_key(key) or ""
                        )
                        if key is not None and existing.get("source") == source_id
                        else None
                    )
                    preferences = retarget_existing(
                        existing, old_mapping, self.context.service.mappings[mapping_id]
                    )
                    old_prices = preferences.pop("prices", None)
                    flat.update(preferences)
                    if isinstance(old_prices, Mapping):
                        existing_prices = flat.get("prices")
                        if isinstance(existing_prices, Mapping):
                            prices = dict(existing_prices)
                            prices.update(old_prices)
                            flat["prices"] = prices
            flat["mapping_title"] = self.sources._mapping_title(mapping_id)
        except ValueError as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        source_title = self.sources._source_title(source_id)
        get_secret = self.context.snapshot_secrets()
        notice = (
            "Источник или сопоставление полей изменены. Проверьте поля, товары и "
            "цены заново."
            if retarget
            else ""
        )

        async def read() -> PublishedSchema:
            async with open_source(source, get_secret) as infobase:
                return await discover_schema(infobase)

        self.context.start_read(
            f"Чтение полей источника «{source_title}»…",
            lambda _trace: asyncio.run(read()),
            lambda schema: self._show_wizard(
                schema, key, source_id, flat, notice, mapping_id
            ),
        )

    def _show_wizard(
        self,
        schema: PublishedSchema,
        key: str | None,
        source_id: str,
        existing: dict[str, object] | None = None,
        notice: str = "",
        mapping_id: str = "",
    ) -> None:
        self._wizard_profile = key
        self._wizard_source = source_id
        name = "Весовые товары"
        used_names = {
            self.context.profile_title(profile)
            for profile in self.context.service.profiles
        }
        suffix = 2
        while name in used_names:
            name = f"Весовые товары {suffix}"
            suffix += 1
        can_change_source = (
            len(self.context.service.sources) > 1
            or len(self.sources._mapping_ids_for_source(source_id)) > 1
        )
        if key is not None:
            self._wizard.begin(
                schema,
                self.context.profile_title(key),
                existing=existing,
                source_id=source_id,
                source_title=self.sources._source_title(source_id),
                can_change_source=can_change_source,
                fixed_mapping=True,
            )
        else:
            self._wizard.begin(
                schema,
                name,
                existing=existing,
                source_id=source_id,
                source_title=self.sources._source_title(source_id),
                can_change_source=can_change_source,
                fixed_mapping=True,
            )
        self._wizard_mapping = mapping_id
        self._profile_standard.hide()
        self._wizard.show()
        self.open_section("profiles")
        self.scroll().verticalScrollBar().setValue(0)
        self.context.status.setText(notice)
        self.context.update_actions_enabled()

    def _change_wizard_source(self) -> None:
        if self._wizard.isHidden():
            return
        current_source = self._wizard_source
        current_mapping = self._wizard_mapping
        chosen = self._choose_source("Источник 1С ассортимента", current_source)
        if chosen is None or chosen not in self.context.service.sources:
            return
        if not self.sources._mapping_ids_for_source(chosen):
            message = (
                f"Для источника «{self.sources._source_title(chosen)}» сначала создайте "
                "сопоставление полей 1С."
            )
            self.context.status.setText(message)
            self.context.set_error(self._operation_error, message)
            return
        mapping_id = self._choose_mapping(
            chosen,
            "Сопоставление полей 1С для ассортимента",
            current_mapping if chosen == current_source else None,
        )
        if mapping_id is None:
            return
        if chosen == current_source and mapping_id == current_mapping:
            return
        self._start_wizard(
            self._wizard_profile,
            source_id=chosen,
            mapping_id=mapping_id,
            retarget=True,
        )

    def _read_product_choices(self) -> None:
        self.context.set_error(self._operation_error, "")
        source_id = self._wizard_source
        mapping_id = self._wizard_mapping
        try:
            entity, name, odata_filter = self._wizard.product_query()
            group_ids, include_subgroups = self._wizard.product_groups.selection()
            if source_id is None or source_id not in self.context.service.sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self.context.service.sources[source_id])
        except ValueError as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        source_title = self.sources._source_title(source_id)
        get_secret = self.context.snapshot_secrets()

        def loaded(rows: list[tuple[str, str]]) -> None:
            if (self._wizard_source, self._wizard_mapping) != (source_id, mapping_id):
                return
            try:
                if self._wizard.product_query() != (entity, name, odata_filter):
                    return
                if self._wizard.product_groups.selection() != (
                    group_ids,
                    include_subgroups,
                ):
                    return
            except ValueError:
                return
            self._wizard.show_products(rows)
            self.context.status.setText(
                f"«{source_title}»: доступно товаров для выбора — {len(rows)}."
            )

        self.context.start_read(
            f"Чтение списка товаров из «{source_title}»…",
            lambda trace: asyncio.run(
                list_products(
                    source,
                    entity,
                    name,
                    odata_filter,
                    get_secret,
                    group_ids=group_ids,
                    include_subgroups=include_subgroups,
                    trace=trace,
                )
            ),
            loaded,
        )

    def _read_product_groups(self) -> None:
        self.context.set_error(self._operation_error, "")
        source_id = self._wizard_source
        mapping_id = self._wizard_mapping
        try:
            entity, name = self._wizard.product_catalog()
            if source_id is None or source_id not in self.context.service.sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self.context.service.sources[source_id])
        except ValueError as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        source_title = self.sources._source_title(source_id)
        get_secret = self.context.snapshot_secrets()

        def loaded(rows: list[tuple[str, str]]) -> None:
            if (self._wizard_source, self._wizard_mapping) != (source_id, mapping_id):
                return
            try:
                if self._wizard.product_catalog() != (entity, name):
                    return
            except ValueError:
                return
            self._wizard.product_groups.show_groups(rows)
            self.context.status.setText(
                f"«{source_title}»: загружено групп — {len(rows)}."
            )

        self.context.start_read(
            f"Чтение групп номенклатуры из «{source_title}»…",
            lambda trace: asyncio.run(
                list_product_groups(source, entity, name, get_secret, trace=trace)
            ),
            loaded,
        )

    def _review_wizard(self) -> None:
        self._wizard.invalidate()
        try:
            draft = self._wizard.proposal()
            if not draft[0].strip():
                raise ValueError("Введите название ассортимента.")
            source_id = draft[1].get("source")
            if (
                not isinstance(source_id, str)
                or source_id not in self.context.service.sources
            ):
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self.context.service.sources[source_id])
            profile = self._current_wizard_profile(draft[1])
        except ValueError as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        get_secret = self.context.snapshot_secrets()
        source_title = self.sources._source_title(source_id)
        self.context.start_read(
            f"Проверка ассортимента из «{source_title}»…",
            lambda trace: asyncio.run(
                preview_catalog(source, profile, get_secret, trace=trace)
            ),
            lambda products: self._show_wizard_review(draft, products, source_id),
        )

    def _current_wizard_profile(self, proposal: Mapping[str, object]) -> Profile:
        profile = load_profile(proposal)
        if not profile.mapping_id or profile.mapping_id != self._wizard_mapping:
            raise ValueError("Выберите сопоставление полей 1С для ассортимента.")
        binding = bind_profile(proposal, profile.mapping_id)
        current = load_profile(resolve_profile(binding, self.context.service.mappings))
        if current != profile:
            self._wizard.invalidate()
            raise ValueError(
                "Сопоставление полей изменилось. Откройте мастер заново, "
                "чтобы проверить ассортимент с актуальными полями."
            )
        return current

    def _show_wizard_review(
        self, draft: DraftProfile, catalog: CatalogResult, source_id: str
    ) -> None:
        if self._wizard_source != source_id:
            return
        try:
            current = self._wizard.proposal()
        except ValueError:
            current = None
        if current != draft:
            self.context.set_error(
                self._operation_error,
                "Настройки ассортимента изменились во время проверки. "
                "Проверьте ассортимент заново.",
            )
            return
        self._wizard.show_review(draft, catalog)
        self.context.status.clear()
        QTimer.singleShot(0, self._scroll_to_review)

    def _scroll_to_review(self) -> None:
        if self._wizard.reviewed is not None:
            self.scroll().ensureWidgetVisible(self._wizard.agreed, 0, 12)

    def _confirm_wizard(self) -> None:
        reviewed = self._wizard.reviewed
        if reviewed is None or not self._wizard.agreed.isChecked():
            return
        title, profile = reviewed
        key = self._wizard_profile or f"assortment_{uuid4().hex}"
        try:
            source_id = profile.get("source")
            if (
                not isinstance(source_id, str)
                or source_id not in self.context.service.sources
            ):
                raise ValueError("Выберите источник 1С для ассортимента.")
            mapping_id = self._wizard_mapping
            mapping = (
                self.context.service.mappings.get(mapping_id)
                if isinstance(mapping_id, str)
                else None
            )
            if not isinstance(mapping_id, str) or not isinstance(mapping, Mapping):
                raise ValueError("Выберите сопоставление полей 1С для ассортимента.")
            if mapping.get("source") != source_id:
                raise ValueError(
                    "Сопоставление полей 1С относится к другому источнику."
                )
            if profile.get("mapping") != mapping_id:
                raise ValueError(
                    "Сопоставление полей изменилось. Проверьте ассортимент заново."
                )
            self._current_wizard_profile(profile)
            if any(
                key != other
                and self.context.profile_title(other).casefold()
                == title.strip().casefold()
                for other in self.context.service.profiles
            ):
                raise ValueError("Ассортимент с таким названием уже есть.")
            draft = ProfileDraft.from_table(bind_profile(profile, mapping_id))
            draft.source = source_id
            draft.title = title.strip()
            candidate = draft.to_table()
            candidate.pop("mapping_title", None)
            self.context.persist(
                profiles={**self.context.service.profiles, key: candidate}
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        self._cancel_wizard()
        self.context.service.checked_profiles.add(key)
        self.context.record_check("profile", key, ScaleMapCheckStatus.PASSED)
        self.context.saved(
            f"Ассортимент сохранён для источника «{self.sources._source_title(source_id)}». "
            "Его можно назначить на вкладке «Весы»."
        )
        self._select_key(self._profile_list, key)

    def _request_cancel_wizard(self) -> None:
        if self._wizard.has_changes:
            if not question(
                self.context.dialog_parent,
                "Закрыть мастер",
                "Отменить несохранённые изменения ассортимента?",
                "Отменить изменения",
                danger=True,
            ):
                return
        self._cancel_wizard()

    def _cancel_wizard(self) -> None:
        self._wizard.invalidate()
        self._wizard.hide()
        self._wizard_profile = None
        self._wizard_source = None
        self._wizard_mapping = None
        self._profile_standard.show()
        self.context.set_error(self._operation_error, "")
        self.context.status.clear()
        self.context.update_actions_enabled()

    def _read_preview(self) -> None:
        self.context.set_error(self._operation_error, "")
        key = self._selected_key(self._profile_list)
        if key is None or key not in self.context.service.profiles:
            self.context.set_error(self._operation_error, "Выберите профиль товаров.")
            return
        source_id = self.sources._profile_source_key(key)
        try:
            if source_id not in self.context.service.sources:
                raise ValueError(
                    f"У ассортимента «{self.context.profile_title(key)}» не найден "
                    f"источник 1С «{source_id}»."
                )
            source = load_source(self.context.service.sources[source_id])
            raw_profile = section(self.context.service.profiles[key], key)
            profile = load_profile(
                resolve_profile(raw_profile, self.context.service.mappings)
            )
        except ValueError as error:
            self.context.set_error(self._operation_error, describe_error(error))
            return
        source_title = self.sources._source_title(source_id)
        get_secret = self.context.snapshot_secrets()

        def show(catalog: CatalogResult) -> None:
            if self.sources._profile_source_key(key) != source_id:
                return
            if catalog.products:
                self.context.service.checked_profiles.add(key)
                self.context.record_check("profile", key, ScaleMapCheckStatus.PASSED)
            else:
                self.context.record_check(
                    "profile",
                    key,
                    ScaleMapCheckStatus.FAILED,
                    "Товары не найдены",
                )
            self.context.update_setup_route()
            self._show_preview(catalog)

        def failed() -> None:
            if self.sources._profile_source_key(key) != source_id:
                return
            self.context.service.checked_profiles.discard(key)
            self.context.record_check(
                "profile",
                key,
                ScaleMapCheckStatus.FAILED,
                self._operation_error.text() or "Проверка не пройдена",
            )
            self.context.update_setup_route()

        self.context.service.checked_profiles.discard(key)
        self.context.record_check("profile", key, ScaleMapCheckStatus.PENDING)
        self.context.update_setup_route()
        self.context.start_read(
            f"Чтение товаров из «{source_title}»…",
            lambda trace: asyncio.run(
                preview_catalog(source, profile, get_secret, trace=trace)
            ),
            show,
            on_failure=failed,
        )

    def _show_preview(self, catalog: CatalogResult) -> None:
        self._preview_box.show_catalog(catalog)
        self._preview_box.show()
        self.context.status.clear()

    def reset(self) -> None:
        self._wizard.invalidate()
        self._wizard.hide()
        self._wizard_profile = None
        self._wizard_source = None
        self._wizard_mapping = None
        self._profile_standard.show()
        self._profile_form.hide()
        self._editing_profile = None
        self.context.set_error(self._profile_error, "")
        self._preview_box.hide()

    def update_actions(self, enabled: bool, editable: bool) -> None:
        has_source = bool(self.context.service.sources)
        profile_key = self._selected_key(self._profile_list)
        has_profile = profile_key is not None
        profile_source_ready = has_profile and self.sources._profile_source_available(
            profile_key or ""
        )
        profile_source_id = (
            self.sources._profile_source_key(profile_key)
            if profile_key is not None
            else ""
        )
        can_rebind = has_profile and (
            len(self.context.service.sources) > 1
            or len(self.sources._mapping_ids_for_source(profile_source_id)) > 1
        )
        self._preview_button.setEnabled(enabled and profile_source_ready)
        self._profile_wizard_button.setEnabled(enabled and has_source)
        self._profile_wizard_button.setToolTip(
            "" if has_source else "Сначала сохраните источник 1С."
        )
        self._profile_edit_button.setEnabled(enabled and profile_source_ready)
        profile_source_exists = (
            has_profile and profile_source_id in self.context.service.sources
        )
        self._profile_open_source.setEnabled(enabled and profile_source_exists)
        self._profile_open_source.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "выбранного ассортимента."
            if profile_source_exists
            else "Источник 1С выбранного ассортимента не найден."
        )
        manual_source = self._profile_source.currentData()
        manual_source_ready = (
            not self._profile_form.isHidden()
            and editable
            and isinstance(manual_source, str)
            and manual_source in self.context.service.sources
        )
        self._profile_open_source_form.setEnabled(manual_source_ready)
        self._profile_open_source_form.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "этого ассортимента."
            if manual_source_ready
            else "Выберите существующий источник 1С в форме ассортимента."
        )
        self._profile_source_change.setEnabled(enabled and can_rebind)
        self._profile_source_change.setToolTip(
            "Перепривязать ассортимент к другому источнику или сопоставлению полей."
            if can_rebind
            else "Добавьте второй источник или второе сопоставление полей, "
            "чтобы сменить привязку."
        )
        self._profile_copy.setEnabled(enabled and has_profile)
        browsing = self._profile_form.isHidden()
        self._connect_source.setVisible(browsing and not has_source)
        self._connect_source.setEnabled(enabled)
        self._profile_list.setVisible(browsing and bool(self.context.service.profiles))
        self._profile_wizard_button.setVisible(browsing and has_source)
        self._profile_edit_button.setVisible(browsing and has_profile)
        self._preview_button.setVisible(browsing and has_profile)
        self._more.setVisible(browsing and (has_source or has_profile))
        self._more.setEnabled(enabled)
        if not browsing:
            self._more.setChecked(False)
        for button in self._selected_actions:
            button.setVisible(has_profile)

    def refresh(self) -> None:
        has_source = bool(self.context.service.sources)
        self._profile_hint.setText(
            "Сначала добавьте источник 1С на вкладке «1С»."
            if not has_source
            else "Создайте первый ассортимент, чтобы назначить его весам."
            if not self.context.service.profiles
            else "Выберите ассортимент, чтобы посмотреть товары или изменить отбор."
        )
        profile_key = self._selected_key(self._profile_list)
        self._profile_list.clear()
        for key in self.context.service.profiles:
            source_id = self.sources._profile_source_key(key)
            source_note = (
                self.sources._source_title(source_id)
                if source_id in self.context.service.sources
                else "источник не найден"
            )
            item = QListWidgetItem(f"{self.context.profile_title(key)} · {source_note}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setToolTip(f"Источник 1С: {source_note}")
            self._profile_list.addItem(item)

        if profile_key is not None:
            self._select_key(self._profile_list, profile_key)
