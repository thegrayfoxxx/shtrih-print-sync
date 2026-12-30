"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from typing import Any

from filelock import Timeout
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QScrollArea,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...application.settings_service import SettingsService
from ...domain.settings import ScaleTransport
from ...infrastructure.diagnostics.trace import Trace
from ...infrastructure.jobs import (
    SOURCE_ERRORS,
    SecretReader,
    describe_error,
    unexpected_error,
)
from ...infrastructure.scales.client import ScaleError
from ...infrastructure.storage.credentials import CLEANUP_WARNING
from ...infrastructure.storage.decoding import load_scale
from ...infrastructure.storage.local import LocalSettings
from ...infrastructure.storage.migrations import normalize_mappings
from ..widgets.icons import glyph_icon, icon_button
from ..widgets.step import Step, question
from .auth import Access
from .automation import AutomationPanel
from .forms import FormTools, PanelContext
from .maintenance import Maintenance
from .profiles import Profiles
from .scale_groups import ScaleGroups
from .scales import Scales
from .settings_map import (
    ScaleMapAction,
    ScaleMapCheckStatus,
    ScaleMapChoice,
    ScaleMapPage,
)
from .sources import Sources
from .transfer import Transfer

SCALE_TRANSPORT_NAMES = {
    ScaleTransport.UDP.value: "Прямой UDP",
    ScaleTransport.DRIVER.value: "Через DrvLP",
}


class SettingsPage(QWidget, FormTools):
    saved = Signal()
    busy_changed = Signal(bool)
    update_requested = Signal()
    release_requested = Signal()
    release_notes_requested = Signal()
    install_requested = Signal()
    update_preferences_saved = Signal()
    diagnostics_saved = Signal()

    def __init__(self, storage: LocalSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self.steps = QStackedWidget()
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="settings"
        )
        self._job: Future[tuple[Any, str, Exception | None]] | None = None
        self._show_result: Callable[[Any], None] | None = None
        self._job_error: QLabel | None = None
        self._on_failure: Callable[[], None] | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._poll)
        self.service = SettingsService(storage)
        self._loaded = False
        self._running = False
        self._edited_forms: set[str] = set()
        self._status = QLabel()
        self._operation_error = self._error_label()
        self.scale_groups = ScaleGroups(
            service=self.service,
            persist=self._persist,
            saved=self._saved,
            confirm_removal=lambda message: self._confirm_removal(message),
            set_error=self._set_error,
        )
        self.maintenance = Maintenance(
            set_error=self._set_error,
            update_actions_enabled=self._update_actions_enabled,
            mark_form_edited=self._mark_form_edited,
            edited_forms=self._edited_forms,
            directory=storage.path.parent,
            status=self._status,
        )
        self.maintenance.update_requested.connect(self.update_requested.emit)
        self.maintenance.release_requested.connect(self.release_requested.emit)
        self.maintenance.release_notes_requested.connect(
            self.release_notes_requested.emit
        )
        self.maintenance.install_requested.connect(self.install_requested.emit)
        self.maintenance.update_preferences_saved.connect(
            self.update_preferences_saved.emit
        )
        self.maintenance.diagnostics_saved.connect(self.diagnostics_saved.emit)
        self.auth = Access(
            set_error=self._set_error,
            update_actions_enabled=self._update_actions_enabled,
            ensure_loaded=self._ensure_loaded,
            storage=storage,
            status=self._status,
            dialog_parent=self.steps,
            request_secrets=lambda *args: self.auth._secret_dialog(*args),
            access_changed=self._access_changed,
        )
        context = PanelContext(
            service=self.service,
            persist=self._persist,
            saved=self._saved,
            confirm_removal=lambda message: self._confirm_removal(message),
            set_error=self._set_error,
            update_actions_enabled=self._update_actions_enabled,
            mark_form_edited=self._mark_form_edited,
            form_open=self._form_open,
            snapshot_secrets=lambda: self._snapshot_secrets(),
            start_read=self._start_read,
            record_check=self._record_check,
            update_setup_route=self._update_setup_route,
            profile_title=self._profile_title,
            edited_forms=self._edited_forms,
            status=self._status,
            dialog_parent=self.steps,
        )
        self.sources = Sources(
            context=context,
            operation_error=self._operation_error,
            is_running=lambda: self._running,
            open_section=self.open_section,
        )
        self.scales = Scales(
            context=context,
            directory=storage.path.parent,
            open_groups=self._open_groups,
            last_report=lambda: self.maintenance._last_report,
            scroll=lambda: self._scales_scroll,
        )
        self.profiles = Profiles(
            context=context,
            sources=self.sources,
            scroll=lambda: self._profiles_scroll,
            open_section=self.open_section,
            operation_error=self._operation_error,
        )
        self.transfer = Transfer(
            service=self.service,
            persist=self._persist,
            saved=self._saved,
            set_error=self._set_error,
            profile_title=self._profile_title,
            reset_forms=self._reset_forms,
            directory=storage.path.parent,
            status=self._status,
            operation_error=self._operation_error,
            dialog_parent=self,
            request_secrets=lambda *args: self._secret_dialog(*args),
            open_section=self.open_section,
            sources=self.sources,
        )
        self._build()
        self.auth._lock()

    @property
    def dirty(self) -> bool:
        """Есть ли несохранённые изменения настроек (пароль сюда не входит)."""
        return (
            bool(self._edited_forms)
            or not self.profiles._wizard.isHidden()
            or self.automation.editor is not None
            or self.scale_groups.dirty
            or self.sources._mapping_dialog is not None
        )

    def open_section(self, section: str) -> None:
        self._close_map()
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
            "automation": self._automation_tab,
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
        if self.auth._unlocked:
            return
        self.auth._lock()

    def leave(self) -> None:
        """Блокирует страницу, сохраняя черновик и открытые формы до возврата."""
        self.auth._lock()

    def keyPressEvent(self, event):
        if event.key() != Qt.Key.Key_Escape or self._running or not self.auth._unlocked:
            super().keyPressEvent(event)
            return
        if event.isAutoRepeat():
            return
        if self.automation.prompt.isVisible():
            self.automation.back.click()
            return
        if self.profiles._wizard.isVisible():
            self.profiles._request_cancel_wizard()
            return
        if self.profiles._more.isVisible() and self.profiles._more.isChecked():
            self.profiles._more.setChecked(False)
            self.profiles._more.setFocus()
            return
        mapping = self.sources._mapping_dialog
        editor = self.automation.editor
        if mapping is not None and mapping.isVisible():
            cancel, changed = mapping.reject, True
        elif editor is not None and editor.isVisible():
            cancel, changed = self.automation._close_editor, True
        elif self._groups_scroll.isVisible():
            cancel, changed = self._close_groups, self.scale_groups.dirty
        elif self.sources._source_form.isVisible():
            cancel, changed = (
                self.sources._cancel_source,
                "source" in self._edited_forms,
            )
        elif self.profiles._profile_form.isVisible():
            cancel, changed = (
                self.profiles._cancel_profile,
                "profile" in self._edited_forms,
            )
        elif self.scales._scale_form.isVisible():
            cancel, changed = self.scales._cancel_scale, "scale" in self._edited_forms
        else:
            super().keyPressEvent(event)
            return
        if not changed or question(
            self.steps,
            "Закрыть редактор",
            "Несохранённые изменения в этой форме будут потеряны.",
            "Отменить изменения",
            danger=True,
            cancel_text="Продолжить редактирование",
        ):
            cancel()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.steps)
        self.overview = QWidget()
        self.steps.addWidget(self.overview)
        layout = QVBoxLayout(self.overview)
        self._overview_layout = layout
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(14)

        title = QLabel("Настройки выгрузки")
        title.setObjectName("pageTitle")
        title.setWordWrap(True)
        subtitle = QLabel("Подключение к 1С, ассортимент, весы и обслуживание.")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        heading = QHBoxLayout()
        heading.addWidget(title, 1)
        layout.addLayout(heading)

        auth = QWidget()
        auth_layout = QVBoxLayout(auth)
        auth_layout.setContentsMargins(0, 0, 0, 0)
        auth_layout.addWidget(subtitle)
        auth_layout.addWidget(self.auth._build_auth())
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
        self._map_button = icon_button("Карта выгрузки", "view", "secondaryButton")
        self._map_button.setObjectName("scaleMapButton")
        self._map_button.setToolTip(
            "Открыть карту сохранённых весов и проверок без обращения к 1С и весам."
        )
        self._map_button.clicked.connect(self._open_map)
        self._map_id: str | None = None
        self._map_page: ScaleMapPage | None = None
        self._map_area = QScrollArea()
        self._map_area.setWidgetResizable(True)
        self._map_area.setFrameShape(QFrame.Shape.NoFrame)
        self._map_area.hide()
        layout.addWidget(self._map_area, 1)
        self._heading = title
        heading.addWidget(self._map_button)
        editor.addWidget(self._setup_route)
        self._tabs = QTabWidget()
        self._source_tab, _ = self._add_scrollable_tab(
            "1С", "source", self.sources._build_source_panel()
        )
        self._tabs.setTabToolTip(self._source_tab, "Подключение к 1С")
        self._profiles_tab, self._profiles_scroll = self._add_scrollable_tab(
            "Ассортимент", "catalog", self.profiles._build_profiles_panel()
        )
        self._scales_scroll = self._scrollable_tab(self.scales._build_scales_panel())
        self._scales_tab = self._tabs.addTab(
            self.scales.with_plan(self._scales_scroll), glyph_icon("scale"), "Весы"
        )
        self._groups_scroll = self._scrollable_tab(self.scale_groups.build_panel())
        self.scales._setup_profiles.clicked.connect(
            lambda: self.open_section("profiles")
        )
        self.scales.reports.returned.connect(self._return_from_plan)
        self._map_origin = self._source_tab
        self.scales.reports.addWidget(self._groups_scroll)
        self.scale_groups.back.clicked.connect(self._close_groups)
        self._maintenance_tab = self._tabs.addTab(
            self._build_maintenance_panel(), glyph_icon("settings"), "Обслуживание"
        )
        self._tabs.setTabToolTip(
            self._maintenance_tab,
            "Пароль, автовыгрузка, технические журналы, обновления и перенос.",
        )
        editor.addWidget(self._tabs, 1)
        self._credential_warning = self._error_label()
        editor.addWidget(self._credential_warning)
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
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        footer.addWidget(self._status, 1)
        footer.addWidget(self.profiles._wizard.navigation)
        self.profiles._wizard.navigation.hide()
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
        self.automation = AutomationPanel(self.storage)
        self.automation.editing_changed.connect(self._update_actions_enabled)
        self.automation.service.busy.connect(self._set_running)
        self.automation.open_scales.connect(lambda: self.open_section("scales"))
        for caption, tooltip, panel in (
            ("Пароль", "Пароль настроек", self.auth._build_password_panel()),
            ("Автовыгрузка", "Расписания и служба Windows", self.automation),
            (
                "Журналы",
                "Технические журналы",
                self.maintenance._build_diagnostics_panel(),
            ),
            (
                "Обновления",
                "Обновления программы",
                self.maintenance._build_updates_panel(),
            ),
            ("Перенос", "Перенос настроек", self.transfer._build_transfer_panel()),
        ):
            scroll = self._scrollable_tab(panel)
            if panel is self.automation:
                tab = QWidget()
                content = QVBoxLayout(tab)
                content.setContentsMargins(0, 0, 0, 0)
                content.addWidget(scroll, 1)
                content.addWidget(self.automation.navigation)
                self.automation.editing_changed.connect(
                    lambda scroll=scroll: scroll.verticalScrollBar().setValue(0)
                )
            else:
                tab = scroll
            index = self._maintenance_tabs.addTab(tab, caption)
            self._maintenance_tabs.setTabToolTip(index, tooltip)
            if caption == "Пароль":
                self._password_tab = index
            elif caption == "Автовыгрузка":
                self._automation_tab = index
            elif caption == "Журналы":
                self._diagnostics_tab = index
            elif caption == "Обновления":
                self._updates_tab = index
            elif caption == "Перенос":
                self._transfer_tab = index
        layout.addWidget(self._maintenance_tabs)
        return container

    def _ensure_loaded(self) -> str | None:
        if self._loaded:
            return None
        try:
            self.service.load(normalize_mappings(self.storage.read()))
        except (OSError, ValueError) as error:
            return describe_error(error)
        self._loaded = True
        self._reset_forms()
        self.maintenance._load_diagnostics()
        self.maintenance._load_update_preferences()
        self._refresh()
        self._status.setText("")
        return None

    def _reset_forms(self) -> None:
        if self.sources._mapping_dialog is not None:
            self.sources._mapping_dialog.reject()
        self.sources._editing_mapping = None
        self.sources._mapping_source = None
        self.sources._mapping_draft_proposal = None
        self.sources._mapping_draft_check = None
        self.profiles.reset()
        self.sources._source_form.hide()
        self.sources._editing_source = None
        self.sources._source_form_pending = None
        self.sources._source_form_checked = False
        self._set_error(self.sources._mapping_error, "")
        for field in (
            self.sources._source_title_edit,
            self.sources._source_url,
            self.sources._source_user,
            self.sources._source_password,
            self.sources._source_timezone,
        ):
            blocked = field.blockSignals(True)
            field.clear()
            field.blockSignals(blocked)
        self.sources._source_id_view.clear()
        self.sources._source_list.setEnabled(True)
        self._set_error(self.sources._source_error, "")
        self.scales._scale_form.hide()
        self.scales._editing_scale = None
        self.scales._scale_password.clear()
        self._set_error(self.scales._scale_error, "")
        self._close_groups()
        self.scale_groups._editing_scale_group = None
        self._set_error(self.scale_groups._scale_group_error, "")
        self.auth._password_new.clear()
        self.auth._password_confirm.clear()
        self._set_error(self.auth._password_error, "")
        self.sources._metadata_entity.clear()
        self.sources._metadata_box.clear()
        self.sources._metadata_box.hide()
        self._edited_forms.clear()
        self._set_error(self._operation_error, "")
        self._update_actions_enabled()

    def _open_groups(self):
        self.scales.reports.setCurrentWidget(self._groups_scroll)
        self.scale_groups._open_scale_groups()
        self._update_actions_enabled()

    def _close_groups(self):
        if self.scales.reports.currentWidget() is self._groups_scroll:
            self.scale_groups.dirty = False
            self.scales.reports.setCurrentWidget(self._scales_scroll)
            self._update_actions_enabled()
            self.scales._scale_groups_button.setFocus()

    def _confirm_removal(self, text: str) -> bool:
        return question(
            self.steps, "Подтвердите удаление", text, "Удалить", danger=True
        )

    def _mark_form_edited(self, form: str) -> None:
        self._edited_forms.add(form)

    def _form_open(self) -> bool:
        return not (
            self.sources._source_form.isHidden()
            and self.profiles._profile_form.isHidden()
            and self.scales._scale_form.isHidden()
            and self.profiles._wizard.isHidden()
            and self.sources._mapping_dialog is None
            and self.scales.reports.currentWidget() is not self._groups_scroll
        )

    def _update_actions_enabled(self) -> None:
        form_open = self._form_open()
        available = self.auth._unlocked and not self._running and not form_open
        enabled = available and self.automation.editor is None
        has_source = bool(self.service.sources)
        selected_source = self.sources._selected_source_id() is not None
        selected_mapping = self.sources._selected_mapping_id() is not None
        self.profiles.update_actions(enabled, self.auth._unlocked and not self._running)
        self.sources._metadata_button.setEnabled(enabled and selected_source)
        self.auth._issue_recovery.setEnabled(enabled)
        self.transfer._export_button.setEnabled(enabled and has_source)
        self.transfer._import_button.setEnabled(enabled and not self.dirty)
        self._map_button.setEnabled(enabled and not self.dirty)
        self.automation.setEnabled(available and not self._edited_forms)
        self.automation.navigation.setEnabled(self.automation.isEnabled())
        self.sources.show_actions(has_source, selected_source, selected_mapping)
        self.sources._source_button.setEnabled(
            enabled and (selected_source or not self.service.sources)
        )
        self.sources._source_add.setEnabled(enabled and has_source)
        self.sources._source_delete.setEnabled(enabled and selected_source)
        self.sources._source_list.setEnabled(
            self.auth._unlocked
            and not self._running
            and self.sources._source_form.isHidden()
        )
        self.sources._mapping_list.setEnabled(
            self.auth._unlocked
            and not self._running
            and self.sources._source_form.isHidden()
        )
        self.sources._mapping_add.setEnabled(
            enabled and selected_source and self.sources._source_form.isHidden()
        )
        self.sources._mapping_edit.setEnabled(
            enabled and selected_mapping and self.sources._source_form.isHidden()
        )
        self.sources._mapping_delete.setEnabled(
            enabled and selected_mapping and self.sources._source_form.isHidden()
        )
        self._update_scale_actions(enabled, has_source)
        self._update_other_actions(selected_source)
        self._sync_wizard_controls()
        self._update_setup_route()

    def _update_scale_actions(self, enabled: bool, has_source: bool) -> None:
        needs_profiles = not self.service.profiles and not self.service.scales
        self.scales._setup_profiles.setVisible(needs_profiles)
        self.scales._setup_profiles.setEnabled(enabled)
        self.scales._scale_add.setVisible(
            self.scales._scale_form.isHidden() and not needs_profiles
        )
        self.scales._scale_add.setEnabled(enabled and bool(self.service.profiles))
        self.scales._scale_groups_button.setEnabled(enabled)
        scale_key = self._selected_key(self.scales._scale_list)
        can_check = enabled and scale_key is not None
        self.scales._scale_edit.setEnabled(can_check)
        self.scales._scale_remove.setEnabled(can_check)
        self.scales._scale_check.setEnabled(can_check)
        self.scales._scale_plan.setEnabled(can_check and has_source)
        self.scales._scale_diagnose.setEnabled(can_check)
        scale = self.service.scales.get(scale_key) if scale_key is not None else None
        browsing = self.scales._scale_form.isHidden()
        self.scales._scale_groups_button.setVisible(browsing)
        self.scales._scale_list.setVisible(browsing and bool(self.service.scales))
        self.scales._selected_panel.setVisible(browsing and scale_key is not None)
        if scale_key and isinstance(scale, dict):
            check = self.scales._map_check("scale", scale_key, "Связь")
            self.scales._selected_status.setText(
                f"{scale.get('name', scale_key)} · {scale.get('host', '—')} · "
                f"Связь: {check.state} {check.timestamp}".strip()
            )
        self.scales._label_check.setEnabled(
            enabled
            and scale_key in self.service.checked_scales
            and isinstance(scale, dict)
            and scale.get("enabled", True)
        )
        self.scales._label_check.setToolTip(
            "Отметить, что пробная этикетка напечатана и проверена на кассе. "
            "Кнопка ничего не печатает и не записывает на весы."
            if self.scales._label_check.isEnabled()
            else "Сначала выберите включённые весы и проверьте связь."
        )

    def _update_other_actions(self, selected_source: bool) -> None:
        self.sources._source_check.setEnabled(
            self.auth._unlocked
            and not self._running
            and (selected_source or not self.sources._source_form.isHidden())
        )
        self.maintenance._updates_save.setEnabled(
            self.auth._unlocked
            and not self._running
            and "updates" in self._edited_forms
        )
        self.maintenance._auto_install.setEnabled(
            self.maintenance._auto_install_available
            and self.maintenance._background_updates.isChecked()
            and self.auth._unlocked
            and not self._running
        )

    def _update_setup_route(self) -> None:
        enabled_scales = {
            key
            for key, entry in self.service.scales.items()
            if isinstance(entry, dict) and entry.get("enabled", True)
        }
        configured_sources = {
            key
            for key, entry in self.service.sources.items()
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
            bool(configured_sources)
            and configured_sources <= self.service.source_checked,
        )
        profiles = state(
            bool(self.service.profiles),
            self.service.profiles.keys() <= self.service.checked_profiles,
        )
        scales = state(
            bool(enabled_scales), enabled_scales <= self.service.checked_scales
        )
        labels = (
            "Проверено"
            if enabled_scales and enabled_scales <= self.service.checked_labels
            else "Не проверено"
        )
        self._setup_route.setText(
            f"1С: {source} → Ассортимент: {profiles} → Весы: {scales} → "
            f"Контрольная этикетка: {labels}"
        )
        source_notes = ", ".join(
            f"{self.sources._source_title(key)}: "
            f"{'проверен' if key in self.service.source_checked else 'не проверен'}"
            for key in configured_sources
        )
        self._setup_route.setToolTip(
            "Проверки относятся к текущему сеансу. Для ассортимента и весов "
            "статус «Проверено» означает, что проверены все сохранённые "
            "ассортименты и все включённые весы соответственно."
            + (f" Источники 1С — {source_notes}." if source_notes else "")
        )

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
        old = self.service.check_marks.get(mark_key)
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
        self.service.check_marks[mark_key] = (status, timestamp, state)

    def _sync_wizard_controls(self) -> None:
        in_wizard = (
            self._tabs.currentIndex() == self._profiles_tab
            and not self.profiles._wizard.isHidden()
        )
        self.profiles._wizard.navigation.setVisible(in_wizard)
        self.profiles._wizard.navigation.setEnabled(not self._running)
        self.profiles._wizard.open_source.setEnabled(
            self.auth._unlocked
            and not self._running
            and not self.profiles._wizard.isHidden()
            and isinstance(self.profiles._wizard_source, str)
            and self.profiles._wizard_source in self.service.sources
        )

    def _refresh(self) -> None:
        self.sources._refresh_sources()
        self.sources._source_button.setText(
            "Изменить подключение…" if self.service.sources else "Подключить 1С…"
        )
        self.profiles.refresh()
        self.scales._scale_hint.setText(
            "Сначала создайте ассортимент на вкладке «Ассортимент»."
            if not self.service.profiles
            else "Добавьте весы и выберите, какой ассортимент на них выгружать."
            if not self.service.scales
            else "Выберите весы, чтобы проверить связь или изменить настройки."
        )
        scale_key = self._selected_key(self.scales._scale_list)

        self.scales._scale_list.clear()
        for key, entry in self.service.scales.items():
            scale = entry if isinstance(entry, dict) else {}
            name = scale.get("name", key)
            state = "" if scale.get("enabled", True) else " (отключены)"
            if scale.get("enabled") is False:
                try:
                    load_scale(key, scale, self.service.profiles)
                except ValueError as error:
                    state = f" (отключены, требуется исправление: {error})"
            transport = str(scale.get("transport", ScaleTransport.UDP))
            mode = SCALE_TRANSPORT_NAMES.get(transport, "способ связи не выбран")
            batch = " · пакетный режим" if scale.get("batch_upload") is True else ""
            fast = " · быстрая загрузка" if scale.get("fast_load") is True else ""
            profile = self._profile_title(str(scale.get("profile", "")))
            item = QListWidgetItem(
                f"{name}{state} · {scale.get('host', '—')} · {profile} · {mode}{batch}{fast}"
            )
            item.setToolTip(item.text())
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.scales._scale_list.addItem(item)

        if scale_key is not None:
            self._select_key(self.scales._scale_list, scale_key)
        self._update_actions_enabled()
        if self.scales.reports.currentWidget() is self._groups_scroll:
            self.scale_groups._refresh_scale_groups(
                self.scale_groups._editing_scale_group
            )

    def _profile_title(self, key: str) -> str:
        profile = self.service.profiles.get(key)
        return str(profile.get("title") or key) if isinstance(profile, dict) else key

    def _snapshot_secrets(self) -> SecretReader:
        pending = self.service.pending.copy()

        def get_secret(key: str) -> str:
            return pending[key] if key in pending else self.storage.get_secret(key)

        return get_secret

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
        self.maintenance._last_report = ""
        self.maintenance._report_button.setEnabled(False)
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
            result, self.maintenance._last_report, failure = job.result()
            self.maintenance._report_button.setEnabled(
                bool(self.maintenance._last_report)
            )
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
        try:
            warning = self.service.save(reviewed_disabled=reviewed_disabled, **changes)
        except (OSError, ValueError) as error:
            if CLEANUP_WARNING in getattr(error, "__notes__", ()):
                self._set_error(self._credential_warning, CLEANUP_WARNING)
            raise
        self._set_error(
            self._credential_warning,
            f"Настройки сохранены. {warning}" if warning else "",
        )

    def _saved(self, message: str) -> None:
        self._refresh()
        self._status.setText(message)
        self.saved.emit()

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

    def set_installed_version(self, version: str | None) -> None:
        self.maintenance.set_installed_version(version)

    def set_update_status(
        self, message: str, *, checking: bool = False, percent: int | None = None
    ) -> None:
        self.maintenance.set_update_status(message, checking=checking, percent=percent)

    def set_update_diagnostics(self, report: str) -> None:
        self.maintenance.set_update_diagnostics(report)

    def set_update_install(self, available: bool, enabled: bool) -> None:
        self.maintenance.set_update_install(available, enabled)

    def set_update_context(self, message: str, *, notes_available: bool) -> None:
        self.maintenance.set_update_context(message, notes_available=notes_available)

    def set_can_auto_install(self, available: bool) -> None:
        self.maintenance.set_can_auto_install(available)

    def _access_changed(self, unlocked: bool) -> None:
        if not unlocked:
            self.sources._source_password.clear()
            self.sources._source_user.clear()
            self.scales._scale_password.clear()
            current = self.steps.currentWidget()
            if isinstance(current, Step):
                current.reject()
            self.steps.setCurrentWidget(self.overview)
            self._close_map()
            self._set_error(self._operation_error, "")
            self._status.setText("Есть несохранённые изменения." if self.dirty else "")
        if unlocked:
            self._update_actions_enabled()
            if self.sources._mapping_dialog is not None:
                self.steps.setCurrentWidget(self.sources._mapping_dialog)
        self._editor.setVisible(unlocked)
        self._map_button.setVisible(unlocked)
        self._auth_panel.setVisible(not unlocked)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.height() < 480
        self._overview_layout.setContentsMargins(
            *((14, 6, 14, 6) if compact else (26, 22, 26, 22))
        )
        self._overview_layout.setSpacing(6 if compact else 14)
        if self._map_page is None:
            self._heading.setText(
                "Настройки" if self.width() < 640 else "Настройки выгрузки"
            )
        self._setup_route.setVisible(self.height() >= 540)

    def _secret_dialog(
        self,
        title: str,
        message: str,
        fields: list[tuple[str, bool]],
        action: str,
        apply: Callable[[list[str]], None],
    ) -> bool:
        return self.auth._secret_dialog(
            title, message, fields, action, apply, review=True
        )

    def _open_map(self):
        if (
            not self.auth._unlocked
            or not self._map_button.isEnabled()
            or self._map_page
        ):
            return
        entries = tuple(self.scales.map_entries())
        self._map_origin = self._tabs.currentIndex()
        page = ScaleMapPage(entries)
        self._map_page = page
        self._map_area.setWidget(page)
        page.back.connect(self._close_map)
        page.chosen.connect(self._route_map)
        self._editor.hide()
        self._heading.setText("Карта выгрузки")
        self._map_button.hide()
        self._map_area.show()
        if not entries:
            if not self.service.sources:
                section, caption = "source", "Перейти к подключению 1С"
            elif not self.service.profiles:
                section, caption = "profiles", "Перейти к ассортименту"
            else:
                section, caption = "scales", "Перейти к весам"
            page.empty.setText("Сохранённых весов пока нет.")
            page.setup.setText(caption)
            page.setup.clicked.connect(lambda: self.open_section(section))
            page.setup.show()
            page.setup.setFocus()
            return
        for row, entry in enumerate(entries):
            if entry.id == self._map_id:
                page.table.selectRow(row)
                break
        page.table.setFocus()

    def _close_map(self):
        page = self._map_page
        if page is None:
            return
        if entry := page.selected_entry:
            self._map_id = entry.id
        self._map_page = None
        self._map_area.hide()
        self._map_area.takeWidget().deleteLater()
        self._heading.setText(
            "Настройки" if self.width() < 640 else "Настройки выгрузки"
        )
        self._editor.setVisible(self.auth._unlocked)
        self._map_button.setVisible(self.auth._unlocked)
        self._map_button.setFocus()

    def _return_from_plan(self):
        if self.scales.plan_from_map:
            self._tabs.setCurrentIndex(self._map_origin)
            self._open_map()

    def _route_map(self, choice: ScaleMapChoice) -> None:
        if self._map_page is None or self._map_page.selected_entry != choice.entry:
            return
        self._close_map()
        if not self.auth._unlocked or self._running or self.dirty:
            return
        scale_id = choice.entry.id
        raw_scale = self.service.scales.get(scale_id)
        if not isinstance(raw_scale, Mapping):
            return
        if choice.action is ScaleMapAction.PLAN:
            if choice.entry.enabled and raw_scale.get("enabled", True) is not False:
                self._tabs.setCurrentIndex(self._scales_tab)
                self._select_key(self.scales._scale_list, scale_id)
                self._update_actions_enabled()
                self.scales._run_write_plan(from_map=True)
            return
        if choice.action is ScaleMapAction.SCALE:
            self._tabs.setCurrentIndex(self._scales_tab)
            self._select_key(self.scales._scale_list, scale_id)
            self._update_actions_enabled()
            return
        profile_id = raw_scale.get("profile")
        raw_profile = (
            self.service.profiles.get(profile_id)
            if isinstance(profile_id, str)
            else None
        )
        if not isinstance(raw_profile, Mapping):
            self._tabs.setCurrentIndex(self._scales_tab)
            self._select_key(self.scales._scale_list, scale_id)
            self._update_actions_enabled()
            return
        if choice.action is ScaleMapAction.ASSORTMENT:
            self._tabs.setCurrentIndex(self._profiles_tab)
            self._select_key(self.profiles._profile_list, str(profile_id))
            self._update_actions_enabled()
            return
        mapping_id = raw_profile.get("mapping")
        raw_mapping = (
            self.service.mappings.get(mapping_id)
            if isinstance(mapping_id, str)
            else None
        )
        source_id = (
            raw_mapping.get("source") if isinstance(raw_mapping, Mapping) else None
        ) or raw_profile.get("source")
        if isinstance(source_id, str) and source_id in self.service.sources:
            self._tabs.setCurrentIndex(self._source_tab)
            self._select_key(self.sources._source_list, source_id)
            if isinstance(mapping_id, str):
                self._select_key(self.sources._mapping_list, mapping_id)
            self._update_actions_enabled()
        else:
            self.open_section("profiles")
            self._select_key(self.profiles._profile_list, str(profile_id))
            self._status.setText(
                "Источник 1С не найден. Проверьте привязку ассортимента."
            )
