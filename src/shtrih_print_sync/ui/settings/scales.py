"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...application.drafts import ScaleDraft
from ...application.results import ScalePlanOutcome
from ...domain.settings import (
    DEFAULT_UDP_READ_RETRIES,
    MAX_UDP_READ_RETRIES,
    Scale,
    ScaleTransport,
    Settings,
)
from ...domain.validation import section
from ...domain.values import bounded_integer
from ...infrastructure.diagnostics.trace import Trace
from ...infrastructure.jobs import describe_error, plan_scales
from ...infrastructure.scales.client import check_scale, diagnose_scale
from ...infrastructure.storage.config import parse_settings
from ...infrastructure.storage.decoding import load_scale
from ...infrastructure.storage.files import operation_lock
from ...presentation.formatting import format_write_plan
from ..widgets.icons import icon_button
from .forms import FormTools, PanelContext
from .settings_map import (
    ScaleMapCheck,
    ScaleMapCheckStatus,
    ScaleMapChoice,
    scale_map_entries,
    show_scale_map,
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


class Scales(FormTools):
    def __init__(
        self,
        *,
        context: PanelContext,
        directory: Path,
        open_groups: Callable[[], None],
        last_report: Callable[[], str],
        scroll: Callable[[], QScrollArea],
        map_enabled: Callable[[], bool],
        route: Callable[[ScaleMapChoice], None],
    ) -> None:
        self.context = context
        self._scale_report = ""
        self._editing_scale: str | None = None
        self.directory = directory
        self.open_groups = open_groups
        self.last_report = last_report
        self.scroll = scroll
        self.map_enabled = map_enabled
        self.route = route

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
        self._scale_groups_button.clicked.connect(self.open_groups)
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
        self._scale_list.setAccessibleName("Весы")
        self._scale_list.setMinimumHeight(110)
        self._scale_list.itemSelectionChanged.connect(
            self.context.update_actions_enabled
        )
        layout.addWidget(self._scale_list, 1)
        self._build_plan_dialog()
        self._build_scale_form(layout)
        self._build_diagnostics(layout)
        return panel

    def _build_plan_dialog(self) -> None:
        self._write_plan_dialog = QDialog(self.context.dialog_parent)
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

    def _build_scale_form(self, layout: QVBoxLayout) -> None:
        self._scale_form = QWidget()
        form = self._form(self._scale_form)
        self._scale_edits: dict[str, QLineEdit] = {}
        for key, label in SCALE_FIELDS:
            edit_field = QLineEdit()
            form.addRow(label, edit_field)
            self._scale_edits[key] = edit_field
        self._scale_transport = QComboBox()
        self._describe_combo(self._scale_transport, "Способ связи")
        for transport, name in SCALE_TRANSPORT_NAMES.items():
            self._scale_transport.addItem(name, transport)
        form.addRow("Способ связи", self._scale_transport)
        self._scale_profile = QComboBox()
        self._describe_combo(self._scale_profile, "Ассортимент")
        form.addRow("Ассортимент", self._scale_profile)
        self._scale_enabled = QComboBox()
        self._describe_combo(self._scale_enabled, "Включить в выгрузку")
        self._scale_enabled.addItems(["Да", "Нет"])
        form.addRow("Включить в выгрузку", self._scale_enabled)
        self._scale_password = QLineEdit()
        self._scale_password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (
            self._scale_password,
            *self._scale_edits.values(),
        ):
            field.textChanged.connect(
                lambda _text: self.context.mark_form_edited("scale")
            )
        self._scale_profile.currentTextChanged.connect(
            lambda _text: self.context.mark_form_edited("scale")
        )
        self._scale_transport.currentIndexChanged.connect(
            lambda _index: self.context.mark_form_edited("scale")
        )
        self._scale_enabled.currentTextChanged.connect(
            lambda _text: self.context.mark_form_edited("scale")
        )
        form.addRow("Пароль (пусто — оставить прежний)", self._scale_password)

        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(10)

        self._build_connection_options(advanced_layout)
        self._build_write_options(advanced_layout)
        self._build_verification_options(advanced_layout)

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

    def _build_connection_options(self, advanced_layout: QVBoxLayout) -> None:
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
        self._describe_combo(
            self._scale_udp_read_retries, "Повторы чтения при таймауте UDP"
        )
        self._scale_udp_read_retries.currentIndexChanged.connect(
            lambda _index: self.context.mark_form_edited("scale")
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

    def _build_write_options(self, advanced_layout: QVBoxLayout) -> None:
        writing_group, writing_layout = self._scale_group("Запись на весы")
        self._scale_batch = QCheckBox("Записывать товары блоками")
        self._scale_batch.setToolTip(
            "Записывать изменённые товары группами до шести, строки описаний "
            "группами до восьми."
        )
        self._scale_batch.toggled.connect(
            lambda _checked: self.context.mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_batch)
        self._scale_fast_load = QCheckBox("Использовать режим быстрой загрузки")
        self._scale_fast_load.setToolTip(
            "На время записи и сверки весы приостанавливают взвешивание и печать. "
            "Для массовой выгрузки можно сочетать с записью блоками."
        )
        self._scale_fast_load.toggled.connect(
            lambda _checked: self.context.mark_form_edited("scale")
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
            lambda _checked: self.context.mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_upload_shelf_life)
        self._scale_upload_descriptions = QCheckBox("Выгружать описания товаров")
        self._scale_upload_descriptions.setToolTip(
            "Требуется раскладка с сообщениями. Приложение использует номер ПЛУ "
            "как номер сообщения. Эти номера должны быть зарезервированы под "
            "описания и не использоваться другими товарами."
        )
        self._scale_upload_descriptions.toggled.connect(
            lambda _checked: self.context.mark_form_edited("scale")
        )
        writing_layout.addWidget(self._scale_upload_descriptions)
        advanced_layout.addWidget(writing_group)

    def _build_verification_options(self, advanced_layout: QVBoxLayout) -> None:
        checks_group, checks_layout = self._scale_group("Проверки")
        self._scale_verify_plu = QCheckBox("Сверять ПЛУ после записи")
        self._scale_verify_messages = QCheckBox("Сверять описания после записи")
        for checkbox in (self._scale_verify_plu, self._scale_verify_messages):
            checkbox.setToolTip(
                "Без сверки результат определяется по ответу весов на команду записи."
            )
            checkbox.toggled.connect(
                lambda _checked: self.context.mark_form_edited("scale")
            )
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
            lambda _checked: self.context.mark_form_edited("scale")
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
            lambda _checked: self.context.mark_form_edited("scale")
        )
        checks_layout.addWidget(self._scale_lookup_new_only)
        self._scale_verify_item_code.toggled.connect(
            self._scale_lookup_new_only.setEnabled
        )
        advanced_layout.addWidget(checks_group)

    def _build_diagnostics(self, layout: QVBoxLayout) -> None:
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

    def _open_scale_form(self, key: str | None) -> None:
        if not self.context.service.profiles:
            self.context.set_error(self._scale_error, "Сначала создайте ассортимент.")
            return
        if self.context.form_open() and self._scale_form.isHidden():
            self.context.set_error(
                self._scale_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        if not self._scale_form.isHidden():
            if key == self._editing_scale:
                self._scale_edits["name"].setFocus()
            else:
                self.context.set_error(
                    self._scale_error,
                    "Сначала сохраните или закройте текущую форму.",
                )
            return
        try:
            old = section(self.context.service.scales[key], key) if key else {}
        except ValueError as error:
            self.context.set_error(self._scale_error, str(error))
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
            "profile": next(iter(self.context.service.profiles))
            if len(self.context.service.profiles) == 1
            else "",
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
        for profile in self.context.service.profiles:
            self._scale_profile.addItem(self.context.profile_title(profile), profile)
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
        self.context.edited_forms.discard("scale")
        self.context.set_error(self._scale_error, "")
        self._scale_form.show()
        self.context.update_actions_enabled()
        name_edit = self._scale_edits["name"]
        name_edit.setFocus()
        QTimer.singleShot(
            0,
            name_edit,
            lambda: self.scroll().ensureWidgetVisible(name_edit, 0, 72),
        )

    def _cancel_scale(self) -> None:
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self.context.edited_forms.discard("scale")
        self.context.set_error(self._scale_error, "")
        self.context.update_actions_enabled()

    def _save_scale(self) -> None:
        key = self._editing_scale
        try:
            old = section(self.context.service.scales[key], key) if key else {}
        except ValueError as error:
            self.context.set_error(self._scale_error, str(error))
            return
        raw = {field: edit.text() for field, edit in self._scale_edits.items()}
        raw["profile"] = self._scale_profile.currentData()
        raw["enabled"] = self._scale_enabled.currentText()
        before = self.context.service.pending.copy()
        try:
            transport = self._scale_transport.currentData()
            if transport not in SCALE_TRANSPORT_NAMES:
                raise ValueError("Выберите способ связи.")
            if raw["profile"] not in self.context.service.profiles:
                raise ValueError("Выберите ассортимент.")
            name = key or f"scale_{uuid4().hex}"
            password = self._scale_password.text()
            if password and (
                len(password) > 4 or not password.isascii() or not password.isdecimal()
            ):
                raise ValueError(
                    "Пароль весов должен содержать от одной до четырёх цифр."
                )
            draft = ScaleDraft.from_table({**old, **raw})
            draft.transport = transport
            draft.timeout = raw["timeout"].strip().replace(",", ".") or "1.0"
            draft.enabled = raw["enabled"] == "Да"
            draft.batch_upload = self._scale_batch.isChecked()
            draft.fast_load = self._scale_fast_load.isChecked()
            draft.lookup_new_plu_only = self._scale_lookup_new_only.isChecked()
            draft.verify_item_code = self._scale_verify_item_code.isChecked()
            draft.verify_plu = self._scale_verify_plu.isChecked()
            draft.verify_messages = self._scale_verify_messages.isChecked()
            draft.udp_read_retries = self._scale_udp_read_retries.currentData()
            draft.upload_descriptions = self._scale_upload_descriptions.isChecked()
            draft.upload_shelf_life = self._scale_upload_shelf_life.isChecked()
            draft.password_env = self.context.service.secret_ref(
                password, old.get("password_env")
            )
            entry = draft.to_table()
            try:
                scale = load_scale(name, entry, self.context.service.profiles)
            except ValueError:
                self._scale_advanced_button.setChecked(True)
                raise
            entry["timeout"] = scale.timeout
            self.context.persist(scales={**self.context.service.scales, name: entry})
        except (OSError, ValueError) as error:
            self.context.service.pending = before
            self.context.set_error(self._scale_error, describe_error(error))
            return
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self.context.edited_forms.discard("scale")
        self.context.set_error(self._scale_error, "")
        self.context.saved("Весы сохранены.")
        self._select_key(self._scale_list, name)

    def _edit_scale(self) -> None:
        key = self._selected_key(self._scale_list)
        if key is not None:
            self._open_scale_form(key)

    def _remove_scale(self) -> None:
        if self.context.form_open():
            self.context.set_error(
                self._scale_error, "Сначала сохраните или закройте открытую форму."
            )
            return
        key = self._selected_key(self._scale_list)
        if key is None:
            return
        if not self.context.confirm_removal("Удалить выбранные весы из программы?"):
            return
        try:
            self.context.persist(
                scales={
                    name: scale
                    for name, scale in self.context.service.scales.items()
                    if name != key
                },
                scale_groups=self._scale_groups_without(key),
            )
        except (OSError, ValueError) as error:
            self.context.set_error(self._scale_error, describe_error(error))
            return
        if self._editing_scale == key:
            self._scale_form.hide()
            self._editing_scale = None
            self.context.edited_forms.discard("scale")
        self.context.set_error(self._scale_error, "")
        self.context.saved("Весы удалены из программы.")

    def _scale_groups_without(self, key: str) -> dict[str, Any]:
        groups: dict[str, Any] = {}
        for group_key, entry in self.context.service.scale_groups.items():
            if isinstance(entry, dict):
                members = entry.get("members")
                if isinstance(members, list):
                    entry = {
                        **entry,
                        "members": [member for member in members if member != key],
                    }
            groups[group_key] = entry
        return groups

    def _read_settings_for_scale(self, key: str) -> Settings | None:
        try:
            entry = section(self.context.service.scales[key], key)
            return parse_settings(
                {
                    "sources": self.context.service.sources,
                    "mappings": self.context.service.mappings,
                    "profiles": self.context.service.profiles,
                    "scales": {key: {**entry, "enabled": True}},
                }
            )
        except (KeyError, ValueError) as error:
            self.context.set_error(self._scale_error, describe_error(error))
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
        get_secret = self.context.snapshot_secrets()

        def read(_: Trace) -> list[ScalePlanOutcome]:
            return plan_scales(
                settings,
                [key],
                get_secret,
                diagnostics_directory=self.directory,
            )

        def show(results: list[ScalePlanOutcome]) -> None:
            (outcome,) = results
            self._write_plan_output.setPlainText(format_write_plan(outcome))
            self.context.status.setText(
                "План записи не построен."
                if outcome.error
                else "Данные на весах не изменились."
            )
            self._write_plan_dialog.open()

        self.context.start_read(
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
        get_secret = self.context.snapshot_secrets()

        def read(trace: Trace) -> int:
            with operation_lock("exchange"):
                return check_scale(scale, get_secret(scale.password_env), trace=trace)

        def show(capacity: int) -> None:
            self.context.service.checked_scales.add(key)
            self.context.record_check("scale", key, ScaleMapCheckStatus.PASSED)
            self.context.update_actions_enabled()
            self.context.status.setText(
                f"{scale.name}: на связи, вместимость — {capacity} ПЛУ."
            )

        def failed() -> None:
            self.context.service.checked_scales.discard(key)
            self.context.record_check(
                "scale",
                key,
                ScaleMapCheckStatus.FAILED,
                self._scale_error.text() or "Проверка не пройдена",
            )
            self.context.update_actions_enabled()

        self.context.service.checked_scales.discard(key)
        self.context.record_check("scale", key, ScaleMapCheckStatus.PENDING)
        self.context.update_actions_enabled()
        self.context.start_read(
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
                self.context.dialog_parent,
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
            self.context.service.checked_labels.add(key)
            self.context.record_check("label", key, ScaleMapCheckStatus.PASSED)
            self.context.update_setup_route()
            self.context.status.setText(
                "Контрольная этикетка отмечена как проверенная."
            )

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
            self.context.set_error(self._scale_error, str(error))
            return
        get_secret = self.context.snapshot_secrets()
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
            self._scale_report = self.last_report()
            self._diagnostic_output.setPlainText(text)
            self._diagnostic_copy.setEnabled(bool(self._scale_report))
            self.context.status.clear()

        self.context.start_read(
            "Диагностика связи с весами…",
            read,
            show,
            error_label=self._scale_error,
            on_failure=lambda: show("Диагностика прервана. См. сообщение об ошибке."),
            transport=scale.transport.value,
        )

    def _map_check(self, kind: str, key: str | None, title: str) -> ScaleMapCheck:
        mark = self.context.service.check_marks.get((kind, key)) if key else None
        passed = key is not None and (
            (kind == "source" and key in self.context.service.source_checked)
            or (kind == "profile" and key in self.context.service.checked_profiles)
            or (kind == "scale" and key in self.context.service.checked_scales)
            or (kind == "label" and key in self.context.service.checked_labels)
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
        for scale_id in self.context.service.scales:
            raw = self.context.service.scales.get(scale_id)
            profile_id: object = None
            mapping_id: object = None
            source_id: object = None
            if isinstance(raw, Mapping):
                profile_id = raw.get("profile")
                raw_profile = (
                    self.context.service.profiles.get(profile_id)
                    if isinstance(profile_id, str)
                    else None
                )
                if not isinstance(raw_profile, Mapping):
                    raw_profile = None
                if raw_profile is not None:
                    mapping_id = raw_profile.get("mapping")
                raw_mapping = (
                    self.context.service.mappings.get(mapping_id)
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
        if not self.map_enabled():
            return
        entries = scale_map_entries(
            self.context.service.sources,
            self.context.service.mappings,
            self.context.service.profiles,
            self.context.service.scales,
            self._scale_map_checks(),
        )
        choice = show_scale_map(entries, self.context.dialog_parent)
        if choice is not None:
            self.route(choice)
