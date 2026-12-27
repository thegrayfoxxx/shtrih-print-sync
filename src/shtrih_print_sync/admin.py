"""Настройки источника, профилей и весов внутри главного окна."""

import asyncio
import json
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from filelock import Timeout
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .application.results import ScalePlanOutcome
from .catalog import CatalogResult, bounded_integer
from .config import (
    DEFAULT_SOURCE_ID,
    DEFAULT_UDP_READ_RETRIES,
    MAX_UDP_READ_RETRIES,
    Profile,
    Scale,
    ScaleTransport,
    Settings,
    bind_profile,
    load_profile,
    load_scale,
    load_source,
    normalize_mappings,
    parse_settings,
    publication_address,
    resolve_profile,
    section,
)
from .diagnostic_settings import (
    LOG_LEVELS,
    MAX_LOG_MIB,
    MIN_LOG_MIB,
    LogSettings,
    load_log_settings,
    save_log_settings,
)
from .diagnostics import Trace
from .icons import glyph_icon, icon_button
from .jobs import (
    SOURCE_ERRORS,
    SecretReader,
    describe_error,
    list_product_groups,
    list_products,
    open_source,
    operation_lock,
    plan_scales,
    preview_catalog,
    unexpected_error,
)
from .local import CLEANUP_WARNING, LocalSettings
from .mapping_editor import MappingEditorDialog, sample_mapping
from .odata import UNF_PRICES, entity_metadata
from .presentation.formatting import format_write_plan
from .profile_discovery import PublishedSchema, discover_schema
from .profile_wizard import (
    CatalogPreview,
    DraftProfile,
    PricePolicyFields,
    ProfileWizard,
)
from .scale import ScaleError, check_scale, diagnose_scale
from .settings_map import (
    ScaleMapAction,
    ScaleMapCheck,
    ScaleMapCheckStatus,
    scale_map_entries,
    show_scale_map,
)
from .settings_transfer import export_settings, read_settings_export
from .update_preferences import (
    UpdatePreferences,
    load_update_preferences,
    save_update_preferences,
)

PROFILE_FIELDS = (
    ("filter", "Отбор товаров OData"),
    ("long_names", "Длинные названия (shorten — разрешить сокращение)"),
    ("prices_filter", "Отбор цен OData (необязательно)"),
)
SCALE_FIELDS = (
    ("name", "Название на экране кассира"),
    ("host", "IPv4-адрес весов"),
    ("port", "Порт весов"),
)
SCALE_ADVANCED_FIELDS = (
    ("local_port", "Локальный порт (0 — автоматически)"),
    ("timeout", "Таймаут ответа весов (сек.)"),
)
SCALE_TRANSPORT_NAMES = {
    ScaleTransport.UDP.value: "Прямой UDP",
    ScaleTransport.DRIVER.value: "Через DrvLP",
}


class SettingsPage(QWidget):
    saved = Signal()
    busy_changed = Signal(bool)
    update_requested = Signal()
    release_requested = Signal()
    release_notes_requested = Signal()
    install_requested = Signal()
    update_preferences_saved = Signal()

    def __init__(self, storage: LocalSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="settings"
        )
        self._job: Future[tuple[Any, str, Exception | None]] | None = None
        self._last_report = ""
        self._scale_report = ""
        self._show_result: Callable[[Any], None] | None = None
        self._job_error: QLabel | None = None
        self._on_failure: Callable[[], None] | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._poll)
        self._sources: dict[str, Any] = {}
        self._source_results: dict[str, str] = {}
        self._mappings: dict[str, Any] = {}
        self._profiles: dict[str, Any] = {}
        self._scales: dict[str, Any] = {}
        self._scale_groups: dict[str, Any] = {}
        self._pending: dict[str, str] = {}
        self._loaded = False
        self._unlocked = False
        self._running = False
        self._source_form_checked = False
        self._source_checked: set[str] = set()
        self._checked_profiles: set[str] = set()
        self._checked_scales: set[str] = set()
        self._checked_labels: set[str] = set()
        self._check_marks: dict[
            tuple[str, str], tuple[ScaleMapCheckStatus, str, str]
        ] = {}
        self._edited_forms: set[str] = set()
        self._editing_source: str | None = None
        self._source_form_pending: dict[str, str] | None = None
        self._editing_profile: str | None = None
        self._wizard_profile: str | None = None
        self._wizard_source: str | None = None
        self._wizard_mapping: str | None = None
        self._mapping_dialog: MappingEditorDialog | None = None
        self._editing_mapping: str | None = None
        self._mapping_source: str | None = None
        self._mapping_draft_proposal: dict[str, object] | None = None
        self._mapping_draft_check: tuple[ScaleMapCheckStatus, str, str] | None = None
        self._editing_scale: str | None = None
        self._editing_scale_group: str | None = None
        self._auto_install_available = False
        self._build()
        self._lock()

    @property
    def dirty(self) -> bool:
        """Есть ли несохранённые изменения настроек (пароль сюда не входит)."""
        return bool(self._edited_forms) or not self._wizard.isHidden()

    def open_section(self, section: str) -> None:
        if section in ("source", "profiles", "scales"):
            self._tabs.setCurrentIndex(
                {
                    "source": self._source_tab,
                    "profiles": self._profiles_tab,
                    "scales": self._scales_tab,
                }[section]
            )
            return
        maintenance_sections = {
            "password": self._password_tab,
            "diagnostics": self._diagnostics_tab,
            "updates": self._updates_tab,
            "transfer": self._transfer_tab,
        }
        if section not in maintenance_sections:
            raise KeyError(section)
        self._tabs.setCurrentIndex(self._maintenance_tab)
        self._maintenance_tabs.setCurrentIndex(maintenance_sections[section])

    def open(self) -> None:
        """Вызывается при входе на страницу; при необходимости снова просит пароль."""
        if self._unlocked:
            return
        self._lock()

    def leave(self) -> None:
        """Блокирует страницу, сохраняя черновик и открытые формы до возврата."""
        self._lock()

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(14)

        title = QLabel("Настройки выгрузки")
        title.setObjectName("pageTitle")
        subtitle = QLabel("Подключение к 1С, ассортимент, весы и обслуживание.")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(subtitle)

        auth = QWidget()
        auth_layout = QVBoxLayout(auth)
        auth_layout.setContentsMargins(0, 0, 0, 0)
        auth_layout.addWidget(self._build_auth())
        auth_layout.addStretch()
        self._auth_panel = auth
        layout.addWidget(self._auth_panel, 1)

        self._editor = QWidget()
        editor = QVBoxLayout(self._editor)
        editor.setContentsMargins(0, 0, 0, 0)
        editor.setSpacing(12)
        self._setup_route = QLabel()
        self._setup_route.setObjectName("subtitle")
        self._setup_route.setWordWrap(True)
        route_row = QHBoxLayout()
        route_row.addWidget(self._setup_route, 1)
        self._map_button = icon_button("Карта выгрузки", "view", "secondaryButton")
        self._map_button.setObjectName("scaleMapButton")
        self._map_button.setToolTip(
            "Открыть карту сохранённых весов и проверок без обращения к 1С и весам."
        )
        self._map_button.clicked.connect(self._open_scale_map)
        route_row.addWidget(self._map_button)
        editor.addLayout(route_row)
        self._tabs = QTabWidget()
        self._source_tab, _ = self._add_scrollable_tab(
            "1С", "source", self._build_source_panel()
        )
        self._tabs.setTabToolTip(self._source_tab, "Подключение к 1С")
        self._profiles_tab, self._profiles_scroll = self._add_scrollable_tab(
            "Ассортимент", "catalog", self._build_profiles_panel()
        )
        self._scales_tab, self._scales_scroll = self._add_scrollable_tab(
            "Весы", "scale", self._build_scales_panel()
        )
        self._maintenance_tab = self._tabs.addTab(
            self._build_maintenance_panel(), glyph_icon("settings"), "Обслуживание"
        )
        self._tabs.setTabToolTip(
            self._maintenance_tab,
            "Пароль настроек, технические журналы, обновления и перенос.",
        )
        editor.addWidget(self._tabs, 1)
        self._operation_error = self._error_label()
        self._operation_error.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self._operation_error_area = QScrollArea()
        self._operation_error_area.setObjectName("operationErrorArea")
        self._operation_error_area.setWidgetResizable(True)
        self._operation_error_area.setFrameShape(QFrame.Shape.NoFrame)
        self._operation_error_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._operation_error_area.setWidget(self._operation_error)
        self._operation_error_area.hide()
        editor.addWidget(self._operation_error_area)
        footer = QHBoxLayout()
        self._status = QLabel()
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        footer.addWidget(self._status, 1)
        footer.addWidget(self._wizard.navigation)
        self._wizard.navigation.hide()
        self._tabs.currentChanged.connect(self._sync_wizard_controls)
        editor.addLayout(footer)
        layout.addWidget(self._editor, 1)

    def _scrollable_tab(self, panel: QWidget) -> QScrollArea:
        content = QWidget()
        content.setObjectName("settingsTab")
        tab_layout = QVBoxLayout(content)
        tab_layout.setContentsMargins(10, 10, 10, 10)
        tab_layout.addWidget(panel)
        tab_layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _add_scrollable_tab(
        self, title: str, glyph: str, panel: QWidget
    ) -> tuple[int, QScrollArea]:
        scroll = self._scrollable_tab(panel)
        return self._tabs.addTab(scroll, glyph_icon(glyph), title), scroll

    def _build_maintenance_panel(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        self._maintenance_tabs = QTabWidget()
        for caption, tooltip, panel in (
            ("Пароль", "Пароль настроек", self._build_password_panel()),
            (
                "Журналы",
                "Технические журналы",
                self._build_diagnostics_panel(),
            ),
            ("Обновления", "Обновления программы", self._build_updates_panel()),
            ("Перенос", "Перенос настроек", self._build_transfer_panel()),
        ):
            index = self._maintenance_tabs.addTab(self._scrollable_tab(panel), caption)
            self._maintenance_tabs.setTabToolTip(index, tooltip)
            if caption == "Пароль":
                self._password_tab = index
            elif caption == "Журналы":
                self._diagnostics_tab = index
            elif caption == "Обновления":
                self._updates_tab = index
            elif caption == "Перенос":
                self._transfer_tab = index
        layout.addWidget(self._maintenance_tabs)
        return container

    def _build_auth(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        self._auth_title = QLabel()
        font = self._auth_title.font()
        font.setBold(True)
        self._auth_title.setFont(font)
        self._auth_hint = QLabel()
        self._auth_hint.setObjectName("subtitle")
        self._auth_hint.setWordWrap(True)

        self._auth_fields = QWidget()
        form = self._form(self._auth_fields)
        self._auth_password_label = QLabel("Пароль")
        self._auth_password = QLineEdit()
        self._auth_password.setEchoMode(QLineEdit.EchoMode.Password)
        self._auth_password.returnPressed.connect(self._submit_auth)
        self._auth_confirm_label = QLabel("Повторите пароль")
        self._auth_confirm = QLineEdit()
        self._auth_confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self._auth_confirm.returnPressed.connect(self._submit_auth)
        form.addRow(self._auth_password_label, self._auth_password)
        form.addRow(self._auth_confirm_label, self._auth_confirm)

        self._auth_error = self._error_label()
        self._auth_button = icon_button("", "lock", "primaryButton")
        self._auth_button.clicked.connect(self._submit_auth)
        self._recovery_button = icon_button("Восстановить по коду…", "lock")
        self._recovery_button.clicked.connect(self._recover_access)

        layout.addWidget(self._auth_title)
        layout.addWidget(self._auth_hint)
        layout.addWidget(self._auth_fields)
        layout.addWidget(self._auth_error)
        layout.addWidget(self._auth_button)
        layout.addWidget(self._recovery_button)
        return panel

    def _build_source_panel(self) -> QFrame:
        panel, layout = self._panel("Подключение к 1С")
        hint = QLabel(
            "Каждый источник 1С хранится отдельно. Ассортимент явно выбирает "
            "свой источник, поэтому проверки и выгрузка не зависят от того, "
            "какой источник открыт последним."
        )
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
        self._source_timezone.setPlaceholderText("Например, Europe/Moscow")
        self._source_timezone.setToolTip(
            "Часовой пояс публикации 1С. Обязателен для дат цен без смещения."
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
        form.addRow("Идентификатор источника", self._source_id_view)
        form.addRow("HTTPS-адрес публикации 1С", self._source_url)
        form.addRow("Логин (пусто — оставить прежний)", self._source_user)
        form.addRow("Пароль (пусто — оставить прежний)", self._source_password)
        form.addRow("Часовой пояс 1С", self._source_timezone)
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
        side.addWidget(self._profile_source_change)
        self._profile_open_source = icon_button("Открыть в 1С", "source")
        self._profile_open_source.setObjectName("profileOpenSourceButton")
        self._profile_open_source.setToolTip(
            "Открыть вкладку «1С» и выбрать источник и сопоставление полей "
            "выбранного ассортимента."
        )
        self._profile_open_source.clicked.connect(self._open_selected_profile_source)
        side.addWidget(self._profile_open_source)
        self._profile_copy = icon_button("Копировать ассортимент", "copy")
        self._profile_copy.clicked.connect(self._copy_profile)
        side.addWidget(self._profile_copy)
        self._profile_list.itemSelectionChanged.connect(self._update_actions_enabled)
        advanced_button = icon_button("Расширенные настройки", "settings")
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
        manual_layout.addWidget(add)
        manual_layout.addWidget(edit)
        manual_layout.addWidget(remove)
        side.addStretch(1)
        row.addLayout(side)
        layout.addLayout(row)

        self._profile_form = QWidget()
        form = self._form(self._profile_form)
        self._profile_id_label = QLabel("Идентификатор профиля")
        self._profile_id = QLineEdit()
        form.addRow(self._profile_id_label, self._profile_id)
        self._profile_source = QComboBox()
        self._profile_source.setObjectName("profileSource")
        self._profile_source.currentIndexChanged.connect(
            lambda _index: self._profile_source_changed()
        )
        self._profile_source_label = QLabel("Источник 1С")
        form.addRow(self._profile_source_label, self._profile_source)
        self._profile_mapping_label = QLabel("Сопоставление полей 1С")
        self._profile_mapping = QComboBox()
        self._profile_mapping.setObjectName("profileMapping")
        self._profile_mapping.currentIndexChanged.connect(
            lambda _index: self._profile_mapping_changed()
        )
        form.addRow(self._profile_mapping_label, self._profile_mapping)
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
            field.textChanged.connect(lambda _text: self._mark_form_edited("profile"))
        self._profile_price_policies = PricePolicyFields()
        for policy in (
            self._profile_price_policies.missing,
            self._profile_price_policies.missing_sku,
            self._profile_price_policies.multiple_sku,
            self._profile_price_policies.wrong_unit,
        ):
            policy.currentIndexChanged.connect(
                lambda _index: self._mark_form_edited("profile")
            )
        self._profile_price_policies.allow_zero.toggled.connect(
            lambda _checked: self._mark_form_edited("profile")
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

    def _build_scales_panel(self) -> QFrame:
        panel, layout = self._panel("Весы")
        self._scale_hint = QLabel()
        self._scale_hint.setWordWrap(True)
        self._scale_hint.setObjectName("subtitle")
        layout.addWidget(self._scale_hint)
        actions = QVBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)

        management = QHBoxLayout()
        self._scale_add = icon_button("Добавить весы…", "add", "primaryButton")
        self._scale_add.clicked.connect(lambda: self._open_scale_form(None))
        management.addWidget(self._scale_add)
        edit = icon_button("Изменить…", "edit", "secondaryButton")
        edit.clicked.connect(self._edit_scale)
        management.addWidget(edit)
        self._scale_groups_button = icon_button(
            "Группы весов…", "select", "secondaryButton"
        )
        self._scale_groups_button.setObjectName("scaleGroupsButton")
        self._scale_groups_button.setToolTip(
            "Именованные группы сохранённых весов. Настройка не запускает выгрузку."
        )
        self._scale_groups_button.clicked.connect(self._open_scale_groups)
        management.addWidget(self._scale_groups_button)
        management.addStretch(1)
        actions.addLayout(management)

        checks = QHBoxLayout()
        self._scale_check = icon_button("Проверить связь", "diagnostics")
        self._scale_check.setToolTip("Проверить, отвечают ли весы. Данные не меняются.")
        self._scale_check.clicked.connect(self._check_selected_scale)
        checks.addWidget(self._scale_check)
        self._scale_plan = icon_button("План записи…", "view", "secondaryButton")
        self._scale_plan.setToolTip(
            "Сравнить товары и цены из 1С с каталогом выбранных весов без записи."
        )
        self._scale_plan.clicked.connect(self._run_write_plan)
        checks.addWidget(self._scale_plan)
        self._scale_diagnose = icon_button("Диагностика связи…", "diagnostics")
        self._scale_diagnose.setToolTip(
            "Прочитать существующий ПЛУ без записи и получить подробный отчёт."
        )
        self._scale_diagnose.clicked.connect(self._open_scale_diagnostics)
        checks.addWidget(self._scale_diagnose)
        checks.addStretch(1)
        actions.addLayout(checks)

        confirmation = QHBoxLayout()
        self._label_check = icon_button("Подтвердить контрольную этикетку…", "success")
        self._label_check.clicked.connect(self._confirm_control_label)
        confirmation.addWidget(self._label_check)
        confirmation.addStretch(1)
        remove = icon_button("Удалить из программы", "remove", "dangerButton")
        remove.clicked.connect(self._remove_scale)
        confirmation.addWidget(remove)
        actions.addLayout(confirmation)
        layout.addLayout(actions)

        self._scale_list = QListWidget()
        self._scale_list.setMinimumHeight(110)
        self._scale_list.itemSelectionChanged.connect(self._update_actions_enabled)
        layout.addWidget(self._scale_list, 1)

        self._write_plan_dialog = QDialog(self)
        self._write_plan_dialog.setWindowTitle("План записи без изменений на весах")
        self._write_plan_dialog.resize(480, 300)
        plan_layout = QVBoxLayout(self._write_plan_dialog)
        self._write_plan_output = QPlainTextEdit()
        self._write_plan_output.setReadOnly(True)
        plan_layout.addWidget(self._write_plan_output)
        plan_buttons = QHBoxLayout()
        copy_plan = icon_button("Скопировать план", "copy", "secondaryButton")
        copy_plan.clicked.connect(
            lambda: QApplication.clipboard().setText(
                self._write_plan_output.toPlainText()
            )
        )
        plan_buttons.addWidget(copy_plan)
        plan_buttons.addStretch()
        close_plan = icon_button("Закрыть", "back")
        close_plan.clicked.connect(self._write_plan_dialog.accept)
        plan_buttons.addWidget(close_plan)
        plan_layout.addLayout(plan_buttons)

        self._build_scale_groups_dialog()

        self._scale_form = QWidget()
        form = self._form(self._scale_form)
        self._scale_edits: dict[str, QLineEdit] = {}
        for key, label in SCALE_FIELDS:
            edit_field = QLineEdit()
            form.addRow(label, edit_field)
            self._scale_edits[key] = edit_field
        self._scale_transport = QComboBox()
        for transport, name in SCALE_TRANSPORT_NAMES.items():
            self._scale_transport.addItem(name, transport)
        form.addRow("Способ связи", self._scale_transport)
        self._scale_profile = QComboBox()
        form.addRow("Ассортимент", self._scale_profile)
        self._scale_enabled = QComboBox()
        self._scale_enabled.addItems(["Да", "Нет"])
        form.addRow("Включить в выгрузку", self._scale_enabled)
        self._scale_password = QLineEdit()
        self._scale_password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (
            self._scale_password,
            *self._scale_edits.values(),
        ):
            field.textChanged.connect(lambda _text: self._mark_form_edited("scale"))
        self._scale_profile.currentTextChanged.connect(
            lambda _text: self._mark_form_edited("scale")
        )
        self._scale_transport.currentIndexChanged.connect(
            lambda _index: self._mark_form_edited("scale")
        )
        self._scale_enabled.currentTextChanged.connect(
            lambda _text: self._mark_form_edited("scale")
        )
        form.addRow("Пароль (пусто — оставить прежний)", self._scale_password)

        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)

        connection_group, connection_layout = self._scale_group("Связь")
        connection_form = self._form()
        for key, label in SCALE_ADVANCED_FIELDS:
            edit_field = QLineEdit()
            connection_form.addRow(label, edit_field)
            self._scale_edits[key] = edit_field
        self._scale_udp_read_retries = QComboBox()
        for retries in range(MAX_UDP_READ_RETRIES + 1):
            self._scale_udp_read_retries.addItem(str(retries), retries)
        self._scale_udp_read_retries.setToolTip(
            "Число дополнительных попыток для каждого запроса предварительной "
            "проверки. 0 — без повторов. Команды записи не повторяются."
        )
        self._scale_udp_read_retries.currentIndexChanged.connect(
            lambda _index: self._mark_form_edited("scale")
        )
        self._scale_transport.currentIndexChanged.connect(
            lambda _index: self._scale_udp_read_retries.setEnabled(
                self._scale_transport.currentData() == ScaleTransport.UDP.value
            )
        )
        connection_form.addRow(
            "Повторы чтения при таймауте UDP", self._scale_udp_read_retries
        )
        connection_layout.addLayout(connection_form)
        advanced_layout.addWidget(connection_group)

        writing_group, writing_layout = self._scale_group("Запись на весы")
        self._scale_batch = QCheckBox("Записывать товары блоками")
        self._scale_batch.setToolTip(
            "Записывать изменённые товары группами до шести, строки описаний "
            "группами до восьми."
        )
        self._scale_batch.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_batch)
        self._scale_fast_load = QCheckBox("Использовать режим быстрой загрузки")
        self._scale_fast_load.setToolTip(
            "На время записи и сверки весы приостанавливают взвешивание и печать. "
            "Для массовой выгрузки можно сочетать с записью блоками."
        )
        self._scale_fast_load.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_fast_load)
        self._scale_fast_load_warning = QLabel(
            "Внимание: на время записи и сверки весы приостанавливают взвешивание "
            "и печать. Для массовой выгрузки режим можно сочетать с записью "
            "блоками. Если связь прервётся и режим не выключится автоматически, "
            "нажмите «Отмена» на весах. Настройка действует только для этих весов."
        )
        self._scale_fast_load_warning.setObjectName("detail")
        self._scale_fast_load_warning.setTextFormat(Qt.TextFormat.PlainText)
        self._scale_fast_load_warning.setWordWrap(True)
        self._scale_fast_load_warning.hide()
        self._scale_fast_load.toggled.connect(self._scale_fast_load_warning.setVisible)
        writing_layout.addWidget(self._scale_fast_load_warning)
        self._scale_upload_shelf_life = QCheckBox("Выгружать срок годности")
        self._scale_upload_shelf_life.setToolTip(
            "Если выключено или 1С не вернула срок, у существующих ПЛУ "
            "срок годности на весах сохраняется."
        )
        self._scale_upload_shelf_life.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_upload_shelf_life)
        self._scale_upload_descriptions = QCheckBox("Выгружать описания товаров")
        self._scale_upload_descriptions.setToolTip(
            "Требуется раскладка с сообщениями. Приложение использует номер ПЛУ "
            "как номер сообщения. Эти номера должны быть зарезервированы под "
            "описания и не использоваться другими товарами."
        )
        self._scale_upload_descriptions.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_upload_descriptions)
        advanced_layout.addWidget(writing_group)

        checks_group, checks_layout = self._scale_group("Проверки")
        self._scale_verify_plu = QCheckBox("Сверять ПЛУ после записи")
        self._scale_verify_messages = QCheckBox("Сверять описания после записи")
        for checkbox in (self._scale_verify_plu, self._scale_verify_messages):
            checkbox.setToolTip(
                "Без сверки результат определяется по ответу весов на команду записи."
            )
            checkbox.toggled.connect(lambda _checked: self._mark_form_edited("scale"))
            checks_layout.addWidget(checkbox)
        self._scale_verify_messages.setToolTip(
            "Доступно при включённой выгрузке описаний товаров. Без сверки результат "
            "определяется по ответу весов на команду записи."
        )
        self._scale_verify_messages.setEnabled(False)
        self._scale_upload_descriptions.toggled.connect(
            self._scale_verify_messages.setEnabled
        )
        self._scale_verify_item_code = QCheckBox("Проверять уникальность кода товара")
        self._scale_verify_item_code.setToolTip(
            "Искать код товара в каталоге весов перед записью. Если снять галочку, "
            "проверка занятой ячейки ПЛУ останется, но один и тот же код может "
            "оказаться в разных ячейках."
        )
        self._scale_verify_item_code.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        checks_layout.addWidget(self._scale_verify_item_code)
        self._scale_lookup_new_only = QCheckBox(
            "Искать код товара только для новых ПЛУ"
        )
        self._scale_lookup_new_only.setToolTip(
            "Если в ячейке ПЛУ уже записан правильный код, пропустить поиск по "
            "всей базе. Для пустых ячеек поиск по коду выполняется всегда."
        )
        self._scale_lookup_new_only.toggled.connect(
            lambda _checked: self._mark_form_edited("scale")
        )
        checks_layout.addWidget(self._scale_lookup_new_only)
        self._scale_verify_item_code.toggled.connect(
            self._scale_lookup_new_only.setEnabled
        )
        advanced_layout.addWidget(checks_group)

        self._scale_advanced_button = icon_button(
            "Расширенные параметры весов", "settings"
        )
        self._scale_advanced_button.setCheckable(True)
        self._scale_advanced_button.toggled.connect(advanced.setVisible)
        form.addRow(self._scale_advanced_button)
        form.addRow(advanced)
        advanced.hide()
        form.addRow(
            self._form_buttons("Сохранить весы", self._save_scale, self._cancel_scale)
        )
        self._scale_error = self._error_label()
        layout.addWidget(self._scale_form)
        layout.addWidget(self._scale_error)
        self._scale_form.hide()
        self._scale_diagnostics = QWidget()
        diagnostic_layout = QVBoxLayout(self._scale_diagnostics)
        self._diagnostic_target = QLabel()
        self._diagnostic_target.setTextFormat(Qt.TextFormat.PlainText)
        self._diagnostic_target.setWordWrap(True)
        diagnostic_layout.addWidget(self._diagnostic_target)
        diagnostic_form = self._form()
        self._diagnostic_plu = QLineEdit()
        self._diagnostic_plu.setPlaceholderText(
            "Номер товара, уже записанного на весах"
        )
        self._diagnostic_plu.returnPressed.connect(self._run_scale_diagnostics)
        diagnostic_form.addRow("Существующий ПЛУ", self._diagnostic_plu)
        diagnostic_form.addRow(
            self._form_buttons(
                "Проверить без записи",
                self._run_scale_diagnostics,
                self._scale_diagnostics.hide,
            )
        )
        diagnostic_layout.addLayout(diagnostic_form)
        self._diagnostic_output = QPlainTextEdit()
        self._diagnostic_output.setReadOnly(True)
        self._diagnostic_output.setMaximumHeight(210)
        diagnostic_layout.addWidget(self._diagnostic_output)
        self._diagnostic_copy = icon_button("Скопировать отчёт", "copy")
        self._diagnostic_copy.setEnabled(False)
        self._diagnostic_copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self._scale_report)
        )
        diagnostic_layout.addWidget(self._diagnostic_copy)
        layout.addWidget(self._scale_diagnostics)
        self._scale_diagnostics.hide()
        self._scale_list.itemSelectionChanged.connect(self._scale_diagnostics.hide)
        return panel

    def _build_scale_groups_dialog(self) -> None:
        dialog = QDialog(self)
        dialog.setObjectName("scaleGroupsDialog")
        dialog.setWindowTitle("Группы весов")
        dialog.resize(520, 430)
        layout = QVBoxLayout(dialog)

        hint = QLabel(
            "Именованные группы помогают выбрать несколько весов. Отключённые "
            "весы остаются в группе: после включения их состав не изменится."
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        row = QHBoxLayout()
        self._scale_group_list = QListWidget()
        self._scale_group_list.setObjectName("scaleGroupList")
        self._scale_group_list.setMinimumWidth(190)
        self._scale_group_list.setMinimumHeight(110)
        self._scale_group_list.itemSelectionChanged.connect(
            self._load_selected_scale_group
        )
        row.addWidget(self._scale_group_list, 1)

        list_actions = QVBoxLayout()
        self._scale_group_new = icon_button("Новая группа", "add", "secondaryButton")
        self._scale_group_new.setObjectName("scaleGroupNewButton")
        self._scale_group_new.clicked.connect(self._new_scale_group)
        list_actions.addWidget(self._scale_group_new)
        self._scale_group_delete = icon_button(
            "Удалить группу", "remove", "dangerButton"
        )
        self._scale_group_delete.setObjectName("scaleGroupDeleteButton")
        self._scale_group_delete.clicked.connect(self._delete_scale_group)
        list_actions.addWidget(self._scale_group_delete)
        list_actions.addStretch(1)
        row.addLayout(list_actions)
        layout.addLayout(row, 1)

        form = self._form()
        self._scale_group_name = QLineEdit()
        self._scale_group_name.setObjectName("scaleGroupName")
        self._scale_group_name.setPlaceholderText("Например, «Прилавок»")
        self._scale_group_name.textChanged.connect(
            lambda _text: self._set_error(self._scale_group_error, "")
        )
        form.addRow("Название группы", self._scale_group_name)
        layout.addLayout(form)

        members = QLabel("Весы в группе")
        layout.addWidget(members)
        self._scale_group_members = QWidget()
        self._scale_group_members.setObjectName("scaleGroupMembers")
        self._scale_group_members_layout = QVBoxLayout(self._scale_group_members)
        self._scale_group_members_layout.setContentsMargins(0, 0, 0, 0)
        self._scale_group_member_boxes: dict[str, QCheckBox] = {}
        member_scroll = QScrollArea()
        member_scroll.setWidgetResizable(True)
        member_scroll.setFrameShape(QFrame.Shape.NoFrame)
        member_scroll.setWidget(self._scale_group_members)
        member_scroll.setMinimumHeight(100)
        layout.addWidget(member_scroll, 1)

        self._scale_group_error = self._error_label()
        layout.addWidget(self._scale_group_error)

        buttons = QHBoxLayout()
        self._scale_group_save = icon_button(
            "Сохранить группу", "save", "primaryButton"
        )
        self._scale_group_save.setObjectName("scaleGroupSaveButton")
        self._scale_group_save.clicked.connect(self._save_scale_group)
        buttons.addWidget(self._scale_group_save)
        buttons.addStretch(1)
        close = icon_button("Закрыть", "back")
        close.setObjectName("scaleGroupsCloseButton")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._scale_groups_dialog = dialog

    def _open_scale_groups(self) -> None:
        if not self._scale_groups_dialog.isHidden():
            self._scale_groups_dialog.raise_()
            self._scale_group_name.setFocus()
            return
        self._set_error(self._scale_group_error, "")
        selected = self._selected_key(self._scale_group_list)
        self._refresh_scale_groups(selected)
        if self._scale_groups:
            if self._selected_key(self._scale_group_list) is None:
                self._select_key(self._scale_group_list, next(iter(self._scale_groups)))
        else:
            self._new_scale_group()
        self._scale_groups_dialog.open()

    def _refresh_scale_groups(self, preferred: str | None = None) -> None:
        current = (
            preferred
            if preferred is not None
            else self._selected_key(self._scale_group_list)
        )
        self._scale_group_list.clear()
        for key, entry in self._scale_groups.items():
            group = entry if isinstance(entry, dict) else {}
            item = QListWidgetItem(str(group.get("name", key)))
            item.setData(Qt.ItemDataRole.UserRole, key)
            self._scale_group_list.addItem(item)
        if current is not None and any(
            self._scale_group_list.item(row).data(Qt.ItemDataRole.UserRole) == current
            for row in range(self._scale_group_list.count())
        ):
            self._select_key(self._scale_group_list, current)

    def _load_selected_scale_group(self) -> None:
        key = self._selected_key(self._scale_group_list)
        if key is None:
            return
        entry = self._scale_groups.get(key)
        group = entry if isinstance(entry, dict) else {}
        members = group.get("members", [])
        selected = (
            {member for member in members if isinstance(member, str)}
            if isinstance(members, list)
            else set()
        )
        self._editing_scale_group = key
        self._scale_group_name.setText(str(group.get("name", "")))
        self._refresh_scale_group_members(selected)
        self._set_error(self._scale_group_error, "")

    def _new_scale_group(self) -> None:
        self._scale_group_list.setCurrentRow(-1)
        self._scale_group_list.clearSelection()
        self._editing_scale_group = None
        name = "Новая группа"
        suffix = 2
        used = {
            str(entry.get("name", "")).strip().casefold()
            for entry in self._scale_groups.values()
            if isinstance(entry, dict)
        }
        while name.casefold() in used:
            name = f"Новая группа {suffix}"
            suffix += 1
        self._scale_group_name.setText(name)
        self._refresh_scale_group_members(set())
        self._set_error(self._scale_group_error, "")
        self._scale_group_name.setFocus()
        self._scale_group_name.selectAll()

    def _refresh_scale_group_members(self, selected: set[str]) -> None:
        while (item := self._scale_group_members_layout.takeAt(0)) is not None:
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._scale_group_member_boxes = {}
        if not self._scales:
            hint = QLabel("Сначала добавьте весы на вкладке «Весы».")
            hint.setObjectName("subtitle")
            hint.setWordWrap(True)
            self._scale_group_members_layout.addWidget(hint)
        for key, entry in self._scales.items():
            scale = entry if isinstance(entry, dict) else {}
            name = str(scale.get("name", key))
            state = " (отключены)" if not scale.get("enabled", True) else ""
            box = QCheckBox(f"{name}{state}")
            box.setObjectName(f"scaleGroupMember_{key}")
            box.setChecked(key in selected)
            box.toggled.connect(
                lambda _checked: self._set_error(self._scale_group_error, "")
            )
            self._scale_group_member_boxes[key] = box
            self._scale_group_members_layout.addWidget(box)
        self._scale_group_members_layout.addStretch(1)

    def _save_scale_group(self) -> None:
        name = self._scale_group_name.text().strip()
        key = self._editing_scale_group
        members = [
            scale_key
            for scale_key, box in self._scale_group_member_boxes.items()
            if box.isChecked()
        ]
        try:
            if not name:
                raise ValueError("Введите название группы весов.")
            group_key = key or f"scale_group_{uuid4().hex}"
            self._persist(
                scale_groups={
                    **self._scale_groups,
                    group_key: {"name": name, "members": members},
                }
            )
        except (OSError, ValueError) as error:
            self._set_error(self._scale_group_error, describe_error(error))
            return
        self._editing_scale_group = group_key
        self._set_error(self._scale_group_error, "")
        self._refresh_scale_groups(group_key)
        self._saved("Группа весов сохранена.")

    def _delete_scale_group(self) -> None:
        key = self._selected_key(self._scale_group_list)
        if key is None:
            return
        if not self._confirm_removal(
            "Удалить выбранную группу весов? Сами весы останутся в программе."
        ):
            return
        try:
            self._persist(
                scale_groups={
                    name: group
                    for name, group in self._scale_groups.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self._set_error(self._scale_group_error, describe_error(error))
            return
        if self._editing_scale_group == key:
            self._editing_scale_group = None
        self._set_error(self._scale_group_error, "")
        remaining = next(iter(self._scale_groups), None)
        self._refresh_scale_groups(remaining)
        if remaining is None:
            self._new_scale_group()
        self._saved("Группа весов удалена. Весы остались в программе.")

    def _build_password_panel(self) -> QFrame:
        panel, layout = self._panel("Пароль настроек")
        hint = QLabel(
            "Этот пароль защищает редактор настроек. Он не меняет пароли подключения к 1С и весам."
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        form = self._form()
        self._password_new = QLineEdit()
        self._password_new.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_confirm = QLineEdit()
        self._password_confirm.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_confirm.returnPressed.connect(self._change_password)
        form.addRow("Новый пароль", self._password_new)
        form.addRow("Повторите пароль", self._password_confirm)
        self._password_error = self._error_label()
        row = QHBoxLayout()
        row.addStretch(1)
        button = icon_button("Сменить пароль", "lock", "secondaryButton")
        button.clicked.connect(self._change_password)
        row.addWidget(button)
        layout.addWidget(hint)
        layout.addLayout(form)
        layout.addWidget(self._password_error)
        layout.addLayout(row)
        self._issue_recovery = icon_button("Создать код восстановления…", "lock")
        self._issue_recovery.clicked.connect(self._create_recovery_code)
        layout.addWidget(self._issue_recovery)
        return panel

    def _build_transfer_panel(self) -> QFrame:
        panel, layout = self._panel("Перенос настроек")
        hint = QLabel(
            "Файл содержит настройки 1С, ассортименты, весы и группы. "
            "При импорте проверьте адреса и заново введите учётные данные. "
            "Применение файла заменяет настройки выгрузки на этой кассе."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._export_button = icon_button("Экспорт без паролей…", "export")
        self._import_button = icon_button("Проверить и импортировать…", "view")
        self._export_button.clicked.connect(self._export_configuration)
        self._import_button.clicked.connect(self._import_configuration)
        layout.addWidget(self._export_button)
        layout.addWidget(self._import_button)
        return panel

    def _build_updates_panel(self) -> QFrame:
        panel, layout = self._panel("Обновления программы")
        self._installed_version = QLabel()
        layout.addWidget(self._installed_version)
        hint = QLabel(
            "Фоновая проверка ищет новые версии на GitHub. Установленная программа "
            "может обновиться и перезапуститься сама: по кнопке или автоматически, "
            "если включить эту настройку. Для портативной версии доступна страница релиза."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._update_status = QLabel()
        self._update_status.setWordWrap(True)
        layout.addWidget(self._update_status)
        self._update_wait = QLabel()
        self._update_wait.setWordWrap(True)
        self._update_wait.setObjectName("subtitle")
        self._update_wait.hide()
        layout.addWidget(self._update_wait)
        self._update_progress = QProgressBar()
        self._update_progress.setRange(0, 100)
        self._update_progress.setTextVisible(False)
        self._update_progress.setFixedHeight(5)
        self._update_progress.hide()
        layout.addWidget(self._update_progress)

        self._background_updates = QCheckBox("Проверять обновления в фоне")
        self._background_updates.setToolTip(
            "Проверять выпуски при запуске программы и периодически."
        )
        self._background_updates.toggled.connect(self._background_updates_toggled)
        layout.addWidget(self._background_updates)

        self._auto_install = QCheckBox("Устанавливать обновления автоматически")
        self._auto_install.setToolTip(
            "Доступно только для установленной версии программы и при включённой "
            "фоновой проверке обновлений."
        )
        self._auto_install.toggled.connect(self._update_preferences_edited)
        layout.addWidget(self._auto_install)

        self._updates_error = self._error_label()
        layout.addWidget(self._updates_error)

        preferences_row = QHBoxLayout()
        preferences_row.addStretch(1)
        self._updates_save = icon_button("Сохранить", "save", "primaryButton")
        self._updates_save.clicked.connect(self._save_update_preferences)
        preferences_row.addWidget(self._updates_save)
        layout.addLayout(preferences_row)

        row = QHBoxLayout()
        self._check_update = icon_button("Проверить обновления", "refresh")
        self._check_update.clicked.connect(self.update_requested.emit)
        row.addWidget(self._check_update)
        self._install_update = icon_button("Установить и перезапустить", "export")
        self._install_update.clicked.connect(self.install_requested.emit)
        self._install_update.hide()
        row.addWidget(self._install_update)
        row.addStretch()
        layout.addLayout(row)

        row = QHBoxLayout()
        self._open_release = icon_button("Открыть страницу релизов", "external")
        self._open_release.clicked.connect(self.release_requested.emit)
        row.addWidget(self._open_release)
        self._update_diagnostics = ""
        self._copy_update_diagnostics = icon_button("Скопировать диагностику", "copy")
        self._copy_update_diagnostics.setEnabled(False)
        self._copy_update_diagnostics.clicked.connect(
            lambda: QApplication.clipboard().setText(self._update_diagnostics)
        )
        row.addWidget(self._copy_update_diagnostics)
        row.addStretch()
        layout.addLayout(row)
        self._release_notes = icon_button("Что нового…", "view")
        self._release_notes.clicked.connect(self.release_notes_requested.emit)
        self._release_notes.hide()
        layout.addWidget(self._release_notes)
        return panel

    def set_installed_version(self, version: str | None) -> None:
        self._installed_version.setText(f"Текущая версия: {version or 'не определена'}")

    def set_update_status(
        self, message: str, *, checking: bool = False, percent: int | None = None
    ) -> None:
        if self._update_status.text() != message:
            self._update_status.setText(message)
        if percent is not None:
            self._update_progress.setValue(percent)
        self._update_progress.setVisible(percent is not None)
        self._check_update.setEnabled(not checking)

    def set_update_diagnostics(self, report: str) -> None:
        self._update_diagnostics = report
        self._copy_update_diagnostics.setEnabled(bool(report))

    def set_update_install(self, available: bool, enabled: bool) -> None:
        self._install_update.setVisible(available)
        self._install_update.setEnabled(available and enabled)

    def set_update_context(self, message: str, *, notes_available: bool) -> None:
        self._update_wait.setText(message)
        self._update_wait.setVisible(bool(message))
        self._release_notes.setVisible(notes_available)

    def set_can_auto_install(self, available: bool) -> None:
        self._auto_install_available = bool(available)
        self._update_actions_enabled()

    def _load_update_preferences(self) -> None:
        preferences = load_update_preferences(self.storage.path.parent)
        self._background_updates.setChecked(preferences.background)
        self._auto_install.setChecked(
            preferences.auto_install and preferences.background
        )
        self._edited_forms.discard("updates")
        self._set_error(self._updates_error, "")
        self._update_actions_enabled()

    def _background_updates_toggled(self, checked: bool) -> None:
        if not checked:
            self._auto_install.setChecked(False)
        self._mark_form_edited("updates")
        self._update_actions_enabled()

    def _update_preferences_edited(self, _checked: bool = False) -> None:
        self._mark_form_edited("updates")
        self._update_actions_enabled()

    def _save_update_preferences(self) -> None:
        background = self._background_updates.isChecked()
        preferences = UpdatePreferences(
            background=background,
            auto_install=background and self._auto_install.isChecked(),
        )
        try:
            save_update_preferences(self.storage.path.parent, preferences)
        except (OSError, ValueError) as error:
            self._set_error(self._updates_error, describe_error(error))
            return
        if not background:
            self._auto_install.setChecked(False)
        self._edited_forms.discard("updates")
        self._set_error(self._updates_error, "")
        self._status.setText("Настройки обновлений сохранены.")
        self._update_actions_enabled()
        self.update_preferences_saved.emit()

    def _build_diagnostics_panel(self) -> QFrame:
        panel, layout = self._panel("Технические журналы")
        hint = QLabel(
            "Здесь настраиваются технические журналы. Изменения действуют "
            "со следующей операции; сводки в журнале кассира сохраняются "
            "при любом уровне. Проверка конкретного устройства: "
            "«Весы → Диагностика связи…»."
        )
        hint.setObjectName("subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        form = self._form()
        self._log_level = QComboBox()
        for level in LOG_LEVELS:
            self._log_level.addItem(level, level)
        self._log_level.setToolTip(
            "DEBUG — самые подробные технические записи, INFO — основные "
            "события, WARNING — предупреждения и ошибки, ERROR — только ошибки."
        )
        self._log_level.currentIndexChanged.connect(
            lambda _index: self._mark_form_edited("diagnostics")
        )
        form.addRow("Уровень технических журналов", self._log_level)

        self._log_limit = QSpinBox()
        self._log_limit.setRange(MIN_LOG_MIB, MAX_LOG_MIB)
        self._log_limit.setSuffix(" МиБ")
        self._log_limit.setValue(LogSettings().max_mib)
        self._log_limit.setToolTip(
            "Общий предельный размер технических журналов. При превышении "
            "старые записи удаляются."
        )
        self._log_limit.valueChanged.connect(
            lambda _value: self._mark_form_edited("diagnostics")
        )
        form.addRow("Предельный размер журналов", self._log_limit)
        layout.addLayout(form)

        self._diagnostics_error = self._error_label()
        layout.addWidget(self._diagnostics_error)

        row = QHBoxLayout()
        row.addStretch(1)
        self._diagnostics_save = icon_button(
            "Сохранить настройки журналов", "save", "primaryButton"
        )
        self._diagnostics_save.clicked.connect(self._save_diagnostics)
        row.addWidget(self._diagnostics_save)
        layout.addLayout(row)

        self._report_button = icon_button(
            "Скопировать последний отчёт настроек", "copy"
        )
        self._report_button.setEnabled(False)
        self._report_button.clicked.connect(self._copy_last_report)
        layout.addWidget(self._report_button)
        return panel

    def _load_diagnostics(self) -> None:
        settings = load_log_settings(self.storage.path.parent)
        self._log_level.setCurrentIndex(self._log_level.findData(settings.level))
        self._log_limit.setValue(settings.max_mib)
        self._set_error(self._diagnostics_error, "")
        self._edited_forms.discard("diagnostics")

    def _save_diagnostics(self) -> None:
        level = self._log_level.currentData()
        if level not in LOG_LEVELS:
            self._set_error(self._diagnostics_error, "Выберите уровень журналов.")
            return
        try:
            settings = LogSettings(level=level, max_mib=self._log_limit.value())
            save_log_settings(self.storage.path.parent, settings)
        except (OSError, ValueError) as error:
            self._set_error(self._diagnostics_error, describe_error(error))
            return
        self._set_error(self._diagnostics_error, "")
        self._edited_forms.discard("diagnostics")
        self._status.setText("Настройки диагностики сохранены.")

    def _copy_last_report(self) -> None:
        if self._last_report:
            QApplication.clipboard().setText(self._last_report)

    @staticmethod
    def _panel(title: str) -> tuple[QFrame, QVBoxLayout]:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)
        heading = QLabel(title)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        return panel, layout

    @staticmethod
    def _scale_group(title: str) -> tuple[QWidget, QVBoxLayout]:
        group = QWidget()
        layout = QVBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        heading = QLabel(title)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        return group, layout

    @staticmethod
    def _form(parent: QWidget | None = None) -> QFormLayout:
        form = QFormLayout(parent)
        form.setContentsMargins(0, 0, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        return form

    @staticmethod
    def _error_label() -> QLabel:
        label = QLabel()
        label.setObjectName("inlineError")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.hide()
        return label

    def _form_buttons(
        self,
        save_text: str,
        save_slot: Callable[[], None],
        cancel_slot: Callable[[], None],
    ) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        save = icon_button(save_text, "save", "primaryButton")
        save.clicked.connect(save_slot)
        cancel = icon_button("Отмена", "back")
        cancel.setObjectName("secondaryButton")
        cancel.clicked.connect(cancel_slot)
        layout.addStretch(1)
        layout.addWidget(save)
        layout.addWidget(cancel)
        return row

    def _lock(self) -> None:
        self._unlocked = False
        self._auth_password.clear()
        self._auth_confirm.clear()
        self._password_new.clear()
        self._password_confirm.clear()
        self._set_error(self._auth_error, "")
        self._set_error(self._password_error, "")
        self._set_error(self._operation_error, "")
        self._scale_groups_dialog.hide()
        self._status.setText("Есть несохранённые изменения." if self.dirty else "")
        self._editor.hide()
        self._auth_panel.show()
        self._configure_auth()
        self._update_actions_enabled()

    def _configure_auth(self) -> None:
        self._recovery_button.setVisible(self.storage.admin_path.exists())
        if self.storage.admin_path.exists():
            self._auth_title.setText("Настройки защищены")
            self._auth_hint.setText("Введите пароль настроек.")
            self._auth_password_label.setText("Пароль")
            self._auth_fields.show()
            self._auth_confirm_label.hide()
            self._auth_confirm.hide()
            self._auth_button.setText("Разблокировать")
            self._auth_button.show()
            self._auth_password.setFocus()
            return
        if self.storage.path.exists():
            self._auth_title.setText("Настройки недоступны")
            self._auth_hint.setText("Отсутствуют локальные данные входа в настройки.")
            self._auth_fields.hide()
            self._auth_button.hide()
            self._set_error(self._auth_error, "Обратитесь к администратору.")
            return
        self._auth_title.setText("Первый запуск")
        self._auth_hint.setText(
            "Задайте локальный пароль редактора настроек (от 8 до 128 символов). "
            "Он не связан с паролями 1С и весов."
        )
        self._auth_password_label.setText("Новый пароль")
        self._auth_fields.show()
        self._auth_confirm_label.show()
        self._auth_confirm.show()
        self._auth_button.setText("Задать пароль")
        self._auth_button.show()
        self._auth_password.setFocus()

    def _submit_auth(self) -> None:
        self._set_error(self._auth_error, "")
        if self.storage.admin_path.exists():
            try:
                if not self.storage.check_admin_password(self._auth_password.text()):
                    self._set_error(self._auth_error, "Неверный пароль настроек.")
                    return
            except (OSError, KeyError, TypeError, ValueError):
                self._set_error(
                    self._auth_error,
                    "Не удалось прочитать локальные данные входа в настройки.",
                )
                return
        elif self.storage.path.exists():
            self._set_error(
                self._auth_error, "Отсутствуют локальные данные входа в настройки."
            )
            return
        else:
            if self._auth_password.text() != self._auth_confirm.text():
                self._set_error(self._auth_error, "Пароли не совпадают.")
                return
            try:
                self.storage.set_admin_password(self._auth_password.text())
            except (OSError, ValueError) as error:
                self._set_error(self._auth_error, describe_error(error))
                return

        error = self._ensure_loaded()
        if error is not None:
            self._lock()
            self._set_error(self._auth_error, error)
            return
        self._unlocked = True
        self._auth_password.clear()
        self._auth_confirm.clear()
        self._set_error(self._auth_error, "")
        self._auth_panel.hide()
        self._editor.show()
        self._update_actions_enabled()

    def _canonical_settings(self, data: Mapping[str, object]) -> dict[str, Any]:
        """Канонический вид в памяти: sources, mappings и бизнес-профили."""
        normalized = normalize_mappings(data)
        return {
            "sources": section(normalized.get("sources", {}), "sources"),
            "mappings": section(normalized.get("mappings", {}), "mappings"),
            "profiles": section(normalized.get("profiles", {}), "profiles"),
            "scales": section(normalized.get("scales", {}), "scales"),
            "scale_groups": section(normalized.get("scale_groups", {}), "scale_groups"),
        }

    def _ensure_loaded(self) -> str | None:
        if self._loaded:
            return None
        try:
            data = self._canonical_settings(self.storage.read())
        except (OSError, ValueError) as error:
            return describe_error(error)
        self._sources = data["sources"]
        self._mappings = data["mappings"]
        self._profiles = data["profiles"]
        self._scales = data["scales"]
        self._scale_groups = data["scale_groups"]
        self._source_results.clear()
        self._source_checked.clear()
        self._check_marks.clear()
        self._pending.clear()
        self._loaded = True
        self._reset_forms()
        self._load_diagnostics()
        self._load_update_preferences()
        self._refresh()
        self._status.setText("")
        return None

    def _reset_forms(self) -> None:
        if self._mapping_dialog is not None:
            dialog = self._mapping_dialog
            self._mapping_dialog = None
            dialog.reject()
            dialog.deleteLater()
        self._editing_mapping = None
        self._mapping_source = None
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        self._wizard.invalidate()
        self._wizard.hide()
        self._wizard_profile = None
        self._wizard_source = None
        self._wizard_mapping = None
        self._profile_standard.show()
        self._source_form.hide()
        self._editing_source = None
        self._source_form_pending = None
        self._source_form_checked = False
        self._set_error(self._mapping_error, "")
        for field in (
            self._source_title_edit,
            self._source_url,
            self._source_user,
            self._source_password,
            self._source_timezone,
        ):
            blocked = field.blockSignals(True)
            field.clear()
            field.blockSignals(blocked)
        self._source_id_view.clear()
        self._source_list.setEnabled(True)
        self._set_error(self._source_error, "")
        self._profile_form.hide()
        self._editing_profile = None
        self._set_error(self._profile_error, "")
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self._set_error(self._scale_error, "")
        self._scale_groups_dialog.hide()
        self._editing_scale_group = None
        self._set_error(self._scale_group_error, "")
        self._password_new.clear()
        self._password_confirm.clear()
        self._set_error(self._password_error, "")
        self._metadata_entity.clear()
        self._metadata_box.clear()
        self._metadata_box.hide()
        self._preview_box.hide()
        self._edited_forms.clear()
        self._set_error(self._operation_error, "")
        self._update_actions_enabled()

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
        return self._source_entry_title(key, self._sources.get(key))

    def _source_summary(self, key: str) -> str:
        entry = self._sources.get(key)
        if not isinstance(entry, dict):
            return key
        url = str(entry.get("url", "")).strip()
        return f"{self._source_title(key)} — {url or 'адрес не указан'}"

    def _profile_source_key(self, key: str) -> str:
        profile = self._profiles.get(key)
        value = profile.get("source") if isinstance(profile, dict) else None
        return (
            value.strip()
            if isinstance(value, str) and value.strip()
            else (DEFAULT_SOURCE_ID)
        )

    def _profile_mapping_key(self, key: str) -> str:
        profile = self._profiles.get(key)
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
        return self._mapping_entry_title(key, self._mappings.get(key))

    def _mapping_source_key(self, key: str) -> str:
        entry = self._mappings.get(key)
        value = entry.get("source") if isinstance(entry, Mapping) else None
        return value.strip() if isinstance(value, str) else ""

    def _mapping_ids_for_source(self, source_id: str) -> list[str]:
        return [
            key
            for key, entry in self._mappings.items()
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
        entry = self._sources.get(source_id)
        if not (isinstance(entry, dict) and str(entry.get("url", "")).strip()):
            return False
        mapping_id = self._profile_mapping_key(key)
        mapping = self._mappings.get(mapping_id)
        return isinstance(mapping, Mapping) and mapping.get("source") == source_id

    def _source_usage(self, source_id: str) -> list[str]:
        return [
            self._profile_title(key)
            for key in self._profiles
            if self._profile_source_key(key) == source_id
        ]

    def _mapping_source_usage_titles(self, source_id: str) -> list[str]:
        return [
            self._mapping_title(key) for key in self._mapping_ids_for_source(source_id)
        ]

    def _mapping_usage(self, mapping_id: str) -> tuple[list[str], list[str]]:
        profile_keys = [
            key
            for key in self._profiles
            if self._profile_mapping_key(key) == mapping_id
        ]
        profile_titles = [self._profile_title(key) for key in profile_keys]
        scale_keys = [
            key
            for key, entry in self._scales.items()
            if isinstance(entry, dict) and entry.get("profile") in profile_keys
        ]
        scale_titles = [
            str(section(self._scales[key], key).get("name", key)).strip() or key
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
        if current not in self._sources:
            current = None
        if current is None and len(self._sources) == 1:
            current = next(iter(self._sources))
        blocked = self._source_list.blockSignals(True)
        try:
            self._source_list.clear()
            for key in self._sources:
                item = QListWidgetItem(self._source_summary(key))
                item.setData(Qt.ItemDataRole.UserRole, key)
                item.setToolTip(
                    f"{self._source_title(key)}\n"
                    f"{self._sources[key].get('url', 'адрес не указан')}"
                    if isinstance(self._sources.get(key), dict)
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
                "Источник не выбран." if self._sources else "Подключение не настроено."
            )
            self._connection_result.setText(
                "Выберите источник 1С или добавьте новый."
                if self._sources
                else "Подключение ещё не проверялось."
            )
        else:
            self._source_label.setText(f"Выбран: {self._source_summary(source_id)}")
            self._connection_result.setText(
                self._source_results.get(
                    source_id,
                    "Проверить сохранённое подключение можно на этой странице.",
                )
            )
        self._refresh_mappings()
        self._update_actions_enabled()

    def _selected_mapping_id(self) -> str | None:
        key = self._selected_key(self._mapping_list)
        if key is None or key not in self._mappings:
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
                if self._sources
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
        self._update_actions_enabled()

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
                entry = self._mappings.get(key)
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
            self._mapping_dialog.raise_()
            self._mapping_dialog.activateWindow()
            return
        if self._form_open():
            self._set_error(
                self._mapping_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        existing: dict[str, object] | None = None
        if key is not None:
            entry = self._mappings.get(key)
            if not isinstance(entry, Mapping):
                self._set_error(
                    self._mapping_error, "Выберите сохранённое сопоставление полей 1С."
                )
                return
            existing = dict(entry)
            source_id = self._mapping_source_key(key)
        else:
            source_id = source_id or self._selected_source_id()
        if source_id is None or source_id not in self._sources:
            self._set_error(self._mapping_error, "Выберите источник 1С.")
            return
        try:
            source = load_source(self._sources[source_id])
        except ValueError as error:
            self._set_error(self._mapping_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()

        async def read() -> PublishedSchema:
            async with open_source(source, get_secret) as infobase:
                return await discover_schema(infobase)

        self._start_read(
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
            schema, source_id, self._source_title(source_id), existing, self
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
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        self._update_actions_enabled()

    def _close_mapping_form(self, dialog: MappingEditorDialog) -> None:
        if self._mapping_dialog is not dialog:
            return
        self._mapping_dialog = None
        self._editing_mapping = None
        self._mapping_source = None
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        dialog.deleteLater()
        self._update_actions_enabled()

    def _check_mapping_sample(
        self, dialog: MappingEditorDialog, source_id: str
    ) -> None:
        if self._running:
            dialog.show_sample_error("Дождитесь окончания текущей операции.")
            return
        mapping_id = self._editing_mapping
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        try:
            proposal = dialog.proposal()
            source = load_source(self._sources[source_id])
            get_secret = self._snapshot_secrets()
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
                self._status.clear()
                self._set_error(self._mapping_error, "")
                return False
            return True

        def complete(status: ScaleMapCheckStatus, message: str = "") -> None:
            timestamp = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            state = self._check_state(status, message)
            self._mapping_draft_proposal = deepcopy(proposal)
            self._mapping_draft_check = (status, timestamp, state)
            if mapping_id is not None and self._mappings.get(mapping_id) == proposal:
                self._record_check(
                    "mapping_sample",
                    mapping_id,
                    status,
                    timestamp=timestamp,
                    state=state,
                )

        def show(result: Any) -> None:
            if not still_current():
                return
            self._status.clear()
            dialog.show_sample_result(result)
            complete(ScaleMapCheckStatus.PASSED)

        def failed() -> None:
            if not still_current():
                return
            message = self._mapping_error.text()
            dialog.show_sample_error(message)
            complete(ScaleMapCheckStatus.FAILED, message)

        self._start_read(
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
            self._set_error(dialog.error, str(error))
            dialog.show()
            return
        if key is not None and isinstance(old := self._mappings.get(key), Mapping):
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
                self._set_error(
                    dialog.error,
                    "Нельзя сменить справочник товаров или регистр цен у "
                    f"используемого сопоставления «{self._mapping_title(key)}»: "
                    f"оно используется ({usage}). Создайте новое сопоставление "
                    "и перепривяжите зависимый ассортимент.",
                )
                dialog.show()
                return
            if usage and dict(old) != mapping:
                yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
                if (
                    QMessageBox.question(
                        self,
                        "Изменить общее сопоставление",
                        f"Сопоставление «{self._mapping_title(key)}» используется "
                        f"({usage}). Изменение технических полей сразу затронет "
                        "зависимые ассортименты и весы. Сохранить изменения?",
                        yes | no,
                        no,
                    )
                    != yes
                ):
                    dialog.show()
                    return
        mapping_id = key or f"mapping_{uuid4().hex}"
        draft_proposal = self._mapping_draft_proposal
        draft_check = self._mapping_draft_check
        try:
            self._persist(mappings={**self._mappings, mapping_id: mapping})
        except (OSError, ValueError) as error:
            self._set_error(dialog.error, describe_error(error))
            dialog.show()
            return
        if draft_check is not None and draft_proposal == mapping:
            status, timestamp, state = draft_check
            self._record_check(
                "mapping_sample",
                mapping_id,
                status,
                timestamp=timestamp,
                state=state,
            )
        self._mapping_dialog = None
        self._editing_mapping = None
        self._mapping_source = None
        self._mapping_draft_proposal = None
        self._mapping_draft_check = None
        dialog.deleteLater()
        self._set_error(self._mapping_error, "")
        self._saved("Сопоставление полей сохранено.")
        self._select_key(self._mapping_list, mapping_id)
        self._mapping_selected()

    def _edit_mapping(self) -> None:
        key = self._selected_mapping_id()
        if key is not None:
            self._open_mapping_form(key)

    def _remove_mapping(self) -> None:
        if self._form_open():
            self._set_error(
                self._mapping_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_mapping_id()
        if key is None:
            return
        usage = self._mapping_usage_text(key)
        if usage:
            self._set_error(
                self._mapping_error,
                f"Сопоставление «{self._mapping_title(key)}» используется ({usage}). "
                "Сначала перепривяжите зависимый ассортимент, затем удалите "
                "сопоставление.",
            )
            return
        if not self._confirm_removal(
            f"Удалить сопоставление «{self._mapping_title(key)}» из программы?"
        ):
            return
        try:
            self._persist(
                mappings={
                    name: entry for name, entry in self._mappings.items() if name != key
                }
            )
        except (OSError, ValueError) as error:
            self._set_error(self._mapping_error, describe_error(error))
            return
        self._set_error(self._mapping_error, "")
        self._saved("Сопоставление полей удалено.")

    def _edit_source(self) -> None:
        key = self._selected_source_id()
        if key is None:
            if self._sources:
                self._set_error(self._source_error, "Выберите источник 1С в списке.")
                return
            self._open_source_form(None, new=True)
        else:
            self._open_source_form(key)

    def _open_source_form(self, key: str | None = None, *, new: bool = False) -> None:
        if not self._source_form.isHidden():
            self._source_title_edit.setFocus()
            return
        if self._form_open():
            self._set_error(
                self._source_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        target = (
            None
            if new or (key is None and not self._sources)
            else (key if key is not None else self._selected_source_id())
        )
        if target is not None and target not in self._sources:
            self._set_error(self._source_error, "Выберите сохранённый источник 1С.")
            return
        values = self._sources.get(target, {}) if target is not None else {}
        if not isinstance(values, dict):
            self._set_error(self._source_error, "Источник 1С повреждён.")
            return
        self._editing_source = target
        self._source_form_pending = self._pending.copy()
        for field, value in (
            (self._source_title_edit, str(values.get("title", ""))),
            (self._source_url, str(values.get("url", ""))),
            (self._source_timezone, str(values.get("timezone", ""))),
            (self._source_user, ""),
            (self._source_password, ""),
        ):
            blocked = field.blockSignals(True)
            field.setText(value)
            field.blockSignals(blocked)
        self._source_id_view.setText(
            target if target is not None else "Будет назначен автоматически"
        )
        self._source_form_checked = False
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
        self._source_form.show()
        self._source_list.setEnabled(False)
        self._update_actions_enabled()
        self._source_url.setFocus()

    def _cancel_source(self) -> None:
        self._source_password.clear()
        self._source_form.hide()
        self._editing_source = None
        if self._source_form_pending is not None:
            self._pending = self._source_form_pending
            self._source_form_pending = None
        self._source_form_checked = False
        self._source_list.setEnabled(True)
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
        self._source_selected()
        self._update_actions_enabled()

    def _secret_ref(self, value: str, previous: object) -> str:
        if not value.strip():
            if not isinstance(previous, str) or not previous:
                raise ValueError("Укажите учётные данные.")
            return previous
        if isinstance(previous, str) and previous in self._pending:
            self._pending[previous] = value
            return previous
        key = f"vault_{uuid4().hex}"
        self._pending[key] = value
        return key

    def _source_edited(self) -> None:
        self._mark_form_edited("source")
        self._source_form_checked = False
        self._connection_result.setText("Введённые данные ещё не проверены.")
        self._update_setup_route()

    def _source_candidate(self, target: str | None) -> dict[str, Any]:
        publication_address(self._source_url.text())
        previous = self._sources.get(target, {}) if target is not None else {}
        if not isinstance(previous, dict):
            previous = {}
        candidate: dict[str, Any] = {
            "url": self._source_url.text().strip(),
            "username_env": self._secret_ref(
                self._source_user.text().strip(), previous.get("username_env")
            ),
            "password_env": self._secret_ref(
                self._source_password.text(), previous.get("password_env")
            ),
        }
        if title := self._source_title_edit.text().strip():
            candidate["title"] = title
        if timezone := self._source_timezone.text().strip():
            candidate["timezone"] = timezone
        return candidate

    @staticmethod
    def _source_transport_signature(entry: object) -> tuple[object, ...]:
        if not isinstance(entry, dict):
            return ()
        return (
            entry.get("url"),
            entry.get("timezone"),
            entry.get("username_env"),
            entry.get("password_env"),
        )

    def _material_url_change(
        self, target: str | None, candidate: Mapping[str, object]
    ) -> bool:
        if target is None:
            return False
        old = self._sources.get(target)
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
        before = self._pending.copy()
        editing = not self._source_form.isHidden()
        target = self._editing_source if editing else self._selected_source_id()
        try:
            if editing:
                source = load_source(self._source_candidate(target))
            elif target is not None and isinstance(self._sources.get(target), dict):
                source = load_source(self._sources[target])
            else:
                raise ValueError("Выберите источник 1С.")
            get_secret = self._snapshot_secrets()
        except ValueError as error:
            self._pending = before
            self._set_error(self._source_error, str(error))
            return
        finally:
            self._pending = before
        self._source_form_checked = False
        if not editing and target is not None:
            self._source_checked.discard(target)
            self._source_results[target] = "Проверяем доступ к 1С…"
            self._record_check("source", target, ScaleMapCheckStatus.PENDING)
        self._connection_result.setText("Проверяем доступ к 1С…")
        self._update_setup_route()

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
                    self._source_checked.add(target)
                    self._source_results[target] = message
                    self._record_check("source", target, ScaleMapCheckStatus.PASSED)
            self._connection_result.setText(message)
            self._update_setup_route()
            self._status.clear()

        def failed() -> None:
            if editing:
                self._source_form_checked = False
                message = "Проверка подключения не пройдена."
            else:
                message = "Проверка подключения не пройдена."
                if target is not None:
                    self._source_checked.discard(target)
                    self._source_results[target] = message
                    self._record_check(
                        "source",
                        target,
                        ScaleMapCheckStatus.FAILED,
                        message,
                    )
            self._connection_result.setText(message)
            self._update_setup_route()

        self._start_read(
            "Проверка подключения…",
            lambda _trace: asyncio.run(read()),
            checked,
            error_label=self._source_error,
            on_failure=failed,
        )

    def _save_source(self) -> None:
        before = self._pending.copy()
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
            self._persist(sources={**self._sources, key: candidate})
        except (OSError, ValueError) as error:
            self._pending = before
            self._set_error(self._source_error, describe_error(error))
            return
        self._source_form_pending = None
        self._source_password.clear()
        self._source_form.hide()
        self._editing_source = None
        self._source_list.setEnabled(True)
        if checked:
            self._source_checked.add(key)
            self._source_results[key] = "1С отвечает. OData доступен."
            self._record_check("source", key, ScaleMapCheckStatus.PASSED)
        elif key not in self._source_checked:
            self._source_results[key] = "Сохранённое подключение ещё не проверено."
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
        self._saved("Подключение сохранено.")
        self._select_key(self._source_list, key)
        self._source_selected()

    def _remove_source(self) -> None:
        if self._form_open():
            self._set_error(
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
            self._set_error(
                self._source_error,
                f"Источник «{self._source_title(key)}» используется "
                f"{'; '.join(parts)}. Сначала перенесите их на другой "
                "источник, затем удалите источник.",
            )
            return
        if not self._confirm_removal(
            f"Удалить источник «{self._source_title(key)}» из программы?"
        ):
            return
        try:
            self._persist(
                sources={
                    name: entry for name, entry in self._sources.items() if name != key
                }
            )
        except (OSError, ValueError) as error:
            self._set_error(self._source_error, describe_error(error))
            return
        self._source_checked.discard(key)
        self._source_results.pop(key, None)
        self._set_error(self._source_error, "")
        remaining = next(iter(self._sources), None)
        self._refresh_sources(remaining)
        self._saved("Источник 1С удалён.")

    def _fill_profile_mappings(self, source_id: object, current: object = "") -> None:
        source_id = source_id if isinstance(source_id, str) else ""
        mapping_ids = (
            self._mapping_ids_for_source(source_id)
            if source_id in self._sources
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
                    self._mapping_title(mapping_id), mapping_id
                )
            index = self._profile_mapping.findData(selected)
            self._profile_mapping.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self._profile_mapping.blockSignals(blocked)

    def _populate_profile_mapping_preview(
        self, source_id: object, mapping_id: object
    ) -> None:
        mapping = (
            self._mappings.get(mapping_id) if isinstance(mapping_id, str) else None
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
                {"source": source_id, "mapping": mapping_id}, self._mappings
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
        self._mark_form_edited("profile")
        source_id = self._profile_source.currentData()
        self._fill_profile_mappings(source_id, "")
        self._populate_profile_mapping_preview(
            source_id, self._profile_mapping.currentData()
        )
        self._update_actions_enabled()

    def _profile_mapping_changed(self) -> None:
        self._mark_form_edited("profile")
        self._populate_profile_mapping_preview(
            self._profile_source.currentData(),
            self._profile_mapping.currentData(),
        )
        self._update_actions_enabled()

    def _open_profile_form(self, key: str | None) -> None:
        if not self._profile_form.isHidden():
            if key == self._editing_profile:
                target = (
                    self._profile_id if key is None else self._profile_edits["filter"]
                )
                target.setFocus()
            else:
                self._set_error(
                    self._profile_error,
                    "Сначала сохраните или закройте текущую форму.",
                )
            return
        if self._form_open():
            self._set_error(
                self._profile_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        display: dict[str, object] = {}
        try:
            if key is not None:
                business = dict(section(self._profiles.get(key, {}), "Профиль"))
                resolved = resolve_profile(business, self._mappings)
                display = dict(resolved)
                prices = display.get("prices")
                if isinstance(prices, dict):
                    display.update(
                        {f"prices_{name}": value for name, value in prices.items()}
                    )
            self._profile_price_policies.load(display)
        except ValueError as error:
            self._set_error(self._profile_error, str(error))
            return
        self._editing_profile = key
        is_new = key is None
        self._profile_id_label.setVisible(is_new)
        self._profile_id.setVisible(is_new)
        self._profile_id.clear()
        current_source = (
            self._profile_source_key(key)
            if key is not None
            else (next(iter(self._sources)) if len(self._sources) == 1 else "")
        )
        blocked = self._profile_source.blockSignals(True)
        try:
            self._profile_source.clear()
            self._profile_source.addItem("Выберите источник 1С", "")
            for source_id in self._sources:
                self._profile_source.addItem(self._source_summary(source_id), source_id)
            index = self._profile_source.findData(current_source)
            self._profile_source.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self._profile_source.blockSignals(blocked)
        current_mapping = self._profile_mapping_key(key) if key is not None else ""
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
        self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._profile_form.show()
        self._update_actions_enabled()
        target = self._profile_id if is_new else self._profile_edits["filter"]
        target.setFocus()

    def _cancel_profile(self) -> None:
        self._profile_form.hide()
        self._editing_profile = None
        self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._update_actions_enabled()

    def _save_profile(self) -> None:
        key = self._editing_profile
        raw = {field: edit.text() for field, edit in self._profile_edits.items()}
        try:
            name = key or self._new_id(self._profile_id.text(), self._profiles)
            if key is not None:
                source_id = self._profile_source_key(key)
                mapping_id = self._profile_mapping_key(key)
                candidate = deepcopy(
                    dict(section(self._profiles.get(name, {}), "Ассортимент"))
                )
                old_profile: dict[str, object] = deepcopy(candidate)
            else:
                source_id = self._profile_source.currentData()
                mapping_id = self._profile_mapping.currentData()
                candidate = {"source": source_id}
                old_profile = {}
            if not isinstance(source_id, str) or source_id not in self._sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            mapping = (
                self._mappings.get(mapping_id) if isinstance(mapping_id, str) else None
            )
            if not isinstance(mapping, Mapping):
                raise ValueError("Выберите сопоставление полей 1С для ассортимента.")
            if mapping.get("source") != source_id:
                raise ValueError(
                    "Сопоставление полей 1С относится к другому источнику. "
                    "Выберите сопоставление выбранного источника."
                )
            candidate["source"] = source_id
            candidate["mapping"] = mapping_id
            for field in ("filter", "long_names"):
                value = raw.get(field, "").strip()
                if value:
                    candidate[field] = value
                else:
                    candidate.pop(field, None)
            prices = candidate.get("prices")
            prices = dict(prices) if isinstance(prices, dict) else {}
            price_filter = raw.get("prices_filter", "").strip()
            if price_filter:
                prices["filter"] = price_filter
            else:
                prices.pop("filter", None)
            if prices:
                candidate["prices"] = prices
            else:
                candidate.pop("prices", None)
            old_resolved = (
                resolve_profile(old_profile, self._mappings) if old_profile else {}
            )
            new_resolved = resolve_profile(candidate, self._mappings)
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
            resolve_profile(candidate, self._mappings)
            self._persist(profiles={**self._profiles, name: candidate})
        except (OSError, ValueError) as error:
            self._set_error(self._profile_error, describe_error(error))
            return
        self._profile_form.hide()
        self._editing_profile = None
        self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._saved("Ассортимент сохранён.")
        self._select_key(self._profile_list, name)

    def _open_mapping_in_source(
        self,
        source_id: object,
        mapping_id: object,
        *,
        error_label: QLabel | None = None,
    ) -> bool:
        error_label = error_label if error_label is not None else self._operation_error
        if self._running:
            return False
        if not isinstance(source_id, str) or source_id not in self._sources:
            self._set_error(
                error_label,
                "Источник 1С выбранного ассортимента не найден. "
                "Проверьте настройки источника на вкладке «1С».",
            )
            return False
        if self._mapping_dialog is not None:
            self._set_error(
                self._mapping_error,
                "Сначала сохраните или закройте открытое сопоставление полей.",
            )
            return False
        if not self._source_form.isHidden():
            self._set_error(
                self._source_error,
                "Сначала сохраните или закройте форму подключения 1С.",
            )
            return False
        self._set_error(error_label, "")
        self._set_error(self._mapping_error, "")
        self._tabs.setCurrentIndex(self._source_tab)
        self._select_key(self._source_list, source_id)
        if self._selected_source_id() != source_id:
            self._refresh_sources(source_id)
        wanted = mapping_id if isinstance(mapping_id, str) else ""
        mapping_exists = (
            bool(wanted)
            and wanted in self._mapping_ids_for_source(source_id)
            and isinstance(self._mappings.get(wanted), Mapping)
        )
        self._refresh_mappings(wanted if mapping_exists else "")
        if wanted and not mapping_exists:
            self._set_error(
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
        self._update_actions_enabled()
        return mapping_exists if wanted else True

    def _open_selected_profile_source(self) -> None:
        if not self._profile_open_source.isEnabled():
            return
        key = self._selected_key(self._profile_list)
        if key is None or key not in self._profiles:
            return
        self._open_mapping_in_source(
            self._profile_source_key(key), self._profile_mapping_key(key)
        )

    def _open_form_profile_source(self) -> None:
        if self._profile_form.isHidden():
            return
        self._open_mapping_in_source(
            self._profile_source.currentData(),
            self._profile_mapping.currentData(),
            error_label=self._profile_error,
        )

    def _open_wizard_source(self) -> None:
        if self._wizard.isHidden():
            return
        self._open_mapping_in_source(self._wizard_source, self._wizard_mapping)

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
        current = self._profile_source_key(key)
        current_mapping = self._profile_mapping_key(key)
        chosen = self._choose_source("Сменить источник 1С", current)
        if chosen is None:
            return
        if chosen not in self._sources:
            return
        mapping_ids = self._mapping_ids_for_source(chosen)
        if not mapping_ids:
            self._status.setText(
                f"Для источника «{self._source_title(chosen)}» сначала создайте "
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
            profile = deepcopy(section(self._profiles[key], key))
            base = f"{self._profile_title(key)} — копия"
            used = {self._profile_title(name).casefold() for name in self._profiles}
            title = base
            suffix = 2
            while title.casefold() in used:
                title = f"{base} {suffix}"
                suffix += 1
            name = f"assortment_{uuid4().hex}"
            self._persist(
                profiles={**self._profiles, name: {**profile, "title": title}}
            )
        except (OSError, ValueError) as error:
            self._set_error(self._profile_error, describe_error(error))
            return
        self._set_error(self._profile_error, "")
        self._saved("Копия сохранена. Проверьте её товары перед назначением на весы.")
        self._select_key(self._profile_list, name)

    def _edit_profile_fields(self) -> None:
        key = self._selected_key(self._profile_list)
        if key is not None:
            self._open_profile_form(key)

    def _remove_profile(self) -> None:
        if self._form_open():
            self._set_error(
                self._profile_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_key(self._profile_list)
        if key is None:
            return
        assigned = False
        for entry in self._scales.values():
            scale = entry if isinstance(entry, dict) else {}
            if scale.get("profile") == key:
                assigned = True
                break
        if assigned:
            self._set_error(self._profile_error, "Этот ассортимент назначен весам.")
            return
        if not self._confirm_removal("Удалить выбранный ассортимент из программы?"):
            return
        try:
            self._persist(
                profiles={
                    name: profile
                    for name, profile in self._profiles.items()
                    if name != key
                }
            )
        except (OSError, ValueError) as error:
            self._set_error(self._profile_error, describe_error(error))
            return
        if self._editing_profile == key:
            self._profile_form.hide()
            self._editing_profile = None
            self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._saved("Ассортимент удалён из программы.")

    def _open_scale_form(self, key: str | None) -> None:
        if not self._profiles:
            self._set_error(self._scale_error, "Сначала создайте ассортимент.")
            return
        if self._form_open() and self._scale_form.isHidden():
            self._set_error(
                self._scale_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        if not self._scale_form.isHidden():
            if key == self._editing_scale:
                self._scale_edits["name"].setFocus()
            else:
                self._set_error(
                    self._scale_error,
                    "Сначала сохраните или закройте текущую форму.",
                )
            return
        try:
            old = section(self._scales[key], key) if key else {}
        except ValueError as error:
            self._set_error(self._scale_error, str(error))
            return
        values: dict[str, Any] = {
            "port": 1111,
            "local_port": 0,
            "timeout": 1.0,
            "transport": ScaleTransport.UDP.value,
            "batch_upload": False,
            "fast_load": False,
            "lookup_new_plu_only": False,
            "udp_read_retries": DEFAULT_UDP_READ_RETRIES,
            "upload_descriptions": False,
            "upload_shelf_life": True,
            "verify_item_code": True,
            "verify_plu": True,
            "verify_messages": True,
            "profile": next(iter(self._profiles)) if len(self._profiles) == 1 else "",
            **old,
        }
        values["enabled"] = "Да" if old.get("enabled", True) else "Нет"
        self._editing_scale = key
        self._scale_diagnostics.hide()
        self._scale_transport.setCurrentIndex(
            self._scale_transport.findData(values["transport"])
        )
        for field, edit in self._scale_edits.items():
            edit.setText(str(values.get(field, "")))
        self._scale_profile.clear()
        self._scale_profile.addItem("Выберите ассортимент", "")
        for profile in self._profiles:
            self._scale_profile.addItem(self._profile_title(profile), profile)
        self._scale_profile.setCurrentIndex(
            max(0, self._scale_profile.findData(values["profile"]))
        )
        self._scale_enabled.setCurrentText(str(values["enabled"]))
        self._scale_batch.setChecked(values["batch_upload"] is True)
        self._scale_fast_load.setChecked(values["fast_load"] is True)
        self._scale_fast_load_warning.setVisible(self._scale_fast_load.isChecked())
        self._scale_upload_descriptions.setChecked(
            values.get("upload_descriptions") is True
        )
        self._scale_upload_shelf_life.setChecked(
            values.get("upload_shelf_life", True) is True
        )
        self._scale_lookup_new_only.setChecked(values["lookup_new_plu_only"] is True)
        verify_item_code = values.get("verify_item_code", True) is True
        self._scale_verify_item_code.setChecked(verify_item_code)
        self._scale_lookup_new_only.setEnabled(verify_item_code)
        self._scale_verify_plu.setChecked(values.get("verify_plu", True) is True)
        self._scale_verify_messages.setChecked(
            values.get("verify_messages", True) is True
        )
        self._scale_verify_messages.setEnabled(
            self._scale_upload_descriptions.isChecked()
        )
        retries_index = self._scale_udp_read_retries.findData(
            values["udp_read_retries"]
        )
        self._scale_udp_read_retries.setCurrentIndex(
            retries_index if retries_index >= 0 else DEFAULT_UDP_READ_RETRIES
        )
        self._scale_udp_read_retries.setEnabled(
            self._scale_transport.currentData() == ScaleTransport.UDP.value
        )
        self._scale_password.clear()
        self._scale_advanced_button.setChecked(False)
        self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._scale_form.show()
        self._update_actions_enabled()
        name_edit = self._scale_edits["name"]
        name_edit.setFocus()
        QTimer.singleShot(
            0,
            name_edit,
            lambda: self._scales_scroll.ensureWidgetVisible(name_edit, 0, 72),
        )

    def _cancel_scale(self) -> None:
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._update_actions_enabled()

    def _save_scale(self) -> None:
        key = self._editing_scale
        try:
            old = section(self._scales[key], key) if key else {}
        except ValueError as error:
            self._set_error(self._scale_error, str(error))
            return
        raw = {field: edit.text() for field, edit in self._scale_edits.items()}
        raw["profile"] = self._scale_profile.currentData()
        raw["enabled"] = self._scale_enabled.currentText()
        before = self._pending.copy()
        try:
            transport = self._scale_transport.currentData()
            if transport not in SCALE_TRANSPORT_NAMES:
                raise ValueError("Выберите способ связи.")
            if raw["profile"] not in self._profiles:
                raise ValueError("Выберите ассортимент.")
            name = key or f"scale_{uuid4().hex}"
            password = self._scale_password.text()
            if password and (
                len(password) > 4 or not password.isascii() or not password.isdecimal()
            ):
                raise ValueError(
                    "Пароль весов должен содержать от одной до четырёх цифр."
                )
            timeout_text = raw.get("timeout", "").strip() or "1.0"
            try:
                timeout = float(timeout_text.replace(",", "."))
            except ValueError:
                self._scale_advanced_button.setChecked(True)
                raise ValueError(
                    "Таймаут ответа весов должен быть числом секунд."
                ) from None
            if not 0.001 <= timeout <= 65.535:
                self._scale_advanced_button.setChecked(True)
                raise ValueError(
                    "Таймаут ответа весов должен быть от 0.001 до 65.535 секунд."
                )
            try:
                bounded_integer(raw["local_port"], "Локальный порт", 65535, minimum=0)
            except ValueError:
                self._scale_advanced_button.setChecked(True)
                raise
            entry: dict[str, Any] = {
                **old,
                **raw,
                "transport": transport,
                "timeout": timeout,
                "enabled": raw["enabled"] == "Да",
                "batch_upload": self._scale_batch.isChecked(),
                "fast_load": self._scale_fast_load.isChecked(),
                "lookup_new_plu_only": self._scale_lookup_new_only.isChecked(),
                "verify_item_code": self._scale_verify_item_code.isChecked(),
                "verify_plu": self._scale_verify_plu.isChecked(),
                "verify_messages": self._scale_verify_messages.isChecked(),
                "udp_read_retries": self._scale_udp_read_retries.currentData(),
                "upload_descriptions": self._scale_upload_descriptions.isChecked(),
                "upload_shelf_life": self._scale_upload_shelf_life.isChecked(),
                "password_env": self._secret_ref(password, old.get("password_env")),
            }
            load_scale(name, entry, self._profiles)
            self._persist(scales={**self._scales, name: entry})
        except (OSError, ValueError) as error:
            self._pending = before
            self._set_error(self._scale_error, describe_error(error))
            return
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._saved("Весы сохранены.")
        self._select_key(self._scale_list, name)

    def _edit_scale(self) -> None:
        key = self._selected_key(self._scale_list)
        if key is not None:
            self._open_scale_form(key)

    def _remove_scale(self) -> None:
        if self._form_open():
            self._set_error(
                self._scale_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_key(self._scale_list)
        if key is None:
            return
        if not self._confirm_removal("Удалить выбранные весы из программы?"):
            return
        try:
            self._persist(
                scales={
                    name: scale for name, scale in self._scales.items() if name != key
                },
                scale_groups=self._scale_groups_without(key),
            )
        except (OSError, ValueError) as error:
            self._set_error(self._scale_error, describe_error(error))
            return
        if self._editing_scale == key:
            self._scale_form.hide()
            self._editing_scale = None
            self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._saved("Весы удалены из программы.")

    def _scale_groups_without(self, key: str) -> dict[str, Any]:
        groups: dict[str, Any] = {}
        for group_key, entry in self._scale_groups.items():
            if isinstance(entry, dict):
                members = entry.get("members")
                if isinstance(members, list):
                    entry = {
                        **entry,
                        "members": [member for member in members if member != key],
                    }
            groups[group_key] = entry
        return groups

    def _confirm_removal(self, text: str) -> bool:
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return (
            QMessageBox.question(self, "Подтвердите удаление", text, yes | no, no)
            == yes
        )

    def _read_settings_for_scale(self, key: str) -> Settings | None:
        try:
            entry = section(self._scales[key], key)
            return parse_settings(
                {
                    "sources": self._sources,
                    "mappings": self._mappings,
                    "profiles": self._profiles,
                    "scales": {key: {**entry, "enabled": True}},
                }
            )
        except (KeyError, ValueError) as error:
            self._set_error(self._scale_error, describe_error(error))
            return None

    def _selected_diagnostic_scale(self) -> Scale | None:
        key = self._selected_key(self._scale_list)
        if key is None or (settings := self._read_settings_for_scale(key)) is None:
            return None
        return settings.scales[key]

    def _run_write_plan(self) -> None:
        if not self._scale_plan.isEnabled():
            return
        key = self._selected_key(self._scale_list)
        if key is None or (settings := self._read_settings_for_scale(key)) is None:
            return
        scale = settings.scales[key]
        get_secret = self._snapshot_secrets()

        def read(_: Trace) -> list[ScalePlanOutcome]:
            return plan_scales(
                settings,
                [key],
                get_secret,
                diagnostics_directory=self.storage.path.parent,
            )

        def show(results: list[ScalePlanOutcome]) -> None:
            (outcome,) = results
            self._write_plan_output.setPlainText(format_write_plan(outcome))
            self._status.setText(
                "План записи не построен."
                if outcome.error
                else "Данные на весах не изменились."
            )
            self._write_plan_dialog.open()

        self._start_read(
            f"{scale.name}: сверяем товары и цены без записи…",
            read,
            show,
            error_label=self._scale_error,
            transport=scale.transport.value,
        )

    def _check_selected_scale(self) -> None:
        key = self._selected_key(self._scale_list)
        scale = self._selected_diagnostic_scale()
        if key is None or scale is None:
            return
        get_secret = self._snapshot_secrets()

        def read(trace: Trace) -> int:
            with operation_lock("exchange"):
                return check_scale(scale, get_secret(scale.password_env), trace=trace)

        def show(capacity: int) -> None:
            self._checked_scales.add(key)
            self._record_check("scale", key, ScaleMapCheckStatus.PASSED)
            self._update_actions_enabled()
            self._status.setText(
                f"{scale.name}: на связи, вместимость — {capacity} ПЛУ."
            )

        def failed() -> None:
            self._checked_scales.discard(key)
            self._record_check(
                "scale",
                key,
                ScaleMapCheckStatus.FAILED,
                self._scale_error.text() or "Проверка не пройдена",
            )
            self._update_actions_enabled()

        self._checked_scales.discard(key)
        self._record_check("scale", key, ScaleMapCheckStatus.PENDING)
        self._update_actions_enabled()
        self._start_read(
            "Проверка связи с весами…",
            read,
            show,
            error_label=self._scale_error,
            on_failure=failed,
            transport=scale.transport.value,
        )

    def _confirm_control_label(self) -> None:
        key = self._selected_key(self._scale_list)
        if not self._label_check.isEnabled() or key is None:
            return
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if (
            QMessageBox.question(
                self,
                "Подтверждение контрольной этикетки",
                "Программа не печатает этикетки. Выгрузите тестовый ассортимент "
                "обычной кнопкой, затем напечатайте этикетку на выбранных весах. "
                "Сверьте название и цену за кг, отсканируйте этикетку на кассе и "
                "проверьте, что распознан тот же товар.\n\n"
                "Вы выполнили эту проверку для выбранных весов?",
                yes | no,
                no,
            )
            == yes
        ):
            self._checked_labels.add(key)
            self._record_check("label", key, ScaleMapCheckStatus.PASSED)
            self._update_setup_route()
            self._status.setText("Контрольная этикетка отмечена как проверенная.")

    def _open_scale_diagnostics(self) -> None:
        scale = self._selected_diagnostic_scale()
        if scale is None:
            return
        transport = SCALE_TRANSPORT_NAMES[scale.transport.value]
        self._diagnostic_target.setText(
            f"{scale.name} · {transport}. Укажите существующий ПЛУ: программа "
            "прочитает запись на весах и подготовит отчёт. Данные не изменятся."
        )
        self._diagnostic_output.clear()
        self._diagnostic_copy.setEnabled(False)
        self._scale_diagnostics.show()
        self._diagnostic_plu.setFocus()

    def _run_scale_diagnostics(self) -> None:
        scale = self._selected_diagnostic_scale()
        if scale is None:
            return
        try:
            plu = bounded_integer(self._diagnostic_plu.text().strip(), "ПЛУ", 65535)
        except ValueError as error:
            self._set_error(self._scale_error, str(error))
            return
        get_secret = self._snapshot_secrets()
        self._diagnostic_output.clear()
        self._diagnostic_copy.setEnabled(False)

        def read(trace: Trace) -> str:
            trace.note(
                f"Порт весов: {scale.port}. Локальный порт: {scale.local_port or 'авто'}.",
                plu=plu,
            )
            with operation_lock("exchange"):
                return diagnose_scale(
                    scale, get_secret(scale.password_env), plu, trace=trace
                )

        def show(text: str) -> None:
            self._scale_report = self._last_report
            self._diagnostic_output.setPlainText(text)
            self._diagnostic_copy.setEnabled(bool(self._scale_report))
            self._status.clear()

        self._start_read(
            "Диагностика связи с весами…",
            read,
            show,
            error_label=self._scale_error,
            on_failure=lambda: show("Диагностика прервана. См. сообщение об ошибке."),
            transport=scale.transport.value,
        )

    @staticmethod
    def _new_id(value: str, entries: dict[str, Any]) -> str:
        key = value.strip()
        if not key.isidentifier() or key in entries:
            raise ValueError(
                "Укажите уникальный идентификатор из букв, цифр и подчёркиваний; "
                "он не должен начинаться с цифры."
            )
        return key

    def _mark_form_edited(self, form: str) -> None:
        self._edited_forms.add(form)

    def _form_open(self) -> bool:
        return not (
            self._source_form.isHidden()
            and self._profile_form.isHidden()
            and self._scale_form.isHidden()
            and self._wizard.isHidden()
            and self._mapping_dialog is None
        )

    def _update_actions_enabled(self) -> None:
        form_open = self._form_open()
        enabled = self._unlocked and not self._running and not form_open
        has_source = bool(self._sources)
        selected_source = self._selected_source_id() is not None
        selected_mapping = self._selected_mapping_id() is not None
        profile_key = self._selected_key(self._profile_list)
        has_profile = profile_key is not None
        profile_source_ready = has_profile and self._profile_source_available(
            profile_key or ""
        )
        profile_source_id = (
            self._profile_source_key(profile_key) if profile_key is not None else ""
        )
        can_rebind = has_profile and (
            len(self._sources) > 1
            or len(self._mapping_ids_for_source(profile_source_id)) > 1
        )
        self._preview_button.setEnabled(enabled and profile_source_ready)
        self._metadata_button.setEnabled(enabled and selected_source)
        self._profile_wizard_button.setEnabled(enabled and has_source)
        self._profile_wizard_button.setToolTip(
            "" if has_source else "Сначала сохраните источник 1С."
        )
        self._profile_edit_button.setEnabled(enabled and profile_source_ready)
        profile_source_exists = has_profile and profile_source_id in self._sources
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
            and self._unlocked
            and not self._running
            and isinstance(manual_source, str)
            and manual_source in self._sources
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
        self._issue_recovery.setEnabled(enabled)
        self._export_button.setEnabled(enabled and has_source)
        self._import_button.setEnabled(enabled and not self.dirty)
        self._map_button.setEnabled(enabled and not self.dirty)
        self._source_button.setVisible(self._source_form.isHidden())
        self._source_button.setEnabled(
            enabled and (selected_source or not self._sources)
        )
        self._source_add.setVisible(self._source_form.isHidden())
        self._source_add.setEnabled(enabled and has_source)
        self._source_delete.setVisible(self._source_form.isHidden())
        self._source_delete.setEnabled(enabled and selected_source)
        self._source_list.setEnabled(
            self._unlocked and not self._running and self._source_form.isHidden()
        )
        self._mapping_list.setEnabled(
            self._unlocked and not self._running and self._source_form.isHidden()
        )
        self._mapping_add.setEnabled(
            enabled and selected_source and self._source_form.isHidden()
        )
        self._mapping_edit.setEnabled(
            enabled and selected_mapping and self._source_form.isHidden()
        )
        self._mapping_delete.setEnabled(
            enabled and selected_mapping and self._source_form.isHidden()
        )
        self._profile_wizard_button.setVisible(self._profile_form.isHidden())
        self._scale_add.setVisible(self._scale_form.isHidden())
        self._scale_add.setEnabled(enabled and bool(self._profiles))
        self._scale_groups_button.setEnabled(enabled)
        scale_key = self._selected_key(self._scale_list)
        can_check = enabled and scale_key is not None
        self._scale_check.setEnabled(can_check)
        self._scale_plan.setEnabled(can_check and has_source)
        self._scale_diagnose.setEnabled(can_check)
        scale = self._scales.get(scale_key) if scale_key is not None else None
        self._label_check.setEnabled(
            enabled
            and scale_key in self._checked_scales
            and isinstance(scale, dict)
            and scale.get("enabled", True)
        )
        self._label_check.setToolTip(
            "Отметить, что пробная этикетка напечатана и проверена на кассе. "
            "Кнопка ничего не печатает и не записывает на весы."
            if self._label_check.isEnabled()
            else "Сначала выберите включённые весы и проверьте связь."
        )
        self._source_check.setEnabled(
            self._unlocked
            and not self._running
            and (selected_source or not self._source_form.isHidden())
        )
        self._updates_save.setEnabled(
            self._unlocked and not self._running and "updates" in self._edited_forms
        )
        self._auto_install.setEnabled(
            self._auto_install_available
            and self._background_updates.isChecked()
            and self._unlocked
            and not self._running
        )
        self._sync_wizard_controls()
        self._update_setup_route()

    def _update_setup_route(self) -> None:
        enabled_scales = {
            key
            for key, entry in self._scales.items()
            if isinstance(entry, dict) and entry.get("enabled", True)
        }
        configured_sources = {
            key
            for key, entry in self._sources.items()
            if isinstance(entry, dict) and str(entry.get("url", "")).strip()
        }

        def state(configured: bool, checked: bool) -> str:
            return (
                "Проверено"
                if checked and configured
                else "Сохранено"
                if configured
                else "Не настроено"
            )

        source = state(
            bool(configured_sources),
            bool(configured_sources) and configured_sources <= self._source_checked,
        )
        profiles = state(
            bool(self._profiles), self._profiles.keys() <= self._checked_profiles
        )
        scales = state(bool(enabled_scales), enabled_scales <= self._checked_scales)
        labels = (
            "Проверено"
            if enabled_scales and enabled_scales <= self._checked_labels
            else "Не проверено"
        )
        self._setup_route.setText(
            f"1С: {source} → Ассортимент: {profiles} → Весы: {scales} → "
            f"Контрольная этикетка: {labels}"
        )
        source_notes = ", ".join(
            f"{self._source_title(key)}: "
            f"{'проверен' if key in self._source_checked else 'не проверен'}"
            for key in configured_sources
        )
        self._setup_route.setToolTip(
            "Проверки относятся к текущему сеансу. Для ассортимента и весов "
            "статус «Проверено» означает, что проверены все сохранённые "
            "ассортименты и все включённые весы соответственно."
            + (f" Источники 1С — {source_notes}." if source_notes else "")
        )

    @staticmethod
    def _check_state(status: ScaleMapCheckStatus, message: str = "") -> str:
        return {
            ScaleMapCheckStatus.PASSED: "Проверено",
            ScaleMapCheckStatus.FAILED: message.strip() or "Ошибка проверки",
            ScaleMapCheckStatus.STALE: "Устарело",
            ScaleMapCheckStatus.PENDING: "Не проверялись",
        }[status]

    def _record_check(
        self,
        kind: str,
        key: str | None,
        status: ScaleMapCheckStatus,
        message: str = "",
        *,
        timestamp: str | None = None,
        state: str | None = None,
    ) -> None:
        if not isinstance(key, str) or not key:
            return
        mark_key = (kind, key)
        old = self._check_marks.get(mark_key)
        if timestamp is None:
            timestamp = ""
            if status is not ScaleMapCheckStatus.PENDING:
                timestamp = (
                    old[1]
                    if status is ScaleMapCheckStatus.STALE and old is not None
                    else datetime.now().strftime("%d.%m.%Y %H:%M:%S")
                )
        if state is None:
            state = self._check_state(status, message)
        self._check_marks[mark_key] = (status, timestamp, state)

    def _map_check(self, kind: str, key: str | None, title: str) -> ScaleMapCheck:
        mark = self._check_marks.get((kind, key)) if key else None
        passed = key is not None and (
            (kind == "source" and key in self._source_checked)
            or (kind == "profile" and key in self._checked_profiles)
            or (kind == "scale" and key in self._checked_scales)
            or (kind == "label" and key in self._checked_labels)
        )
        if mark is None or (
            passed
            and mark[0] in (ScaleMapCheckStatus.STALE, ScaleMapCheckStatus.PENDING)
        ):
            if passed:
                return ScaleMapCheck(
                    title, "Проверено", status=ScaleMapCheckStatus.PASSED
                )
            return ScaleMapCheck(
                title, "Не проверялись", status=ScaleMapCheckStatus.PENDING
            )
        status, timestamp, state = mark
        return ScaleMapCheck(title, state, timestamp, status=status)

    def _scale_map_checks(self) -> dict[str, tuple[ScaleMapCheck, ...]]:
        checks: dict[str, tuple[ScaleMapCheck, ...]] = {}
        for scale_id in self._scales:
            raw = self._scales.get(scale_id)
            profile_id: object = None
            mapping_id: object = None
            source_id: object = None
            if isinstance(raw, Mapping):
                profile_id = raw.get("profile")
                raw_profile = (
                    self._profiles.get(profile_id)
                    if isinstance(profile_id, str)
                    else None
                )
                if not isinstance(raw_profile, Mapping):
                    raw_profile = None
                if raw_profile is not None:
                    mapping_id = raw_profile.get("mapping")
                raw_mapping = (
                    self._mappings.get(mapping_id)
                    if isinstance(mapping_id, str)
                    else None
                )
                mapping_source = (
                    raw_mapping.get("source")
                    if isinstance(raw_mapping, Mapping)
                    else None
                )
                profile_source = (
                    raw_profile.get("source") if raw_profile is not None else None
                )
                source_id = mapping_source or profile_source
            checks[scale_id] = (
                self._map_check(
                    "source",
                    source_id if isinstance(source_id, str) else None,
                    "1С",
                ),
                self._map_check(
                    "mapping_sample",
                    mapping_id if isinstance(mapping_id, str) else None,
                    "Сопоставление полей",
                ),
                self._map_check(
                    "profile",
                    profile_id if isinstance(profile_id, str) else None,
                    "Ассортимент",
                ),
                self._map_check("scale", scale_id, "Весы"),
                self._map_check("label", scale_id, "Контрольная этикетка"),
            )
        return checks

    def _open_scale_map(self) -> None:
        if not self._map_button.isEnabled():
            return
        entries = scale_map_entries(
            self._sources,
            self._mappings,
            self._profiles,
            self._scales,
            self._scale_map_checks(),
        )
        choice = show_scale_map(entries, self)
        if choice is None:
            return
        scale_id = choice.entry.id
        raw_scale = self._scales.get(scale_id)
        if not isinstance(raw_scale, Mapping):
            return
        if choice.action is ScaleMapAction.PLAN:
            if choice.entry.enabled and raw_scale.get("enabled", True) is not False:
                self._tabs.setCurrentIndex(self._scales_tab)
                self._select_key(self._scale_list, scale_id)
                self._update_actions_enabled()
                self._run_write_plan()
            return
        if choice.action is ScaleMapAction.SCALE:
            self._tabs.setCurrentIndex(self._scales_tab)
            self._select_key(self._scale_list, scale_id)
            self._update_actions_enabled()
            return
        profile_id = raw_scale.get("profile")
        raw_profile = (
            self._profiles.get(profile_id) if isinstance(profile_id, str) else None
        )
        if not isinstance(raw_profile, Mapping):
            self._tabs.setCurrentIndex(self._scales_tab)
            self._select_key(self._scale_list, scale_id)
            self._update_actions_enabled()
            return
        if choice.action is ScaleMapAction.ASSORTMENT:
            self._tabs.setCurrentIndex(self._profiles_tab)
            self._select_key(self._profile_list, str(profile_id))
            self._update_actions_enabled()
            return
        mapping_id = raw_profile.get("mapping")
        raw_mapping = (
            self._mappings.get(mapping_id) if isinstance(mapping_id, str) else None
        )
        source_id = (
            raw_mapping.get("source") if isinstance(raw_mapping, Mapping) else None
        ) or raw_profile.get("source")
        if isinstance(source_id, str) and source_id in self._sources:
            self._tabs.setCurrentIndex(self._source_tab)
            self._select_key(self._source_list, source_id)
            self._update_actions_enabled()

    def _sync_wizard_controls(self) -> None:
        in_wizard = (
            self._tabs.currentIndex() == self._profiles_tab
            and not self._wizard.isHidden()
        )
        self._wizard.navigation.setVisible(in_wizard)
        self._wizard.navigation.setEnabled(not self._running)
        self._wizard.open_source.setEnabled(
            self._unlocked
            and not self._running
            and not self._wizard.isHidden()
            and isinstance(self._wizard_source, str)
            and self._wizard_source in self._sources
        )

    def _refresh(self) -> None:
        has_source = bool(self._sources)
        self._refresh_sources()
        self._source_button.setText(
            "Изменить подключение…" if self._sources else "Подключить 1С…"
        )
        self._profile_hint.setText(
            "Сначала добавьте источник 1С на вкладке «1С»."
            if not has_source
            else "Создайте первый ассортимент, чтобы назначить его весам."
            if not self._profiles
            else "Выберите ассортимент, чтобы посмотреть товары или изменить отбор."
        )
        self._scale_hint.setText(
            "Сначала создайте ассортимент на вкладке «Ассортимент»."
            if not self._profiles
            else "Добавьте весы и выберите, какой ассортимент на них выгружать."
            if not self._scales
            else "Выберите весы, чтобы проверить связь или изменить настройки."
        )
        profile_key = self._selected_key(self._profile_list)
        scale_key = self._selected_key(self._scale_list)

        self._profile_list.clear()
        for key in self._profiles:
            source_id = self._profile_source_key(key)
            source_note = (
                self._source_title(source_id)
                if source_id in self._sources
                else "источник не найден"
            )
            item = QListWidgetItem(f"{self._profile_title(key)} · {source_note}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setToolTip(f"Источник 1С: {source_note}")
            self._profile_list.addItem(item)

        self._scale_list.clear()
        for key, entry in self._scales.items():
            scale = entry if isinstance(entry, dict) else {}
            name = scale.get("name", key)
            state = "" if scale.get("enabled", True) else " (отключены)"
            if scale.get("enabled") is False:
                try:
                    load_scale(key, scale, self._profiles)
                except ValueError as error:
                    state = f" (отключены, требуется исправление: {error})"
            transport = str(scale.get("transport", ScaleTransport.UDP))
            mode = SCALE_TRANSPORT_NAMES.get(transport, "способ связи не выбран")
            batch = " · пакетный режим" if scale.get("batch_upload") is True else ""
            fast = " · быстрая загрузка" if scale.get("fast_load") is True else ""
            profile = self._profile_title(str(scale.get("profile", "")))
            item = QListWidgetItem(f"{name} · {profile} · {mode}{batch}{fast}{state}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            self._scale_list.addItem(item)

        if profile_key is not None:
            self._select_key(self._profile_list, profile_key)
        if scale_key is not None:
            self._select_key(self._scale_list, scale_key)
        self._update_actions_enabled()
        if not self._scale_groups_dialog.isHidden():
            self._refresh_scale_groups(self._editing_scale_group)

    def _profile_title(self, key: str) -> str:
        profile = self._profiles.get(key)
        return str(profile.get("title") or key) if isinstance(profile, dict) else key

    @staticmethod
    def _selected_key(listing: QListWidget) -> str | None:
        item = listing.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        return value if isinstance(value, str) else None

    @staticmethod
    def _select_key(listing: QListWidget, key: str) -> None:
        for row in range(listing.count()):
            item = listing.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == key:
                listing.setCurrentItem(item)
                return

    def _snapshot_secrets(self) -> SecretReader:
        pending = self._pending.copy()

        def get_secret(key: str) -> str:
            return pending[key] if key in pending else self.storage.get_secret(key)

        return get_secret

    def _choose_source(self, title: str, current: str | None) -> str | None:
        """Явный выбор источника. При нескольких источниках нет угадывания."""
        if not self._sources:
            return None
        if len(self._sources) == 1:
            return next(iter(self._sources))
        dialog = QDialog(self)
        dialog.setObjectName("sourceChoiceDialog")
        dialog.setWindowTitle(title)
        dialog.resize(460, 170)
        layout = QVBoxLayout(dialog)
        hint = QLabel(
            "Выберите источник 1С. Поля, товары и цены будут прочитаны именно из него."
        )
        hint.setWordWrap(True)
        hint.setObjectName("subtitle")
        layout.addWidget(hint)
        form = self._form()
        combo = QComboBox()
        combo.setObjectName("sourceChoice")
        combo.addItem("Выберите источник 1С", "")
        for source_id in self._sources:
            combo.addItem(self._source_summary(source_id), source_id)
        index = combo.findData(current) if current is not None else -1
        if index < 0 and len(self._sources) == 1:
            index = 1
        combo.setCurrentIndex(max(0, index))
        form.addRow("Источник 1С", combo)
        layout.addLayout(form)
        error = self._error_label()
        layout.addWidget(error)

        def submit() -> None:
            chosen = combo.currentData()
            if not isinstance(chosen, str) or chosen not in self._sources:
                self._set_error(error, "Выберите источник 1С.")
                return
            dialog.accept()

        layout.addWidget(self._form_buttons("Продолжить", submit, dialog.reject))
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        chosen = combo.currentData() if accepted else None
        dialog.deleteLater()
        return chosen if isinstance(chosen, str) else None

    @staticmethod
    def _retarget_existing(
        existing: Mapping[str, object],
        old_mapping: object = None,
        new_mapping: object = None,
    ) -> dict[str, object]:
        """Перенести правила и отборы, применимые в новом сопоставлении."""
        old_fields = old_mapping if isinstance(old_mapping, Mapping) else {}
        new_fields = new_mapping if isinstance(new_mapping, Mapping) else {}
        entity = old_fields.get("entity")
        keep_products = bool(entity) and entity == new_fields.get("entity")
        old_prices = old_fields.get("prices")
        new_prices = new_fields.get("prices")
        keep_price_filter = (
            isinstance(old_prices, Mapping)
            and isinstance(new_prices, Mapping)
            and old_prices.get("entity") == new_prices.get("entity")
        )
        fields = [
            "missing_price",
            "missing_sku",
            "upload_zero_price",
            "allow_zero_price",
            "long_names",
        ]
        if old_fields.get("exchange_rule") and old_fields.get(
            "exchange_rule"
        ) == new_fields.get("exchange_rule"):
            fields.append("multiple_sku")
        if keep_products:
            fields.extend(
                (
                    "filter",
                    "selected_products",
                    "excluded_products",
                    "product_groups",
                    "include_subgroups",
                )
            )
        if keep_price_filter:
            fields.append("price_kind_title")
        result = {key: deepcopy(existing[key]) for key in fields if key in existing}
        prices = existing.get("prices")
        if isinstance(prices, Mapping):
            price_fields = ["missing_kg_price", "wrong_unit_price"]
            if keep_price_filter:
                price_fields.append("filter")
            retained = {
                key: deepcopy(prices[key]) for key in price_fields if key in prices
            }
            if retained:
                result["prices"] = retained
        return result

    def _choose_mapping(
        self, source_id: str, title: str, current: str | None = None
    ) -> str | None:
        ids = self._mapping_ids_for_source(source_id)
        if not ids:
            return None
        if len(ids) == 1:
            return ids[0]
        labels = [self._mapping_title(key) for key in ids]
        if len(set(labels)) != len(labels):
            labels = [f"{self._mapping_title(key)} ({key})" for key in ids]
        index = ids.index(current) if current in ids else 0
        choice, accepted = QInputDialog.getItem(
            self, title, "Сопоставление полей 1С", labels, index, False
        )
        return ids[labels.index(choice)] if accepted and choice in labels else None

    def _start_wizard(
        self,
        key: str | None = None,
        *,
        source_id: str | None = None,
        mapping_id: str | None = None,
        retarget: bool = False,
    ) -> None:
        if not self._sources:
            self._tabs.setCurrentIndex(self._source_tab)
            self._open_source_form(None, new=True)
            self._status.setText(
                "Добавьте источник 1С, адрес и учётные данные, затем сохраните."
            )
            return
        existing: dict[str, object] | None = None
        if key is not None:
            try:
                existing = dict(section(self._profiles[key], "Ассортимент"))
            except (KeyError, ValueError) as error:
                self._set_error(self._operation_error, describe_error(error))
                return
            if source_id is None:
                source_id = self._profile_source_key(key)
        elif source_id is None:
            source_id = self._choose_source("Источник 1С для нового ассортимента", None)
            if source_id is None:
                return
        if source_id not in self._sources:
            self._set_error(
                self._operation_error,
                "Источник 1С не найден. Выберите другой источник для ассортимента.",
            )
            return
        mapping_ids = self._mapping_ids_for_source(source_id)
        if not mapping_ids:
            message = (
                f"Для источника «{self._source_title(source_id)}» сначала создайте "
                "сопоставление полей 1С."
            )
            if not self._wizard.isHidden():
                self._status.setText(message)
                self._set_error(self._operation_error, message)
                return
            self._tabs.setCurrentIndex(self._source_tab)
            self._status.setText(message)
            self._open_mapping_form(None, source_id=source_id)
            return
        if mapping_id is not None:
            if mapping_id not in mapping_ids:
                self._set_error(
                    self._operation_error,
                    "Сопоставление полей 1С относится к другому источнику.",
                )
                return
        elif key is not None and not retarget:
            mapping_id = self._profile_mapping_key(key)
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
                self._profile_mapping_key(key) if key is not None else None,
            )
        if mapping_id is None:
            return
        if retarget and key is not None:
            active_source = self._profile_source_key(key)
            active_mapping = self._profile_mapping_key(key)
            if not self._wizard.isHidden() and self._wizard_profile == key:
                active_source = self._wizard_source or active_source
                active_mapping = self._wizard_mapping or active_mapping
            if source_id == active_source and mapping_id == active_mapping:
                return
        try:
            source = load_source(self._sources[source_id])
            if key is not None and not retarget:
                flat = resolve_profile(existing or {}, self._mappings)
            else:
                flat = resolve_profile(
                    {"source": source_id, "mapping": mapping_id}, self._mappings
                )
                if flat.get("exchange_rule"):
                    flat["multiple_sku"] = "stop"
                if retarget and existing is not None:
                    old_mapping = (
                        self._mappings.get(self._profile_mapping_key(key) or "")
                        if key is not None and existing.get("source") == source_id
                        else None
                    )
                    preferences = self._retarget_existing(
                        existing, old_mapping, self._mappings[mapping_id]
                    )
                    old_prices = preferences.pop("prices", None)
                    flat.update(preferences)
                    if isinstance(old_prices, Mapping):
                        existing_prices = flat.get("prices")
                        if isinstance(existing_prices, Mapping):
                            prices = dict(existing_prices)
                            prices.update(old_prices)
                            flat["prices"] = prices
            flat["mapping_title"] = self._mapping_title(mapping_id)
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()
        notice = (
            "Источник или сопоставление полей изменены. Проверьте поля, товары и "
            "цены заново."
            if retarget
            else ""
        )

        async def read() -> PublishedSchema:
            async with open_source(source, get_secret) as infobase:
                return await discover_schema(infobase)

        self._start_read(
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
        used_names = {self._profile_title(profile) for profile in self._profiles}
        suffix = 2
        while name in used_names:
            name = f"Весовые товары {suffix}"
            suffix += 1
        can_change_source = (
            len(self._sources) > 1 or len(self._mapping_ids_for_source(source_id)) > 1
        )
        if key is not None:
            self._wizard.begin(
                schema,
                self._profile_title(key),
                existing=existing,
                source_id=source_id,
                source_title=self._source_title(source_id),
                can_change_source=can_change_source,
                fixed_mapping=True,
            )
        else:
            self._wizard.begin(
                schema,
                name,
                existing=existing,
                source_id=source_id,
                source_title=self._source_title(source_id),
                can_change_source=can_change_source,
                fixed_mapping=True,
            )
        self._wizard_mapping = mapping_id
        self._profile_standard.hide()
        self._wizard.show()
        self._tabs.setCurrentIndex(self._profiles_tab)
        self._profiles_scroll.verticalScrollBar().setValue(0)
        self._status.setText(notice)
        self._update_actions_enabled()

    def _change_wizard_source(self) -> None:
        if self._wizard.isHidden():
            return
        current_source = self._wizard_source
        current_mapping = self._wizard_mapping
        chosen = self._choose_source("Источник 1С ассортимента", current_source)
        if chosen is None or chosen not in self._sources:
            return
        if not self._mapping_ids_for_source(chosen):
            message = (
                f"Для источника «{self._source_title(chosen)}» сначала создайте "
                "сопоставление полей 1С."
            )
            self._status.setText(message)
            self._set_error(self._operation_error, message)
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
        self._set_error(self._operation_error, "")
        source_id = self._wizard_source
        mapping_id = self._wizard_mapping
        try:
            entity, name, odata_filter = self._wizard.product_query()
            group_ids, include_subgroups = self._wizard.product_groups.selection()
            if source_id is None or source_id not in self._sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self._sources[source_id])
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()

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
            self._status.setText(
                f"«{source_title}»: доступно товаров для выбора — {len(rows)}."
            )

        self._start_read(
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
        self._set_error(self._operation_error, "")
        source_id = self._wizard_source
        mapping_id = self._wizard_mapping
        try:
            entity, name = self._wizard.product_catalog()
            if source_id is None or source_id not in self._sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self._sources[source_id])
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()

        def loaded(rows: list[tuple[str, str]]) -> None:
            if (self._wizard_source, self._wizard_mapping) != (source_id, mapping_id):
                return
            try:
                if self._wizard.product_catalog() != (entity, name):
                    return
            except ValueError:
                return
            self._wizard.product_groups.show_groups(rows)
            self._status.setText(f"«{source_title}»: загружено групп — {len(rows)}.")

        self._start_read(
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
            if not isinstance(source_id, str) or source_id not in self._sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            source = load_source(self._sources[source_id])
            profile = self._current_wizard_profile(draft[1])
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        get_secret = self._snapshot_secrets()
        source_title = self._source_title(source_id)
        self._start_read(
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
        current = load_profile(resolve_profile(binding, self._mappings))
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
            self._set_error(
                self._operation_error,
                "Настройки ассортимента изменились во время проверки. "
                "Проверьте ассортимент заново.",
            )
            return
        self._wizard.show_review(draft, catalog)
        self._status.clear()
        QTimer.singleShot(0, self._scroll_to_review)

    def _scroll_to_review(self) -> None:
        if self._wizard.reviewed is not None:
            self._profiles_scroll.ensureWidgetVisible(self._wizard.agreed, 0, 12)

    def _confirm_wizard(self) -> None:
        reviewed = self._wizard.reviewed
        if reviewed is None or not self._wizard.agreed.isChecked():
            return
        title, profile = reviewed
        key = self._wizard_profile or f"assortment_{uuid4().hex}"
        try:
            source_id = profile.get("source")
            if not isinstance(source_id, str) or source_id not in self._sources:
                raise ValueError("Выберите источник 1С для ассортимента.")
            mapping_id = self._wizard_mapping
            mapping = (
                self._mappings.get(mapping_id) if isinstance(mapping_id, str) else None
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
                and self._profile_title(other).casefold() == title.strip().casefold()
                for other in self._profiles
            ):
                raise ValueError("Ассортимент с таким названием уже есть.")
            candidate = bind_profile(profile, mapping_id)
            candidate["source"] = source_id
            candidate["title"] = title.strip()
            candidate.pop("mapping_title", None)
            self._persist(profiles={**self._profiles, key: candidate})
        except (OSError, ValueError) as error:
            self._set_error(self._operation_error, str(error))
            return
        self._cancel_wizard()
        self._checked_profiles.add(key)
        self._record_check("profile", key, ScaleMapCheckStatus.PASSED)
        self._saved(
            f"Ассортимент сохранён для источника «{self._source_title(source_id)}». "
            "Его можно назначить на вкладке «Весы»."
        )
        self._select_key(self._profile_list, key)

    def _request_cancel_wizard(self) -> None:
        if self._wizard.has_changes:
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            if (
                QMessageBox.question(
                    self,
                    "Закрыть мастер",
                    "Отменить несохранённые изменения ассортимента?",
                    yes | no,
                    no,
                )
                != yes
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
        self._set_error(self._operation_error, "")
        self._status.clear()
        self._update_actions_enabled()

    def _read_metadata(self) -> None:
        self._set_error(self._operation_error, "")
        source_id = self._selected_source_id()
        try:
            if source_id is None or source_id not in self._sources:
                raise ValueError("Выберите источник 1С.")
            source = load_source(self._sources[source_id])
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        entity = self._metadata_entity.text()
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()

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

        self._start_read(
            f"Чтение метаданных «{source_title}»…",
            lambda _trace: asyncio.run(read()),
            lambda text: self._show_metadata(text, source_title),
        )

    def _show_metadata(self, text: str, source_title: str = "") -> None:
        self._status.setText(
            f"Метаданные прочитаны: {source_title}."
            if source_title
            else "Метаданные прочитаны."
        )
        self._metadata_box.setPlainText(text or "Нет опубликованных данных.")
        self._metadata_box.show()

    def _read_preview(self) -> None:
        self._set_error(self._operation_error, "")
        key = self._selected_key(self._profile_list)
        if key is None or key not in self._profiles:
            self._set_error(self._operation_error, "Выберите профиль товаров.")
            return
        source_id = self._profile_source_key(key)
        try:
            if source_id not in self._sources:
                raise ValueError(
                    f"У ассортимента «{self._profile_title(key)}» не найден "
                    f"источник 1С «{source_id}»."
                )
            source = load_source(self._sources[source_id])
            raw_profile = section(self._profiles[key], key)
            profile = load_profile(resolve_profile(raw_profile, self._mappings))
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        source_title = self._source_title(source_id)
        get_secret = self._snapshot_secrets()

        def show(catalog: CatalogResult) -> None:
            if self._profile_source_key(key) != source_id:
                return
            if catalog.products:
                self._checked_profiles.add(key)
                self._record_check("profile", key, ScaleMapCheckStatus.PASSED)
            else:
                self._record_check(
                    "profile",
                    key,
                    ScaleMapCheckStatus.FAILED,
                    "Товары не найдены",
                )
            self._update_setup_route()
            self._show_preview(catalog)

        def failed() -> None:
            if self._profile_source_key(key) != source_id:
                return
            self._checked_profiles.discard(key)
            self._record_check(
                "profile",
                key,
                ScaleMapCheckStatus.FAILED,
                self._operation_error.text() or "Проверка не пройдена",
            )
            self._update_setup_route()

        self._checked_profiles.discard(key)
        self._record_check("profile", key, ScaleMapCheckStatus.PENDING)
        self._update_setup_route()
        self._start_read(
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
        self._status.clear()

    def _start_read(
        self,
        status: str,
        operation: Callable[[Trace], Any],
        show: Callable[[Any], None],
        *,
        error_label: QLabel | None = None,
        on_failure: Callable[[], None] | None = None,
        transport: str | None = None,
    ) -> None:
        if self._running:
            return
        self._status.setText(status)
        self._set_error(self._operation_error, "")
        self._job_error = (
            error_label if error_label is not None else self._operation_error
        )
        self._set_error(self._job_error, "")
        self._on_failure = on_failure
        self._show_result = show
        self._last_report = ""
        self._report_button.setEnabled(False)
        self._set_running(True)
        try:
            self._job = self._executor.submit(
                self._run_traced_read, status, operation, transport
            )
        except RuntimeError as error:
            self._show_result = None
            self._set_running(False)
            self._show_read_error(describe_error(error))
            return
        self._timer.start()

    def _run_traced_read(
        self, status: str, operation: Callable[[Trace], Any], transport: str | None
    ) -> tuple[Any, str, Exception | None]:
        action = status.rstrip("…")
        trace = Trace(action, self.storage.path.parent, transport=transport)
        try:
            with trace, trace.step(action):
                result = operation(trace)
        except Exception as error:
            return None, trace.report, error
        return result, trace.report, None

    def _poll(self) -> None:
        job = self._job
        if job is None or not job.done():
            return
        self._timer.stop()
        self._job = None
        self._set_running(False)
        show = self._show_result
        self._show_result = None
        try:
            result, self._last_report, failure = job.result()
            self._report_button.setEnabled(bool(self._last_report))
            if failure is not None:
                raise failure
        except Timeout:
            self._show_read_error("Другая выгрузка или проверка весов уже выполняется.")
        except (*SOURCE_ERRORS, ScaleError) as error:
            self._show_read_error(describe_error(error))
        except Exception as error:
            self._show_read_error(unexpected_error("Проверка настроек", error))
        else:
            self._job_error = None
            self._on_failure = None
            if show is not None:
                show(result)

    def _show_read_error(self, message: str) -> None:
        self._status.setText("Проверка не пройдена.")
        self._set_error(
            self._job_error if self._job_error is not None else self._operation_error,
            message,
        )
        if self._on_failure is not None:
            self._on_failure()
        self._job_error = None
        self._on_failure = None

    def _set_running(self, running: bool) -> None:
        if self._running == running:
            return
        self._running = running
        self._tabs.setEnabled(not running)
        self._update_actions_enabled()
        self.busy_changed.emit(running)

    def _persist(
        self,
        *,
        reviewed_disabled: frozenset[str] = frozenset(),
        **changes: dict[str, Any],
    ) -> None:
        data: dict[str, Any] = {
            "sources": self._sources,
            "mappings": self._mappings,
            "profiles": self._profiles,
            "scales": self._scales,
            "scale_groups": self._scale_groups,
        }
        data.update(changes)
        storage_data = deepcopy(data)
        try:
            warning = self.storage.save(
                storage_data, self._pending, reviewed_disabled=reviewed_disabled
            )
        except (OSError, ValueError) as error:
            if CLEANUP_WARNING in getattr(error, "__notes__", ()):
                QMessageBox.warning(self, "Откат настроек", CLEANUP_WARNING)
            raise
        old_sources = self._sources
        old_mappings = self._mappings
        old_profiles = self._profiles
        old_scales = self._scales
        new_sources = storage_data["sources"]
        new_mappings = storage_data["mappings"]
        new_profiles = storage_data["profiles"]
        new_scales = storage_data["scales"]
        new_groups = storage_data["scale_groups"]

        changed_sources = {
            key
            for key, entry in new_sources.items()
            if key not in old_sources
            or self._source_transport_signature(old_sources.get(key))
            != self._source_transport_signature(entry)
        }
        changed_mappings = {
            key
            for key, entry in new_mappings.items()
            if key not in old_mappings or old_mappings[key] != entry
        }
        self._source_checked &= set(new_sources)
        self._source_checked -= changed_sources
        for key in list(self._source_results):
            if key not in new_sources:
                self._source_results.pop(key, None)
        for key in changed_sources:
            self._source_results[key] = "Сохранённое подключение ещё не проверено."

        def profile_ready(key: str) -> bool:
            entry = new_profiles.get(key)
            if not isinstance(entry, Mapping) or old_profiles.get(key) != entry:
                return False
            source_id = entry.get("source")
            source_id = (
                source_id.strip()
                if isinstance(source_id, str) and source_id.strip()
                else DEFAULT_SOURCE_ID
            )
            if source_id not in new_sources or source_id in changed_sources:
                return False
            mapping_id = entry.get("mapping")
            if not isinstance(mapping_id, str) or not mapping_id.strip():
                return False
            mapping_id = mapping_id.strip()
            if mapping_id in changed_mappings:
                return False
            mapping = new_mappings.get(mapping_id)
            return isinstance(mapping, Mapping) and mapping.get("source") == source_id

        self._checked_profiles = {
            key for key in self._checked_profiles if profile_ready(key)
        }
        self._checked_scales = {
            key
            for key in self._checked_scales
            if key in new_scales and old_scales.get(key) == new_scales[key]
        }
        self._checked_labels = {
            key
            for key in self._checked_labels & self._checked_scales
            if isinstance(entry := new_scales[key], dict)
            and isinstance(profile := entry.get("profile"), str)
            and profile_ready(profile)
        }

        def make_stale(kind: str, stale: Callable[[str], bool]) -> None:
            for (mark_kind, item), (status, timestamp, _) in list(
                self._check_marks.items()
            ):
                if (
                    mark_kind == kind
                    and status
                    not in (ScaleMapCheckStatus.STALE, ScaleMapCheckStatus.PENDING)
                    and stale(item)
                ):
                    self._check_marks[(mark_kind, item)] = (
                        ScaleMapCheckStatus.STALE,
                        timestamp,
                        "Устарело",
                    )

        def mapping_stale(key: str) -> bool:
            entry = new_mappings.get(key)
            if not isinstance(entry, Mapping) or old_mappings.get(key) != entry:
                return True
            source_id = entry.get("source")
            return isinstance(source_id, str) and (
                source_id not in new_sources or source_id in changed_sources
            )

        def scale_stale(key: str) -> bool:
            return key not in new_scales or old_scales.get(key) != new_scales[key]

        def label_stale(key: str) -> bool:
            entry = new_scales.get(key)
            if not isinstance(entry, Mapping) or old_scales.get(key) != entry:
                return True
            profile_id = entry.get("profile")
            return not isinstance(profile_id, str) or not profile_ready(profile_id)

        make_stale(
            "source",
            lambda key: key not in new_sources or key in changed_sources,
        )
        make_stale("mapping_sample", mapping_stale)
        make_stale("profile", lambda key: not profile_ready(key))
        make_stale("scale", scale_stale)
        make_stale("label", label_stale)
        self._sources = new_sources
        self._mappings = new_mappings
        self._profiles = new_profiles
        self._scales = new_scales
        self._scale_groups = new_groups
        self._pending.clear()
        if warning:
            QMessageBox.warning(
                self, "Учётные данные", f"Настройки сохранены. {warning}"
            )

    def _saved(self, message: str) -> None:
        self._refresh()
        self._status.setText(message)
        self.saved.emit()

    def _export_configuration(self) -> None:
        if not self._export_button.isEnabled():
            return
        filename, _ = QFileDialog.getSaveFileName(
            self, "Экспорт настроек", "shtrih-settings.json", "Настройки (*.json)"
        )
        if not filename:
            return
        self._set_error(self._operation_error, "")
        try:
            path = Path(filename).resolve()
            if path.parent == self.storage.path.parent.resolve():
                raise ValueError("Выберите папку вне рабочих файлов программы.")
            export_settings(self.storage.read(), path)
        except (OSError, ValueError) as error:
            self._set_error(self._operation_error, describe_error(error))
            return
        self._status.setText("Настройки выгрузки экспортированы без учётных данных.")

    def _import_configuration(self) -> None:
        if not self._import_button.isEnabled():
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, "Импорт настроек", "", "Настройки (*.json)"
        )
        if not filename:
            return
        self._set_error(self._operation_error, "")
        path = Path(filename)
        try:
            data = read_settings_export(path)
            disabled_errors = parse_settings(data).disabled_scale_errors
            canonical = normalize_mappings(data)
            sources = {
                key: dict(section(value, f"sources.{key}"))
                for key, value in section(
                    canonical.get("sources", {}), "sources"
                ).items()
            }
            mappings = {
                key: dict(section(value, f"mappings.{key}"))
                for key, value in section(
                    canonical.get("mappings", {}), "mappings"
                ).items()
            }
            profiles = {
                key: dict(section(value, key))
                for key, value in section(
                    canonical.get("profiles", {}), "profiles"
                ).items()
            }
            scales = {
                key: dict(section(value, key))
                for key, value in section(canonical.get("scales", {}), "scales").items()
            }
            groups = {
                key: dict(section(value, key))
                for key, value in section(
                    canonical.get("scale_groups", {}), "scale_groups"
                ).items()
            }
        except (OSError, ValueError) as error:
            self._set_error(self._operation_error, describe_error(error))
            return
        try:
            raw_export = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            raw_export = None
        legacy_import = isinstance(raw_export, dict) and raw_export.get("version") == 1

        def source_title(key: str, entry: Mapping[str, object]) -> str:
            return self._source_entry_title(key, entry)

        def profile_title(key: str, entry: Mapping[str, object]) -> str:
            title = entry.get("title")
            return title.strip() if isinstance(title, str) and title.strip() else key

        def scale_title(key: str, entry: Mapping[str, object]) -> str:
            name = entry.get("name")
            return name.strip() if isinstance(name, str) and name.strip() else key

        def scale_address(entry: Mapping[str, object]) -> str:
            return f"{entry.get('host', '—')}:{entry.get('port', 1111)}"

        def review_message() -> str:
            lines: list[str] = []
            if legacy_import:
                lines.append(
                    "Файл старого формата (версия 1): его единственный источник "
                    f"будет сохранён как «{DEFAULT_SOURCE_ID}»."
                )
            lines.append("Источники 1С:")
            for key, entry in sources.items():
                title = source_title(key, entry)
                address = str(entry.get("url", "")).strip() or "адрес не указан"
                old = self._sources.get(key)
                if not isinstance(old, dict):
                    lines.append(f"  + новый «{title}» ({key}): {address}")
                else:
                    old_address = str(old.get("url", "")).strip() or "адрес не указан"
                    if old_address != address:
                        lines.append(
                            f"  ~ замена «{title}» ({key}): {old_address} → {address}"
                        )
                    else:
                        lines.append(
                            f"  ~ замена «{title}» ({key}): "
                            f"{address} (адрес без изменений)"
                        )
            for key in self._sources:
                if key not in sources:
                    lines.append(
                        f"  - удаляется источник «{self._source_title(key)}» ({key})"
                    )
            lines.append("Ассортимент:")
            for key, entry in profiles.items():
                title = profile_title(key, entry)
                source_id = str(entry.get("source", "")).strip() or DEFAULT_SOURCE_ID
                old = self._profiles.get(key)
                if not isinstance(old, dict):
                    lines.append(f"  + новый «{title}» ({key}) · источник {source_id}")
                else:
                    old_source = self._profile_source_key(key)
                    note = f" · источник {source_id}"
                    if old_source != source_id:
                        note += f" (был {old_source})"
                    lines.append(f"  ~ замена «{title}» ({key}){note}")
            for key in self._profiles:
                if key not in profiles:
                    lines.append(
                        f"  - удаляется ассортимент "
                        f"«{self._profile_title(key)}» ({key})"
                    )
            lines.append("Весы:")
            for key, entry in scales.items():
                if key in disabled_errors:
                    lines.append(
                        f"  Внимание: весы «{key}» отключены. Исправьте перед включением: {disabled_errors[key]}"
                    )
                title = scale_title(key, entry)
                address = scale_address(entry)
                old = self._scales.get(key)
                if not isinstance(old, dict):
                    lines.append(f"  + новые «{title}» ({key}): {address}")
                else:
                    old_address = scale_address(old)
                    if old_address != address:
                        lines.append(
                            f"  ~ замена «{title}» ({key}): {old_address} → {address}"
                        )
                    else:
                        lines.append(
                            f"  ~ замена «{title}» ({key}): "
                            f"{address} (адрес без изменений)"
                        )
            if not scales:
                lines.append("  (нет весов)")
            for key, entry in self._scales.items():
                if key not in scales:
                    name = (
                        str(entry.get("name", key)).strip() or key
                        if isinstance(entry, dict)
                        else key
                    )
                    lines.append(f"  - удаляются «{name}» ({key})")
            if groups:
                lines.append(
                    "Группы весов: "
                    + ", ".join(
                        f"{group.get('name', key)} ({key})"
                        for key, group in groups.items()
                    )
                    + "."
                )
            lines.append(
                "После подтверждения файл полностью заменит настройки выгрузки. "
                "Введите учётные данные для этой кассы."
            )
            return "\n".join(lines)

        fields: list[tuple[str, bool]] = []
        for key, entry in sources.items():
            title = source_title(key, entry)
            address = str(entry.get("url", "")).strip() or "адрес не указан"
            fields.append((f"Логин 1С «{title}» ({address})", False))
            fields.append((f"Пароль 1С «{title}» ({address})", True))
        for key, entry in scales.items():
            title = scale_title(key, entry)
            fields.append((f"Пароль весов «{title}» ({scale_address(entry)})", True))

        def apply(values: list[str]) -> None:
            before = self._pending.copy()
            try:
                expected = 2 * len(sources) + len(scales)
                if len(values) != expected:
                    raise ValueError("Недостаточно учётных данных для импорта.")
                index = 0
                for entry in sources.values():
                    username = values[index].strip()
                    password = values[index + 1]
                    index += 2
                    entry["username_env"] = self._secret_ref(username, None)
                    entry["password_env"] = self._secret_ref(password, None)
                for key, scale in scales.items():
                    value = values[index]
                    index += 1
                    if not (
                        1 <= len(value) <= 4 and value.isascii() and value.isdecimal()
                    ):
                        raise ValueError(
                            f"Пароль весов «{scale.get('name', key)}» должен "
                            "содержать от одной до четырёх цифр."
                        )
                    scale["password_env"] = self._secret_ref(value, None)
                self._persist(
                    reviewed_disabled=frozenset(disabled_errors),
                    sources=sources,
                    mappings=mappings,
                    profiles=profiles,
                    scales=scales,
                    scale_groups=groups,
                )
            except (OSError, ValueError, Timeout):
                self._pending = before
                raise

        if self._secret_dialog(
            "Проверка импорта",
            review_message(),
            fields,
            "Заменить настройки",
            apply,
        ):
            self._reset_forms()
            self._saved("Настройки импортированы. Начните с проверки подключения к 1С.")
            self.open_section("source")

    def _secret_dialog(
        self,
        title: str,
        message: str,
        fields: list[tuple[str, bool]],
        action: str,
        apply: Callable[[list[str]], None],
    ) -> bool:
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(495, 285)
        layout = QVBoxLayout(dialog)
        hint = QLabel(message)
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        form = self._form(content)
        edits = []
        for caption, hidden in fields:
            field = QLabel(caption)
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setWordWrap(True)
            edit = QLineEdit()
            if hidden:
                edit.setEchoMode(QLineEdit.EchoMode.Password)
            form.addRow(field, edit)
            edits.append(edit)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        error = self._error_label()
        layout.addWidget(error)

        def submit() -> None:
            try:
                apply([edit.text() for edit in edits])
            except (OSError, ValueError) as failure:
                self._set_error(error, describe_error(failure))
                return
            except Timeout:
                self._set_error(error, "Настройки сейчас заняты. Повторите попытку.")
                return
            dialog.accept()

        layout.addWidget(self._form_buttons(action, submit, dialog.reject))
        edits[0].setFocus()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        for edit in edits:
            edit.clear()
        dialog.deleteLater()
        return accepted

    def _create_recovery_code(self) -> None:
        if not self._issue_recovery.isEnabled():
            return
        code = ""

        def issue(values: list[str]) -> None:
            nonlocal code
            (password,) = values
            code = self.storage.issue_admin_recovery_code(password)

        if not self._secret_dialog(
            "Создать код восстановления",
            "Подтвердите текущий пароль настроек. Новый код заменит прежний.",
            [("Текущий пароль", True)],
            "Создать код",
            issue,
        ):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Код восстановления")
        layout = QVBoxLayout(dialog)
        hint = QLabel(
            "Сохраните одноразовый код в защищённом месте. Повторно он не показывается."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        output = QLineEdit(code)
        output.setReadOnly(True)
        layout.addWidget(output)
        copy_code = icon_button("Скопировать", "copy")
        copy_code.clicked.connect(
            lambda: QApplication.clipboard().setText(output.text())
        )
        close = icon_button("Закрыть", "back")
        close.clicked.connect(dialog.accept)
        buttons = QHBoxLayout()
        buttons.addWidget(copy_code)
        buttons.addStretch(1)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.exec()
        output.clear()
        dialog.deleteLater()

    def _recover_access(self) -> None:
        if self._unlocked or not self.storage.admin_path.exists():
            return

        def recover(values: list[str]) -> None:
            code, password, confirm = values
            if password != confirm:
                raise ValueError("Пароли не совпадают.")
            self.storage.recover_admin_password(code.strip(), password)

        if self._secret_dialog(
            "Восстановление доступа",
            "Введите ранее сохранённый код и задайте новый пароль настроек. "
            "После этого код станет недействительным.",
            [
                ("Код восстановления", True),
                ("Новый пароль", True),
                ("Повторите пароль", True),
            ],
            "Восстановить доступ",
            recover,
        ):
            self._lock()
            self._auth_hint.setText("Пароль изменён. Войдите с новым паролем.")

    def _change_password(self) -> None:
        password = self._password_new.text()
        confirmation = self._password_confirm.text()
        try:
            if password != confirmation:
                raise ValueError("Пароли не совпадают.")
            self.storage.set_admin_password(password)
        except (OSError, ValueError) as error:
            self._set_error(self._password_error, describe_error(error))
            return
        self._password_new.clear()
        self._password_confirm.clear()
        self._set_error(self._password_error, "")
        self._status.setText("Пароль настроек изменён.")

    def _set_error(self, label: QLabel, text: str) -> None:
        label.setText(text)
        label.setVisible(bool(text))
        area = getattr(self, "_operation_error_area", None)
        if area is not None and label is getattr(self, "_operation_error", None):
            if text:
                lines = max(
                    text.count("\n") + 1,
                    (len(text) + 79) // 80,
                    1,
                )
                area.setFixedHeight(min(180, max(32, lines * 20 + 12)))
                area.show()
                area.verticalScrollBar().setValue(0)
            else:
                area.hide()

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)
