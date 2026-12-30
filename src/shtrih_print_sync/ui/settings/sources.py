"""Настройки источника, профилей и весов внутри главного окна."""

import asyncio
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...application.drafts import UNSET, SourceDraft
from ...domain.schema import PublishedSchema
from ...domain.settings import (
    DEFAULT_SOURCE_ID,
    DEFAULT_SOURCE_TIMEZONE,
    source_timezone,
)
from ...domain.validation import section
from ...infrastructure.jobs import describe_error
from ...infrastructure.mapping_sample import sample_mapping
from ...infrastructure.odata.client import entity_metadata, open_source
from ...infrastructure.odata.discovery import discover_schema
from ...infrastructure.storage.decoding import load_source
from ..editors.mapping_editor import MappingEditorDialog
from ..widgets.icons import icon_button
from ..widgets.step import question
from .forms import FormTools, PanelContext
from .settings_map import ScaleMapCheckStatus


class Sources(FormTools):
    def __init__(
        self,
        *,
        context: PanelContext,
        operation_error: QLabel,
        is_running: Callable[[], bool],
        open_section: Callable[[str], None],
    ) -> None:
        self.context = context
        self._source_form_checked = False
        self._editing_source: str | None = None
        self._source_form_pending: dict[str, str] | None = None
        self._mapping_dialog: MappingEditorDialog | None = None
        self._editing_mapping: str | None = None
        self._mapping_source: str | None = None
        self._mapping_draft_proposal: dict[str, object] | None = None
        self._mapping_draft_check: tuple[ScaleMapCheckStatus, str, str] | None = None
        self.operation_error = operation_error
        self.is_running = is_running
        self.open_section = open_section

    def _build_source_panel(self) -> QFrame:
        panel, layout = self._panel("Подключение к 1С")
        hint = QLabel()
        self._source_hint = hint
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self._source_label = QLabel()
        self._source_label.setTextFormat(Qt.TextFormat.PlainText)
        self._source_label.setWordWrap(True)
        row.addWidget(self._source_label, 1)
        self._source_button = icon_button("Подключить 1С…", "source", "primaryButton")
        self._source_button.setObjectName("sourceEditButton")
        self._source_button.clicked.connect(self._edit_source)
        row.addWidget(self._source_button)
        layout.addLayout(row)

        source_row = QHBoxLayout()
        self._source_list = QListWidget()
        self._source_list.setAccessibleName("Подключения к 1С")
        self._source_list.setObjectName("sourceList")
        self._source_list.setMinimumHeight(96)
        self._source_list.itemSelectionChanged.connect(self._source_selected)
        source_row.addWidget(self._source_list, 1)
        source_actions = QVBoxLayout()
        self._source_add = icon_button("Добавить источник…", "add", "secondaryButton")
        self._source_add.setObjectName("sourceAddButton")
        self._source_add.clicked.connect(lambda: self._open_source_form(None, new=True))
        source_actions.addWidget(self._source_add)
        self._source_delete = icon_button("Удалить источник…", "remove", "dangerButton")
        self._source_delete.setObjectName("sourceDeleteButton")
        self._source_delete.clicked.connect(self._remove_source)
        source_actions.addWidget(self._source_delete)
        source_actions.addStretch(1)
        source_row.addLayout(source_actions)
        layout.addLayout(source_row)

        self._connection_result = QLabel("Подключение ещё не проверялось.")
        self._connection_result.setWordWrap(True)
        self._connection_result.setObjectName("subtitle")
        layout.addWidget(self._connection_result)

        self._mapping_hint = QLabel(
            "Сопоставления полей 1С принадлежат выбранному источнику и повторно "
            "используются в ассортименте."
        )
        self._mapping_hint.setObjectName("subtitle")
        self._mapping_hint.setWordWrap(True)
        layout.addWidget(self._mapping_hint)
        mapping_row = QHBoxLayout()
        self._mapping_list = QListWidget()
        self._mapping_list.setAccessibleName("Сопоставления полей выбранной базы 1С")
        self._mapping_list.setObjectName("mappingList")
        self._mapping_list.setMinimumHeight(90)
        self._mapping_list.itemSelectionChanged.connect(self._mapping_selected)
        mapping_row.addWidget(self._mapping_list, 1)
        mapping_actions = QVBoxLayout()
        self._mapping_add = icon_button(
            "Создать сопоставление…", "add", "secondaryButton"
        )
        self._mapping_add.setObjectName("mappingAddButton")
        self._mapping_add.clicked.connect(
            lambda: self._open_mapping_form(None, source_id=self._selected_source_id())
        )
        mapping_actions.addWidget(self._mapping_add)
        self._mapping_edit = icon_button("Изменить сопоставление…", "edit")
        self._mapping_edit.setObjectName("mappingEditButton")
        self._mapping_edit.clicked.connect(self._edit_mapping)
        mapping_actions.addWidget(self._mapping_edit)
        self._mapping_delete = icon_button(
            "Удалить сопоставление…", "remove", "dangerButton"
        )
        self._mapping_delete.setObjectName("mappingDeleteButton")
        self._mapping_delete.clicked.connect(self._remove_mapping)
        mapping_actions.addWidget(self._mapping_delete)
        mapping_actions.addStretch(1)
        mapping_row.addLayout(mapping_actions)
        layout.addLayout(mapping_row)
        self._mapping_error = self._error_label()
        layout.addWidget(self._mapping_error)

        self._source_form = QWidget()
        form = self._form(self._source_form)
        self._source_title_edit = QLineEdit()
        self._source_title_edit.setObjectName("sourceTitle")
        self._source_title_edit.setPlaceholderText("Например, «Основная 1С»")
        self._source_id_view = QLabel()
        self._source_id_view.setObjectName("sourceId")
        self._source_id_view.setTextFormat(Qt.TextFormat.PlainText)
        self._source_id_view.setWordWrap(True)
        self._source_url = QLineEdit()
        self._source_user = QLineEdit()
        self._source_password = QLineEdit()
        self._source_timezone = QLineEdit()
        self._source_timezone.setPlaceholderText(
            f"По умолчанию: {DEFAULT_SOURCE_TIMEZONE}"
        )
        self._source_timezone.setToolTip(
            "Часовой пояс публикации 1С для дат цен без смещения. "
            f"Если поле пустое, используется {DEFAULT_SOURCE_TIMEZONE}."
        )
        self._source_password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (
            self._source_title_edit,
            self._source_url,
            self._source_user,
            self._source_password,
            self._source_timezone,
        ):
            field.textChanged.connect(self._source_edited)
        form.addRow("Название источника", self._source_title_edit)
        form.addRow("HTTPS-адрес публикации 1С", self._source_url)
        form.addRow("Логин (пусто — оставить прежний)", self._source_user)
        form.addRow("Пароль (пусто — оставить прежний)", self._source_password)
        form.addRow("Часовой пояс 1С", self._source_timezone)
        zone_hint = QLabel(self._source_timezone.toolTip())
        zone_hint.setObjectName("subtitle")
        zone_hint.setWordWrap(True)
        form.addRow(zone_hint)
        self._show_identifier = icon_button("Дополнительно", "settings")
        self._show_identifier.setCheckable(True)
        form.addRow(self._show_identifier)
        form.addRow("Идентификатор источника", self._source_id_view)
        form.setRowVisible(self._source_id_view, False)
        self._show_identifier.toggled.connect(
            lambda visible: form.setRowVisible(self._source_id_view, visible)
        )
        form.addRow(
            self._form_buttons(
                "Сохранить подключение", self._save_source, self._cancel_source
            )
        )
        self._source_error = self._error_label()
        layout.addWidget(self._source_form)
        layout.addWidget(self._source_error)
        self._source_form.hide()

        self._source_check = icon_button("Проверить подключение", "diagnostics")
        self._source_check.clicked.connect(self._check_source)
        layout.addWidget(self._source_check)

        advanced_button = icon_button("Расширенные настройки", "settings")
        self._advanced_button = advanced_button
        advanced_button.setCheckable(True)
        layout.addWidget(advanced_button)
        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced.hide()
        advanced_button.toggled.connect(advanced.setVisible)
        layout.addWidget(advanced)
        self._metadata_hint = QLabel(
            "Метаданные читаются только у выбранного источника 1С."
        )
        self._metadata_hint.setObjectName("subtitle")
        self._metadata_hint.setWordWrap(True)
        advanced_layout.addWidget(self._metadata_hint)
        metadata = QHBoxLayout()
        self._metadata_entity = QLineEdit()
        self._metadata_entity.setPlaceholderText("Имя набора; пусто — список наборов")
        self._metadata_button = icon_button(
            "Посмотреть метаданные", "view", "secondaryButton"
        )
        self._metadata_button.clicked.connect(self._read_metadata)
        metadata.addWidget(self._metadata_entity, 1)
        metadata.addWidget(self._metadata_button)
        advanced_layout.addLayout(metadata)

        self._metadata_box = QPlainTextEdit()
        self._metadata_box.setReadOnly(True)
        self._metadata_box.setMaximumHeight(180)
        self._metadata_box.hide()
        advanced_layout.addWidget(self._metadata_box)
        return panel

    def show_actions(self, has_source: bool, selected: bool, mapping: bool):
        browsing = self._source_form.isHidden()
        self._source_hint.setText(
            "Выберите базу для проверки связи и настройки полей. Привязка ассортимента при этом не меняется."
            if has_source
            else "Укажите адрес публикации 1С и данные для входа. Затем проверьте подключение."
        )
        self._source_button.setVisible(browsing)
        self._source_label.setVisible(browsing and has_source)
        self._source_list.setVisible(browsing and has_source)
        self._source_add.setVisible(browsing and has_source)
        self._source_delete.setVisible(browsing and selected)
        self._connection_result.setVisible(selected or not browsing)
        self._source_check.setVisible(selected or not browsing)
        self._mapping_hint.setVisible(browsing and selected)
        self._mapping_list.setVisible(
            browsing and selected and self._mapping_list.count() > 0
        )
        self._mapping_add.setVisible(browsing and selected)
        self._mapping_edit.setVisible(browsing and mapping)
        self._mapping_delete.setVisible(browsing and mapping)
        self._advanced_button.setVisible(browsing and selected)
        if not browsing or not selected:
            self._advanced_button.setChecked(False)

    def _selected_source_id(self) -> str | None:
        return self._selected_key(self._source_list)

    @staticmethod
    def _source_entry_title(key: str, entry: object) -> str:
        if isinstance(entry, dict):
            title = entry.get("title")
            if isinstance(title, str) and title.strip():
                return title.strip()
        if key == DEFAULT_SOURCE_ID:
            return "Основная 1С"
        if isinstance(entry, dict):
            url = entry.get("url")
            if isinstance(url, str) and url.strip():
                try:
                    path = urlsplit(url.strip()).path.strip("/")
                except ValueError:
                    return key
                publication = path.removesuffix("/odata/standard.odata")
                name = unquote(publication.rsplit("/", 1)[-1]).strip()
                if name:
                    return name
        if key.startswith("source_"):
            return "Источник 1С"
        return key

    def _source_title(self, key: str) -> str:
        return self._source_entry_title(key, self.context.service.sources.get(key))

    def _source_summary(self, key: str) -> str:
        entry = self.context.service.sources.get(key)
        if not isinstance(entry, dict):
            return key
        url = str(entry.get("url", "")).strip()
        return f"{self._source_title(key)} — {url or 'адрес не указан'}"

    def _profile_source_key(self, key: str) -> str:
        profile = self.context.service.profiles.get(key)
        value = profile.get("source") if isinstance(profile, dict) else None
        return (
            value.strip()
            if isinstance(value, str) and value.strip()
            else (DEFAULT_SOURCE_ID)
        )

    def _profile_mapping_key(self, key: str) -> str:
        profile = self.context.service.profiles.get(key)
        value = profile.get("mapping") if isinstance(profile, dict) else None
        return value.strip() if isinstance(value, str) and value.strip() else ""

    @staticmethod
    def _mapping_entry_title(key: str, entry: object) -> str:
        if isinstance(entry, Mapping):
            title = entry.get("title")
            if isinstance(title, str) and title.strip():
                return title.strip()
        return key

    def _mapping_title(self, key: str) -> str:
        return self._mapping_entry_title(key, self.context.service.mappings.get(key))

    def _mapping_source_key(self, key: str) -> str:
        entry = self.context.service.mappings.get(key)
        value = entry.get("source") if isinstance(entry, Mapping) else None
        return value.strip() if isinstance(value, str) else ""

    def _mapping_ids_for_source(self, source_id: str) -> list[str]:
        return [
            key
            for key, entry in self.context.service.mappings.items()
            if isinstance(entry, Mapping) and entry.get("source") == source_id
        ]

    @staticmethod
    def _mapping_summary(key: str, entry: object) -> str:
        if not isinstance(entry, Mapping):
            return key
        parts = [str(entry.get("entity", "")).strip()]
        if isinstance(entry.get("prices"), Mapping):
            price = entry["prices"]
            parts.append(
                f"{price.get('entity', '')} → {price.get('value', '')}".strip()
            )
        elif entry.get("price"):
            parts.append(f"цена: {entry['price']}")
        detail = " · ".join(part for part in parts if part and part != "→")
        return f"{key}: {detail}" if detail else key

    def _profile_source_available(self, key: str) -> bool:
        source_id = self._profile_source_key(key)
        entry = self.context.service.sources.get(source_id)
        if not (isinstance(entry, dict) and str(entry.get("url", "")).strip()):
            return False
        mapping_id = self._profile_mapping_key(key)
        mapping = self.context.service.mappings.get(mapping_id)
        return isinstance(mapping, Mapping) and mapping.get("source") == source_id

    def _source_usage(self, source_id: str) -> list[str]:
        return [
            self.context.profile_title(key)
            for key in self.context.service.profiles
            if self._profile_source_key(key) == source_id
        ]

    def _mapping_source_usage_titles(self, source_id: str) -> list[str]:
        return [
            self._mapping_title(key) for key in self._mapping_ids_for_source(source_id)
        ]

    def _mapping_usage(self, mapping_id: str) -> tuple[list[str], list[str]]:
        profile_keys = [
            key
            for key in self.context.service.profiles
            if self._profile_mapping_key(key) == mapping_id
        ]
        profile_titles = [self.context.profile_title(key) for key in profile_keys]
        scale_keys = [
            key
            for key, entry in self.context.service.scales.items()
            if isinstance(entry, dict) and entry.get("profile") in profile_keys
        ]
        scale_titles = [
            str(section(self.context.service.scales[key], key).get("name", key)).strip()
            or key
            for key in scale_keys
        ]
        return profile_titles, scale_titles

    def _mapping_usage_text(self, mapping_id: str) -> str:
        profiles, scales = self._mapping_usage(mapping_id)
        parts: list[str] = []
        if profiles:
            parts.append(f"ассортимент: {', '.join(profiles)}")
        if scales:
            parts.append(f"весы: {', '.join(scales)}")
        return "; ".join(parts)

    def _refresh_sources(self, preferred: str | None = None) -> None:
        current = preferred if preferred is not None else self._selected_source_id()
        if current not in self.context.service.sources:
            current = None
        if current is None and len(self.context.service.sources) == 1:
            current = next(iter(self.context.service.sources))
        blocked = self._source_list.blockSignals(True)
        try:
            self._source_list.clear()
            for key in self.context.service.sources:
                item = QListWidgetItem(self._source_summary(key))
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setToolTip(
                    f"{self._source_title(key)}\n"
                    f"{self.context.service.sources[key].get('url', 'адрес не указан')}"
                    if isinstance(self.context.service.sources.get(key), dict)
                    else key
                )
                self._source_list.addItem(item)
        finally:
            self._source_list.blockSignals(blocked)
        if current is not None:
            self._select_key(self._source_list, current)
        self._source_selected()

    def _source_selected(self) -> None:
        source_id = self._selected_source_id()
        if source_id is None:
            self._source_label.setText(
                "Источник не выбран."
                if self.context.service.sources
                else "Подключение не настроено."
            )
            self._connection_result.setText(
                "Выберите источник 1С или добавьте новый."
                if self.context.service.sources
                else "Подключение ещё не проверялось."
            )
        else:
            self._source_label.setText(f"Выбран: {self._source_summary(source_id)}")
            self._connection_result.setText(
                self.context.service.source_results.get(
                    source_id,
                    "Проверить сохранённое подключение можно на этой странице.",
                )
            )
        self._refresh_mappings()
        self.context.update_actions_enabled()

    def _selected_mapping_id(self) -> str | None:
        key = self._selected_key(self._mapping_list)
        if key is None or key not in self.context.service.mappings:
            return None
        source_id = self._selected_source_id()
        if source_id is None or self._mapping_source_key(key) != source_id:
            return None
        return key

    def _mapping_selected(self) -> None:
        mapping_id = self._selected_mapping_id()
        source_id = self._selected_source_id()
        if source_id is None:
            hint = (
                "Выберите источник 1С, чтобы увидеть его сопоставления полей."
                if self.context.service.sources
                else "Сначала добавьте и сохраните источник 1С."
            )
        elif mapping_id is not None:
            hint = (
                f"Выбрано сопоставление «{self._mapping_title(mapping_id)}» "
                f"({mapping_id})."
            )
            usage = self._mapping_usage_text(mapping_id)
            if usage:
                hint += f" Используется: {usage}."
        elif self._mapping_ids_for_source(source_id):
            hint = (
                f"Выберите сохранённое сопоставление источника "
                f"«{self._source_title(source_id)}»."
            )
        else:
            hint = (
                f"У источника «{self._source_title(source_id)}» ещё нет "
                "сопоставлений полей. Создайте сопоставление, чтобы использовать "
                "его в ассортименте."
            )
        self._mapping_hint.setText(hint)
        self.context.update_actions_enabled()

    def _refresh_mappings(self, preferred: str | None = None) -> None:
        source_id = self._selected_source_id()
        ids = self._mapping_ids_for_source(source_id) if source_id is not None else []
        current = (
            preferred
            if preferred is not None
            else self._selected_key(self._mapping_list)
        )
        if current not in ids:
            current = None
        blocked = self._mapping_list.blockSignals(True)
        try:
            self._mapping_list.clear()
            for key in ids:
                entry = self.context.service.mappings.get(key)
                item = QListWidgetItem(self._mapping_title(key))
                item.setData(Qt.ItemDataRole.UserRole, key)
                tooltip = (
                    self._mapping_summary(key, entry)
                    if isinstance(entry, Mapping)
                    else key
                )
                usage = self._mapping_usage_text(key)
                if usage:
                    tooltip += f"\nИспользуется: {usage}"
                item.setToolTip(tooltip)
                self._mapping_list.addItem(item)
        finally:
            self._mapping_list.blockSignals(blocked)
        if current is not None:
            self._select_key(self._mapping_list, current)
        self._mapping_selected()

    def _open_mapping_form(
        self, key: str | None = None, *, source_id: str | None = None
    ) -> None:
        if self._mapping_dialog is not None:
            self.context.dialog_parent.setCurrentWidget(self._mapping_dialog)
            return
        if self.context.form_open():
            self.context.set_error(
                self._mapping_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        existing: dict[str, object] | None = None
        if key is not None:
            entry = self.context.service.mappings.get(key)
            if not isinstance(entry, Mapping):
                self.context.set_error(
                    self._mapping_error, "Выберите сохранённое сопоставление полей 1С."
                )
                return
            existing = dict(entry)
            source_id = self._mapping_source_key(key)
        else:
            source_id = source_id or self._selected_source_id()
        if source_id is None or source_id not in self.context.service.sources:
            self.context.set_error(self._mapping_error, "Выберите источник 1С.")
            return
        try:
            source = load_source(self.context.service.sources[source_id])
        except ValueError as error:
            self.context.set_error(self._mapping_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self.context.snapshot_secrets()

        async def read() -> PublishedSchema:
            async with open_source(source, get_secret) as infobase:
                return await discover_schema(infobase)

        self.context.start_read(
            f"Чтение полей источника «{source_title}»…",
            lambda _trace: asyncio.run(read()),
            lambda schema: self._show_mapping_form(schema, key, source_id, existing),
            error_label=self._mapping_error,
        )

    def _show_mapping_form(
        self,
        schema: PublishedSchema,
        key: str | None,
        source_id: str,
        existing: dict[str, object] | None,
    ) -> None:
        if self._mapping_dialog is not None:
            return
        dialog = MappingEditorDialog(
            schema,
            source_id,
            self._source_title(source_id),
            existing,
            self.context.dialog_parent,
        )
        self._mapping_dialog = dialog
        self._editing_mapping = key
        self._mapping_source = source_id
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        dialog.sample_requested.connect(
            lambda: self._check_mapping_sample(dialog, source_id)
        )
        dialog.accepted.connect(lambda: self._save_mapping(dialog, source_id))
        dialog.rejected.connect(lambda: self._close_mapping_form(dialog))
        self.context.dialog_parent.addWidget(dialog)
        self.context.dialog_parent.setCurrentWidget(dialog)
        dialog.title_edit.setFocus()
        self.context.update_actions_enabled()

    def _close_mapping_form(self, dialog: MappingEditorDialog) -> None:
        if self._mapping_dialog is not dialog:
            return
        self._mapping_dialog = None
        self._editing_mapping = None
        self._mapping_source = None
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        self.context.dialog_parent.removeWidget(dialog)
        dialog.deleteLater()
        self.context.update_actions_enabled()
        self._mapping_list.setFocus()

    def _check_mapping_sample(
        self, dialog: MappingEditorDialog, source_id: str
    ) -> None:
        if self.is_running():
            dialog.show_sample_error("Дождитесь окончания текущей операции.")
            return
        mapping_id = self._editing_mapping
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        try:
            proposal = dialog.proposal()
            source = load_source(self.context.service.sources[source_id])
            get_secret = self.context.snapshot_secrets()
        except (KeyError, ValueError) as error:
            dialog.show_sample_error(error)
            return

        async def read() -> Any:
            async with open_source(source, get_secret) as infobase:
                return await sample_mapping(infobase, proposal)

        def still_current() -> bool:
            if self._mapping_dialog is not dialog or dialog.discard_stale_sample(
                proposal
            ):
                self.context.status.clear()
                self.context.set_error(self._mapping_error, "")
                return False
            return True

        def complete(status: ScaleMapCheckStatus, message: str = "") -> None:
            timestamp = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            state = self._check_state(status, message)
            self._mapping_draft_proposal = deepcopy(proposal)
            self._mapping_draft_check = (status, timestamp, state)
            if (
                mapping_id is not None
                and self.context.service.mappings.get(mapping_id) == proposal
            ):
                self.context.record_check(
                    "mapping_sample",
                    mapping_id,
                    status,
                    timestamp=timestamp,
                    state=state,
                )

        def show(result: Any) -> None:
            if not still_current():
                return
            self.context.status.clear()
            dialog.show_sample_result(result)
            complete(ScaleMapCheckStatus.PASSED)

        def failed() -> None:
            if not still_current():
                return
            message = self._mapping_error.text()
            dialog.show_sample_error(message)
            complete(ScaleMapCheckStatus.FAILED, message)

        self.context.start_read(
            f"Проверка полей источника «{self._source_title(source_id)}»…",
            lambda _trace: asyncio.run(read()),
            show,
            error_label=self._mapping_error,
            on_failure=failed,
        )

    def _save_mapping(self, dialog: MappingEditorDialog, source_id: str) -> None:
        key = self._editing_mapping
        try:
            mapping = dialog.proposal()
        except ValueError as error:
            self.context.set_error(dialog.error, str(error))
            dialog.show()
            return
        if key is not None and isinstance(
            old := self.context.service.mappings.get(key), Mapping
        ):
            usage = self._mapping_usage_text(key)
            old_prices = old.get("prices")
            new_prices = mapping.get("prices")
            old_entity = old.get("entity")
            new_entity = mapping.get("entity")
            old_price_entity = (
                old_prices.get("entity") if isinstance(old_prices, Mapping) else None
            )
            new_price_entity = (
                new_prices.get("entity") if isinstance(new_prices, Mapping) else None
            )
            if usage and (
                old_entity != new_entity or old_price_entity != new_price_entity
            ):
                self.context.set_error(
                    dialog.error,
                    "Нельзя сменить справочник товаров или регистр цен у "
                    f"используемого сопоставления «{self._mapping_title(key)}»: "
                    f"оно используется ({usage}). Создайте новое сопоставление "
                    "и перепривяжите зависимый ассортимент.",
                )
                dialog.show()
                return
            if usage and dict(old) != mapping:
                if not question(
                    self.context.dialog_parent,
                    "Изменить общее сопоставление",
                    f"Сопоставление «{self._mapping_title(key)}» используется "
                    f"({usage}). Изменение технических полей сразу затронет "
                    "зависимые ассортименты и весы. Сохранить изменения?",
                    "Сохранить",
                ):
                    return
        mapping_id = key or f"mapping_{uuid4().hex}"
        draft_proposal = self._mapping_draft_proposal
        draft_check = self._mapping_draft_check
        try:
            self.context.persist(
                mappings={**self.context.service.mappings, mapping_id: mapping}
            )
        except (OSError, ValueError) as error:
            self.context.set_error(dialog.error, describe_error(error))
            dialog.show()
            return
        if draft_check is not None and draft_proposal == mapping:
            status, timestamp, state = draft_check
            self.context.record_check(
                "mapping_sample",
                mapping_id,
                status,
                timestamp=timestamp,
                state=state,
            )
        self._close_mapping_form(dialog)
        self.context.set_error(self._mapping_error, "")
        self.context.saved("Сопоставление полей сохранено.")
        self._select_key(self._mapping_list, mapping_id)
        self._mapping_selected()

    def _edit_mapping(self) -> None:
        key = self._selected_mapping_id()
        if key is not None:
            self._open_mapping_form(key)

    def _remove_mapping(self) -> None:
        if self.context.form_open():
            self.context.set_error(
                self._mapping_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_mapping_id()
        if key is None:
            return
        usage = self._mapping_usage_text(key)
        if usage:
            self.context.set_error(
                self._mapping_error,
                f"Сопоставление «{self._mapping_title(key)}» используется ({usage}). "
                "Сначала перепривяжите зависимый ассортимент, затем удалите "
                "сопоставление.",
            )
            return
        if not self.context.confirm_removal(
            f"Удалить сопоставление «{self._mapping_title(key)}» из программы?"
        ):
            return
        try:
            self.context.persist(
                mappings={
                    name: entry
                    for name, entry in self.context.service.mappings.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._mapping_error, describe_error(error))
            return
        self.context.set_error(self._mapping_error, "")
        self.context.saved("Сопоставление полей удалено.")

    def _edit_source(self) -> None:
        key = self._selected_source_id()
        if key is None:
            if self.context.service.sources:
                self.context.set_error(
                    self._source_error, "Выберите источник 1С в списке."
                )
                return
            self._open_source_form(None, new=True)
        else:
            self._open_source_form(key)

    def _open_source_form(self, key: str | None = None, *, new: bool = False) -> None:
        if not self._source_form.isHidden():
            self._source_title_edit.setFocus()
            return
        if self.context.form_open():
            self.context.set_error(
                self._source_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        target = (
            None
            if new or (key is None and not self.context.service.sources)
            else (key if key is not None else self._selected_source_id())
        )
        if target is not None and target not in self.context.service.sources:
            self.context.set_error(
                self._source_error, "Выберите сохранённый источник 1С."
            )
            return
        values = (
            self.context.service.sources.get(target, {}) if target is not None else {}
        )
        if not isinstance(values, dict):
            self.context.set_error(self._source_error, "Источник 1С повреждён.")
            return
        timezone = values.get("timezone")
        if timezone is not None and not isinstance(timezone, str):
            timezone = "Укажите часовой пояс 1С"
        self._editing_source = target
        self._source_form_pending = self.context.service.pending.copy()
        for field, value in (
            (self._source_title_edit, str(values.get("title", ""))),
            (self._source_url, str(values.get("url", ""))),
            (self._source_timezone, source_timezone(timezone)),
            (self._source_user, ""),
            (self._source_password, ""),
        ):
            blocked = field.blockSignals(True)
            field.setText(value)
            field.blockSignals(blocked)
        self._source_id_view.setText(
            target if target is not None else "Будет назначен автоматически"
        )
        self._show_identifier.setChecked(False)
        self._source_form_checked = False
        self.context.edited_forms.discard("source")
        self.context.set_error(self._source_error, "")
        self._source_form.show()
        self._source_list.setEnabled(False)
        self.context.update_actions_enabled()
        self._source_url.setFocus()

    def _cancel_source(self) -> None:
        self._source_password.clear()
        self._source_form.hide()
        self._editing_source = None
        if self._source_form_pending is not None:
            self.context.service.pending = self._source_form_pending
            self._source_form_pending = None
        self._source_form_checked = False
        self._source_list.setEnabled(True)
        self.context.edited_forms.discard("source")
        self.context.set_error(self._source_error, "")
        self._source_selected()
        self.context.update_actions_enabled()

    def _source_edited(self) -> None:
        self.context.mark_form_edited("source")
        self._source_form_checked = False
        self._connection_result.setText("Введённые данные ещё не проверены.")
        self.context.update_setup_route()

    def _source_candidate(self, target: str | None) -> dict[str, Any]:
        previous = (
            self.context.service.sources.get(target, {}) if target is not None else {}
        )
        if not isinstance(previous, dict):
            previous = {}
        draft = SourceDraft.from_table(previous)
        draft.url = self._source_url.text().strip()
        draft.title = self._source_title_edit.text().strip() or UNSET
        draft.timezone = source_timezone(self._source_timezone.text())
        draft.username_env = self.context.service.secret_ref(
            self._source_user.text().strip(), previous.get("username_env")
        )
        draft.password_env = self.context.service.secret_ref(
            self._source_password.text(), previous.get("password_env")
        )
        return draft.to_table()

    def _material_url_change(
        self, target: str | None, candidate: Mapping[str, object]
    ) -> bool:
        if target is None:
            return False
        old = self.context.service.sources.get(target)
        if not isinstance(old, dict):
            return False
        old_url = str(old.get("url", "")).strip()
        new_url = str(candidate.get("url", "")).strip()
        if old_url == new_url:
            return False
        try:
            old_source = load_source(old)
            new_source = load_source(candidate)
        except ValueError:
            return True
        return (old_source.server, old_source.publication) != (
            new_source.server,
            new_source.publication,
        )

    def _check_source(self) -> None:
        before = self.context.service.pending.copy()
        editing = not self._source_form.isHidden()
        target = self._editing_source if editing else self._selected_source_id()
        try:
            if editing:
                source = load_source(self._source_candidate(target))
            elif target is not None and isinstance(
                self.context.service.sources.get(target), dict
            ):
                source = load_source(self.context.service.sources[target])
            else:
                raise ValueError("Выберите источник 1С.")
            get_secret = self.context.snapshot_secrets()
        except ValueError as error:
            self.context.service.pending = before
            self.context.set_error(self._source_error, str(error))
            return
        finally:
            self.context.service.pending = before
        self._source_form_checked = False
        if not editing and target is not None:
            self.context.service.source_checked.discard(target)
            self.context.service.source_results[target] = "Проверяем доступ к 1С…"
            self.context.record_check("source", target, ScaleMapCheckStatus.PENDING)
        self._connection_result.setText("Проверяем доступ к 1С…")
        self.context.update_setup_route()

        async def read() -> None:
            async with open_source(source, get_secret) as client:
                await client.entity_sets()

        def checked(_: None) -> None:
            if editing:
                self._source_form_checked = True
                message = "1С отвечает. Сохраните подключение."
            else:
                message = "1С отвечает. OData доступен."
                if target is not None:
                    self.context.service.source_checked.add(target)
                    self.context.service.source_results[target] = message
                    self.context.record_check(
                        "source", target, ScaleMapCheckStatus.PASSED
                    )
            self._connection_result.setText(message)
            self.context.update_setup_route()
            self.context.status.clear()

        def failed() -> None:
            if editing:
                self._source_form_checked = False
                message = "Проверка подключения не пройдена."
            else:
                message = "Проверка подключения не пройдена."
                if target is not None:
                    self.context.service.source_checked.discard(target)
                    self.context.service.source_results[target] = message
                    self.context.record_check(
                        "source",
                        target,
                        ScaleMapCheckStatus.FAILED,
                        message,
                    )
            self._connection_result.setText(message)
            self.context.update_setup_route()

        self.context.start_read(
            "Проверка подключения…",
            lambda _trace: asyncio.run(read()),
            checked,
            error_label=self._source_error,
            on_failure=failed,
        )

    def _save_source(self) -> None:
        before = self.context.service.pending.copy()
        checked = self._source_form_checked
        target = self._editing_source
        try:
            candidate = self._source_candidate(target)
            load_source(candidate)
            if target is not None and self._material_url_change(target, candidate):
                used = self._source_usage(target)
                mappings_used = self._mapping_source_usage_titles(target)
                if used or mappings_used:
                    parts = []
                    if used:
                        parts.append(f"ассортиментом: {', '.join(used)}")
                    if mappings_used:
                        parts.append(
                            f"сопоставлениями полей: {', '.join(mappings_used)}"
                        )
                    raise ValueError(
                        f"Источник «{self._source_title(target)}» используется "
                        f"{'; '.join(parts)}. Смена адреса публикации перенесла "
                        "бы товары, ПЛУ и правила в другую базу 1С. Создайте "
                        "новый источник и заново соберите или привяжите к нему "
                        "ассортимент."
                    )
            key = target or f"source_{uuid4().hex}"
            self.context.persist(
                sources={**self.context.service.sources, key: candidate}
            )
        except (OSError, ValueError) as error:
            self.context.service.pending = before
            self.context.set_error(self._source_error, describe_error(error))
            return
        self._source_form_pending = None
        self._source_password.clear()
        self._source_form.hide()
        self._editing_source = None
        self._source_list.setEnabled(True)
        if checked:
            self.context.service.source_checked.add(key)
            self.context.service.source_results[key] = "1С отвечает. OData доступен."
            self.context.record_check("source", key, ScaleMapCheckStatus.PASSED)
        elif key not in self.context.service.source_checked:
            self.context.service.source_results[key] = (
                "Сохранённое подключение ещё не проверено."
            )
        self.context.edited_forms.discard("source")
        self.context.set_error(self._source_error, "")
        self.context.saved(
            "Подключение сохранено. Настройте сопоставление полей."
            if not self._mapping_ids_for_source(key)
            else "Подключение сохранено. Проверьте сопоставление полей."
        )
        self._select_key(self._source_list, key)
        self._source_selected()

    def _remove_source(self) -> None:
        if self.context.form_open():
            self.context.set_error(
                self._source_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_source_id()
        if key is None:
            return
        used = self._source_usage(key)
        mappings_used = self._mapping_source_usage_titles(key)
        if used or mappings_used:
            parts = []
            if used:
                parts.append(f"ассортиментом: {', '.join(used)}")
            if mappings_used:
                parts.append(f"сопоставлениями полей: {', '.join(mappings_used)}")
            self.context.set_error(
                self._source_error,
                f"Источник «{self._source_title(key)}» используется "
                f"{'; '.join(parts)}. Сначала перенесите их на другой "
                "источник, затем удалите источник.",
            )
            return
        if not self.context.confirm_removal(
            f"Удалить источник «{self._source_title(key)}» из программы?"
        ):
            return
        try:
            self.context.persist(
                sources={
                    name: entry
                    for name, entry in self.context.service.sources.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._source_error, describe_error(error))
            return
        self.context.service.source_checked.discard(key)
        self.context.service.source_results.pop(key, None)
        self.context.set_error(self._source_error, "")
        remaining = next(iter(self.context.service.sources), None)
        self._refresh_sources(remaining)
        self.context.saved("Источник 1С удалён.")

    def _read_metadata(self) -> None:
        self.context.set_error(self.operation_error, "")
        source_id = self._selected_source_id()
        try:
            if source_id is None or source_id not in self.context.service.sources:
                raise ValueError("Выберите источник 1С.")
            source = load_source(self.context.service.sources[source_id])
        except ValueError as error:
            self.context.set_error(self.operation_error, str(error))
            return
        entity = self._metadata_entity.text()
        source_title = self._source_title(source_id)
        get_secret = self.context.snapshot_secrets()

        async def read() -> str:
            try:
                async with open_source(source, get_secret) as infobase:
                    if not entity.strip():
                        return "\n".join(sorted(await infobase.entity_sets()))
                    info = await entity_metadata(infobase, entity.strip())
                    return "\n".join(
                        f"{field.name}: {field.type}" for field in info.properties
                    )
            except AssertionError:
                raise ValueError("1С не вернула корректные метаданные OData.") from None

        self.context.start_read(
            f"Чтение метаданных «{source_title}»…",
            lambda _trace: asyncio.run(read()),
            lambda text: self._show_metadata(text, source_title),
        )

    def _show_metadata(self, text: str, source_title: str = "") -> None:
        self.context.status.setText(
            f"Метаданные прочитаны: {source_title}."
            if source_title
            else "Метаданные прочитаны."
        )
        self._metadata_box.setPlainText(text or "Нет опубликованных данных.")
        self._metadata_box.show()

    def _open_mapping_in_source(
        self,
        source_id: object,
        mapping_id: object,
        *,
        error_label: QLabel | None = None,
    ) -> bool:
        error_label = error_label if error_label is not None else self.operation_error
        if self.is_running():
            return False
        if (
            not isinstance(source_id, str)
            or source_id not in self.context.service.sources
        ):
            self.context.set_error(
                error_label,
                "Источник 1С выбранного ассортимента не найден. "
                "Проверьте настройки источника на вкладке «1С».",
            )
            return False
        if self._mapping_dialog is not None:
            self.context.set_error(
                self._mapping_error,
                "Сначала сохраните или закройте открытое сопоставление полей.",
            )
            return False
        if not self._source_form.isHidden():
            self.context.set_error(
                self._source_error,
                "Сначала сохраните или закройте форму подключения 1С.",
            )
            return False
        self.context.set_error(error_label, "")
        self.context.set_error(self._mapping_error, "")
        self.open_section("source")
        self._select_key(self._source_list, source_id)
        if self._selected_source_id() != source_id:
            self._refresh_sources(source_id)
        wanted = mapping_id if isinstance(mapping_id, str) else ""
        mapping_exists = (
            bool(wanted)
            and wanted in self._mapping_ids_for_source(source_id)
            and isinstance(self.context.service.mappings.get(wanted), Mapping)
        )
        self._refresh_mappings(wanted if mapping_exists else "")
        if wanted and not mapping_exists:
            self.context.set_error(
                self._mapping_error,
                f"Сопоставление полей «{wanted}» не найдено у источника "
                f"«{self._source_title(source_id)}». Выберите или создайте "
                "нужное сопоставление полей 1С.",
            )
        if self._selected_mapping_id() is not None:
            item = self._mapping_list.currentItem()
            if item is not None:
                self._mapping_list.scrollToItem(item)
            self._mapping_list.setFocus()
        self.context.update_actions_enabled()
        return mapping_exists if wanted else True
