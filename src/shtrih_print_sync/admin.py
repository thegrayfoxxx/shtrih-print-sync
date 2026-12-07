"""Настройки источника, профилей и весов внутри главного окна."""

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .catalog import Product
from .config import ScaleTransport, load_profile, load_source, section
from .jobs import (
    SOURCE_ERRORS,
    SecretReader,
    describe_error,
    open_source,
    preview_catalog,
)
from .local import LocalSettings
from .profile_discovery import PublishedSchema, discover_schema
from .profile_wizard import (
    DraftProfile,
    ProfileWizard,
    fill_product_table,
    product_table,
)

PROFILE_FIELDS = (
    ("entity", "Набор весовых товаров"),
    ("filter", "Отбор товаров OData"),
    ("plu", "Поле номера ПЛУ"),
    ("code", "Поле кода для этикетки"),
    ("name", "Поле наименования"),
    ("price", "Поле цены за кг (если в товаре)"),
    ("product_key", "Ключ товара (если цены отдельно)"),
    ("prices_entity", "Отдельный набор актуальных цен"),
    ("prices_product_key", "Ключ товара в наборе цен"),
    ("prices_value", "Поле цены в наборе цен"),
    ("prices_filter", "Отбор цен OData (необязательно)"),
)
SCALE_FIELDS = (
    ("name", "Название на экране кассира"),
    ("host", "IPv4-адрес весов"),
    ("port", "Порт весов"),
    ("local_port", "Локальный порт (0 — автоматически)"),
)
SCALE_TRANSPORT_NAMES = {
    ScaleTransport.UDP.value: "Прямой UDP",
    ScaleTransport.DRIVER.value: "Через DrvLP",
}


class SettingsPage(QWidget):
    saved = Signal()
    busy_changed = Signal(bool)

    def __init__(self, storage: LocalSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="settings"
        )
        self._job: Future[Any] | None = None
        self._show_result: Callable[[Any], None] | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._poll)
        self._source: dict[str, Any] = {}
        self._profiles: dict[str, Any] = {}
        self._scales: dict[str, Any] = {}
        self._pending: dict[str, str] = {}
        self._loaded = False
        self._unlocked = False
        self._dirty = False
        self._running = False
        self._edited_forms: set[str] = set()
        self._editing_profile: str | None = None
        self._editing_scale: str | None = None
        self._build()
        self._lock()

    @property
    def dirty(self) -> bool:
        """Есть ли несохранённые изменения настроек (пароль сюда не входит)."""
        return self._dirty or bool(self._edited_forms) or not self._wizard.isHidden()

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
        subtitle = QLabel(
            "Источник 1С, профили товаров и весы. Настройки сохраняются локально."
        )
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
        self._tabs = QTabWidget()
        for title, panel in (
            ("Источник 1С", self._build_source_panel()),
            ("Профили товаров", self._build_profiles_panel()),
            ("Весы", self._build_scales_panel()),
            ("Доступ", self._build_password_panel()),
        ):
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
            index = self._tabs.addTab(scroll, title)
            if title == "Источник 1С":
                self._source_tab = index
            elif title == "Профили товаров":
                self._profiles_tab = index
                self._profiles_scroll = scroll
        editor.addWidget(self._tabs, 1)
        self._operation_error = self._error_label()
        editor.addWidget(self._operation_error)
        self._save_error = self._error_label()
        editor.addWidget(self._save_error)
        footer = QHBoxLayout()
        self._status = QLabel()
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        footer.addWidget(self._status, 1)
        self._save_button = QPushButton("Сохранить")
        self._save_button.setObjectName("primaryButton")
        self._save_button.clicked.connect(self._save)
        footer.addWidget(self._save_button)
        footer.addWidget(self._wizard.navigation)
        self._wizard.navigation.hide()
        self._tabs.currentChanged.connect(self._sync_wizard_controls)
        editor.addLayout(footer)
        layout.addWidget(self._editor, 1)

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
        self._auth_button = QPushButton()
        self._auth_button.setObjectName("primaryButton")
        self._auth_button.clicked.connect(self._submit_auth)

        layout.addWidget(self._auth_title)
        layout.addWidget(self._auth_hint)
        layout.addWidget(self._auth_fields)
        layout.addWidget(self._auth_error)
        layout.addWidget(self._auth_button)
        return panel

    def _build_source_panel(self) -> QFrame:
        panel, layout = self._panel("Источник 1С")
        row = QHBoxLayout()
        self._source_label = QLabel()
        self._source_label.setTextFormat(Qt.TextFormat.PlainText)
        self._source_label.setWordWrap(True)
        row.addWidget(self._source_label, 1)
        self._source_button = QPushButton("Настроить 1С…")
        self._source_button.setObjectName("secondaryButton")
        self._source_button.clicked.connect(self._open_source_form)
        row.addWidget(self._source_button)
        layout.addLayout(row)

        self._source_form = QWidget()
        form = self._form(self._source_form)
        self._source_url = QLineEdit()
        self._source_user = QLineEdit()
        self._source_password = QLineEdit()
        self._source_password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (self._source_url, self._source_user, self._source_password):
            field.textChanged.connect(lambda _text: self._mark_form_edited("source"))
        form.addRow("HTTPS-адрес приложения УНФ", self._source_url)
        form.addRow("Логин (пусто — оставить прежний)", self._source_user)
        form.addRow("Пароль (пусто — оставить прежний)", self._source_password)
        form.addRow(
            self._form_buttons("Применить", self._save_source, self._cancel_source)
        )
        self._source_error = self._error_label()
        layout.addWidget(self._source_form)
        layout.addWidget(self._source_error)
        self._source_form.hide()

        self._connect_button = QPushButton("Подключить УНФ")
        self._connect_button.setObjectName("primaryButton")
        self._connect_button.clicked.connect(self._start_wizard)
        layout.addWidget(self._connect_button)

        advanced_button = QPushButton("Расширенные настройки")
        advanced_button.setCheckable(True)
        layout.addWidget(advanced_button)
        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced.hide()
        advanced_button.toggled.connect(advanced.setVisible)
        layout.addWidget(advanced)
        metadata = QHBoxLayout()
        self._metadata_entity = QLineEdit()
        self._metadata_entity.setPlaceholderText("Имя набора; пусто — список наборов")
        self._metadata_button = QPushButton("Посмотреть метаданные")
        self._metadata_button.setObjectName("secondaryButton")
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
        panel, outer = self._panel("Профили товаров")
        self._profile_standard = QWidget()
        layout = QVBoxLayout(self._profile_standard)
        layout.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._profile_standard)
        self._wizard = ProfileWizard()
        self._wizard.preview_requested.connect(self._review_wizard)
        self._wizard.profile_confirmed.connect(self._confirm_wizard)
        self._wizard.cancelled.connect(self._cancel_wizard)
        outer.addWidget(self._wizard)
        self._wizard.hide()
        row = QHBoxLayout()
        self._profile_list = QListWidget()
        self._profile_list.setMinimumHeight(110)
        row.addWidget(self._profile_list, 1)
        side = QVBoxLayout()
        self._profile_wizard_button = QPushButton("Подключить УНФ")
        self._profile_wizard_button.setObjectName("primaryButton")
        self._profile_wizard_button.clicked.connect(self._start_wizard)
        side.addWidget(self._profile_wizard_button)
        advanced_button = QPushButton("Расширенные настройки")
        advanced_button.setCheckable(True)
        side.addWidget(advanced_button)
        manual = QWidget()
        manual_layout = QVBoxLayout(manual)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        manual.hide()
        advanced_button.toggled.connect(manual.setVisible)
        side.addWidget(manual)
        add = QPushButton("Добавить вручную…")
        add.setObjectName("secondaryButton")
        add.clicked.connect(lambda: self._open_profile_form(None))
        edit = QPushButton("Изменить…")
        edit.setObjectName("secondaryButton")
        edit.clicked.connect(self._edit_profile)
        remove = QPushButton("Убрать")
        remove.setObjectName("dangerButton")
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
        self._profile_edits: dict[str, QLineEdit] = {}
        for key, label in PROFILE_FIELDS:
            edit_field = QLineEdit()
            form.addRow(label, edit_field)
            self._profile_edits[key] = edit_field
        for field in (self._profile_id, *self._profile_edits.values()):
            field.textChanged.connect(lambda _text: self._mark_form_edited("profile"))
        form.addRow(
            self._form_buttons("Применить", self._save_profile, self._cancel_profile)
        )
        self._profile_error = self._error_label()
        layout.addWidget(self._profile_form)
        layout.addWidget(self._profile_error)
        self._profile_form.hide()

        preview_row = QHBoxLayout()
        preview_row.addStretch(1)
        self._preview_button = QPushButton("Проверить товары из 1С")
        self._preview_button.setObjectName("secondaryButton")
        self._preview_button.clicked.connect(self._read_preview)
        preview_row.addWidget(self._preview_button)
        layout.addLayout(preview_row)
        self._preview_box = product_table()
        self._preview_box.hide()
        layout.addWidget(self._preview_box)
        return panel

    def _build_scales_panel(self) -> QFrame:
        panel, layout = self._panel("Весы")
        row = QHBoxLayout()
        self._scale_list = QListWidget()
        self._scale_list.setMinimumHeight(110)
        row.addWidget(self._scale_list, 1)
        side = QVBoxLayout()
        add = QPushButton("Добавить…")
        add.setObjectName("secondaryButton")
        add.clicked.connect(lambda: self._open_scale_form(None))
        edit = QPushButton("Изменить…")
        edit.setObjectName("secondaryButton")
        edit.clicked.connect(self._edit_scale)
        remove = QPushButton("Убрать")
        remove.setObjectName("dangerButton")
        remove.clicked.connect(self._remove_scale)
        side.addWidget(add)
        side.addWidget(edit)
        side.addWidget(remove)
        side.addStretch(1)
        row.addLayout(side)
        layout.addLayout(row)

        self._scale_form = QWidget()
        form = self._form(self._scale_form)
        self._scale_id_label = QLabel("Идентификатор весов")
        self._scale_id = QLineEdit()
        form.addRow(self._scale_id_label, self._scale_id)
        self._scale_transport = QComboBox()
        for transport, name in SCALE_TRANSPORT_NAMES.items():
            self._scale_transport.addItem(name, transport)
        form.addRow("Способ связи", self._scale_transport)
        self._scale_edits: dict[str, QLineEdit] = {}
        for key, label in SCALE_FIELDS:
            edit_field = QLineEdit()
            form.addRow(label, edit_field)
            self._scale_edits[key] = edit_field
        self._scale_profile = QComboBox()
        form.addRow("Профиль товаров", self._scale_profile)
        self._scale_enabled = QComboBox()
        self._scale_enabled.addItems(["Да", "Нет"])
        form.addRow("Включить в выгрузку", self._scale_enabled)
        self._scale_password = QLineEdit()
        self._scale_password.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (
            self._scale_id,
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
        form.addRow(
            self._form_buttons("Применить", self._save_scale, self._cancel_scale)
        )
        self._scale_error = self._error_label()
        layout.addWidget(self._scale_form)
        layout.addWidget(self._scale_error)
        self._scale_form.hide()
        return panel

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
        button = QPushButton("Сменить пароль")
        button.setObjectName("secondaryButton")
        button.clicked.connect(self._change_password)
        row.addWidget(button)
        layout.addWidget(hint)
        layout.addLayout(form)
        layout.addWidget(self._password_error)
        layout.addLayout(row)
        return panel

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
        save = QPushButton(save_text)
        save.setObjectName("primaryButton")
        save.clicked.connect(save_slot)
        cancel = QPushButton("Отмена")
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
        self._status.setText("Есть несохранённые изменения." if self.dirty else "")
        self._editor.hide()
        self._auth_panel.show()
        self._configure_auth()
        self._update_actions_enabled()

    def _configure_auth(self) -> None:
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
        self._auth_hint.setText("Задайте пароль настроек (от 8 до 128 символов).")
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

    def _ensure_loaded(self) -> str | None:
        if self._loaded:
            return None
        try:
            data = self.storage.read()
            source = section(data.get("source"), "source")
            profiles = section(data.get("profiles"), "profiles")
            scales = section(data.get("scales"), "scales")
        except (OSError, ValueError) as error:
            return describe_error(error)
        self._source = source
        self._profiles = profiles
        self._scales = scales
        self._pending.clear()
        self._dirty = False
        self._loaded = True
        self._reset_forms()
        self._refresh()
        self._status.setText("")
        self._set_error(self._save_error, "")
        return None

    def _reset_forms(self) -> None:
        self._wizard.invalidate()
        self._wizard.hide()
        self._profile_standard.show()
        self._source_form.hide()
        self._source_password.clear()
        self._set_error(self._source_error, "")
        self._profile_form.hide()
        self._editing_profile = None
        self._set_error(self._profile_error, "")
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self._set_error(self._scale_error, "")
        self._password_new.clear()
        self._password_confirm.clear()
        self._set_error(self._password_error, "")
        self._metadata_entity.clear()
        self._metadata_box.clear()
        self._metadata_box.hide()
        self._preview_box.setRowCount(0)
        self._preview_box.hide()
        self._edited_forms.clear()
        self._set_error(self._operation_error, "")
        self._update_actions_enabled()

    def _open_source_form(self) -> None:
        if not self._source_form.isHidden():
            self._source_url.setFocus()
            return
        self._source_url.setText(str(self._source.get("url", "")))
        self._source_user.clear()
        self._source_password.clear()
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
        self._source_form.show()
        self._update_actions_enabled()
        self._source_url.setFocus()

    def _cancel_source(self) -> None:
        self._source_password.clear()
        self._source_form.hide()
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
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

    def _save_source(self) -> None:
        before = self._pending.copy()
        try:
            candidate: dict[str, Any] = {
                "url": self._source_url.text(),
                "username_env": self._secret_ref(
                    self._source_user.text().strip(), self._source.get("username_env")
                ),
                "password_env": self._secret_ref(
                    self._source_password.text(), self._source.get("password_env")
                ),
            }
            load_source(candidate)
        except ValueError as error:
            self._pending = before
            self._set_error(self._source_error, str(error))
            return
        self._source = candidate
        if not self._wizard.isHidden():
            self._cancel_wizard()
        self._source_password.clear()
        self._source_form.hide()
        self._edited_forms.discard("source")
        self._set_error(self._source_error, "")
        self._update_actions_enabled()
        self._touch()
        self._refresh()

    def _open_profile_form(self, key: str | None) -> None:
        if not self._profile_form.isHidden():
            if key == self._editing_profile:
                target = (
                    self._profile_id if key is None else self._profile_edits["entity"]
                )
                target.setFocus()
            else:
                self._set_error(
                    self._profile_error,
                    "Сначала примените или отмените текущую форму.",
                )
            return
        try:
            values = (
                dict(section(self._profiles.get(key, {}), "Профиль")) if key else {}
            )
            if "prices" in values:
                prices = section(values["prices"], "prices")
                values.update(
                    {f"prices_{name}": value for name, value in prices.items()}
                )
        except ValueError as error:
            self._set_error(self._profile_error, str(error))
            return
        self._editing_profile = key
        is_new = key is None
        self._profile_id_label.setVisible(is_new)
        self._profile_id.setVisible(is_new)
        self._profile_id.clear()
        for field, edit in self._profile_edits.items():
            edit.setText(str(values.get(field, "")))
        self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._profile_form.show()
        self._update_actions_enabled()
        target = self._profile_id if is_new else self._profile_edits["entity"]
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
            candidate: dict[str, Any] = {
                field: value
                for field, value in raw.items()
                if value.strip() and not field.startswith("prices_")
            }
            prices: dict[str, Any] = {
                field.removeprefix("prices_"): value
                for field, value in raw.items()
                if value.strip() and field.startswith("prices_")
            }
            if prices:
                candidate["prices"] = prices
            load_profile(candidate)
        except ValueError as error:
            self._set_error(self._profile_error, str(error))
            return
        self._profiles[name] = candidate
        self._profile_form.hide()
        self._editing_profile = None
        self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._update_actions_enabled()
        self._touch()
        self._refresh()
        self._select_key(self._profile_list, name)

    def _edit_profile(self) -> None:
        key = self._selected_key(self._profile_list)
        if key is not None:
            self._open_profile_form(key)

    def _remove_profile(self) -> None:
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
            self._set_error(self._profile_error, "Этот профиль назначен весам.")
            return
        del self._profiles[key]
        if self._editing_profile == key:
            self._profile_form.hide()
            self._editing_profile = None
            self._edited_forms.discard("profile")
        self._set_error(self._profile_error, "")
        self._update_actions_enabled()
        self._touch()
        self._refresh()

    def _open_scale_form(self, key: str | None) -> None:
        if not self._profiles:
            self._set_error(self._scale_error, "Сначала добавьте профиль товаров.")
            return
        if not self._scale_form.isHidden():
            if key == self._editing_scale:
                target = self._scale_id if key is None else self._scale_edits["name"]
                target.setFocus()
            else:
                self._set_error(
                    self._scale_error,
                    "Сначала примените или отмените текущую форму.",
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
            "transport": ScaleTransport.UDP.value,
            "profile": next(iter(self._profiles)),
            **old,
        }
        values["enabled"] = "Да" if old.get("enabled", True) else "Нет"
        self._editing_scale = key
        is_new = key is None
        self._scale_id_label.setVisible(is_new)
        self._scale_id.setVisible(is_new)
        self._scale_id.clear()
        self._scale_transport.setCurrentIndex(
            self._scale_transport.findData(values["transport"])
        )
        for field, edit in self._scale_edits.items():
            edit.setText(str(values.get(field, "")))
        self._scale_profile.clear()
        self._scale_profile.addItems(list(self._profiles))
        profile = str(values.get("profile", ""))
        if profile and profile not in self._profiles:
            self._scale_profile.addItem(profile)
        self._scale_profile.setCurrentText(profile)
        self._scale_enabled.setCurrentText(str(values["enabled"]))
        self._scale_password.clear()
        self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._scale_form.show()
        self._update_actions_enabled()
        target = self._scale_id if is_new else self._scale_edits["name"]
        target.setFocus()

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
        raw["profile"] = self._scale_profile.currentText()
        raw["enabled"] = self._scale_enabled.currentText()
        try:
            transport = self._scale_transport.currentData()
            if transport not in SCALE_TRANSPORT_NAMES:
                raise ValueError("Выберите способ связи.")
            if raw["profile"] not in self._profiles:
                raise ValueError("Сначала добавьте профиль товаров.")
            name = key or self._new_id(self._scale_id.text(), self._scales)
            password = self._scale_password.text()
            if password and (
                len(password) > 4 or not password.isascii() or not password.isdecimal()
            ):
                raise ValueError(
                    "Пароль весов должен содержать от одной до четырёх цифр."
                )
            entry: dict[str, Any] = {
                **raw,
                "transport": transport,
                "enabled": raw["enabled"] == "Да",
                "password_env": self._secret_ref(password, old.get("password_env")),
            }
            self._scales[name] = entry
        except ValueError as error:
            self._set_error(self._scale_error, str(error))
            return
        self._scale_form.hide()
        self._editing_scale = None
        self._scale_password.clear()
        self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._update_actions_enabled()
        self._touch()
        self._refresh()
        self._select_key(self._scale_list, name)

    def _edit_scale(self) -> None:
        key = self._selected_key(self._scale_list)
        if key is not None:
            self._open_scale_form(key)

    def _remove_scale(self) -> None:
        key = self._selected_key(self._scale_list)
        if key is None:
            return
        del self._scales[key]
        if self._editing_scale == key:
            self._scale_form.hide()
            self._editing_scale = None
            self._edited_forms.discard("scale")
        self._set_error(self._scale_error, "")
        self._update_actions_enabled()
        self._touch()
        self._refresh()

    @staticmethod
    def _new_id(value: str, entries: dict[str, Any]) -> str:
        key = value.strip()
        if not key.isidentifier() or key in entries:
            raise ValueError(
                "Укажите уникальный идентификатор из букв, цифр и подчёркиваний; "
                "он не должен начинаться с цифры."
            )
        return key

    def _touch(self) -> None:
        self._dirty = True
        self._status.setText("Есть несохранённые изменения.")

    def _mark_form_edited(self, form: str) -> None:
        self._edited_forms.add(form)

    def _form_open(self) -> bool:
        return not (
            self._source_form.isHidden()
            and self._profile_form.isHidden()
            and self._scale_form.isHidden()
            and self._wizard.isHidden()
        )

    def _update_actions_enabled(self) -> None:
        form_open = self._form_open()
        enabled = self._unlocked and not self._running and not form_open
        self._preview_button.setEnabled(enabled)
        self._metadata_button.setEnabled(enabled)
        self._connect_button.setEnabled(enabled)
        self._profile_wizard_button.setEnabled(enabled)
        self._save_button.setEnabled(enabled)
        self._save_button.setToolTip(
            "Сначала примените или отмените открытые формы." if form_open else ""
        )
        self._sync_wizard_controls()

    def _sync_wizard_controls(self) -> None:
        in_wizard = (
            self._tabs.currentIndex() == self._profiles_tab
            and not self._wizard.isHidden()
        )
        self._wizard.navigation.setVisible(in_wizard)
        self._wizard.navigation.setEnabled(not self._running)
        self._save_button.setVisible(not in_wizard)

    def _refresh(self) -> None:
        self._source_label.setText(
            f"Источник: {self._source.get('url', 'не настроен')}"
        )
        profile_key = self._selected_key(self._profile_list)
        scale_key = self._selected_key(self._scale_list)

        self._profile_list.clear()
        for key in self._profiles:
            item = QListWidgetItem(key)
            item.setData(Qt.ItemDataRole.UserRole, key)
            self._profile_list.addItem(item)

        self._scale_list.clear()
        for key, entry in self._scales.items():
            scale = entry if isinstance(entry, dict) else {}
            name = scale.get("name", key)
            state = "" if scale.get("enabled", True) else " (отключены)"
            transport = str(scale.get("transport", ScaleTransport.UDP))
            mode = SCALE_TRANSPORT_NAMES.get(transport, "способ связи не выбран")
            item = QListWidgetItem(f"{name} · {mode}{state}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            self._scale_list.addItem(item)

        if profile_key is not None:
            self._select_key(self._profile_list, profile_key)
        if scale_key is not None:
            self._select_key(self._scale_list, scale_key)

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

    def _start_wizard(self) -> None:
        if not self._source.get("url"):
            self._tabs.setCurrentIndex(self._source_tab)
            self._open_source_form()
            self._status.setText(
                "Введите адрес УНФ и учётные данные, затем нажмите «Применить»."
            )
            return
        try:
            source = load_source(self._source)
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        get_secret = self._snapshot_secrets()

        async def read() -> PublishedSchema:
            async with open_source(source, get_secret) as infobase:
                return await discover_schema(infobase)

        self._start_read(
            "Подключение к УНФ…", lambda: asyncio.run(read()), self._show_wizard
        )

    def _show_wizard(self, schema: PublishedSchema) -> None:
        name = "retail"
        suffix = 2
        while name in self._profiles:
            name = f"retail_{suffix}"
            suffix += 1
        self._wizard.begin(schema, name)
        self._profile_standard.hide()
        self._wizard.show()
        self._tabs.setCurrentIndex(self._profiles_tab)
        self._profiles_scroll.verticalScrollBar().setValue(0)
        self._status.setText("Источник 1С отвечает. Проверьте поля и вид цены.")
        self._update_actions_enabled()

    def _review_wizard(self) -> None:
        self._wizard.invalidate()
        try:
            draft = self._wizard.proposal()
            self._new_id(draft[0], self._profiles)
            source = load_source(self._source)
            profile = load_profile(draft[1])
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        get_secret = self._snapshot_secrets()
        self._start_read(
            "Проверка всего ассортимента из 1С…",
            lambda: asyncio.run(preview_catalog(source, profile, get_secret)),
            lambda products: self._show_wizard_review(draft, products),
        )

    def _show_wizard_review(self, draft: DraftProfile, products: list[Product]) -> None:
        self._wizard.show_review(draft, products)
        self._status.setText("Сверьте ПЛУ, код для этикетки и цену за кг.")
        QTimer.singleShot(0, self._scroll_to_review)

    def _scroll_to_review(self) -> None:
        if self._wizard.reviewed is not None:
            self._profiles_scroll.ensureWidgetVisible(self._wizard.agreed, 0, 12)

    def _confirm_wizard(self) -> None:
        reviewed = self._wizard.reviewed
        if reviewed is None or not self._wizard.agreed.isChecked():
            return
        key, profile = reviewed
        try:
            self._new_id(key, self._profiles)
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        self._profiles[key] = profile
        self._cancel_wizard()
        self._touch()
        self._refresh()
        self._select_key(self._profile_list, key)
        self._status.setText(
            "Профиль добавлен. Назначьте его весам и нажмите «Сохранить»."
        )

    def _cancel_wizard(self) -> None:
        self._wizard.invalidate()
        self._wizard.hide()
        self._profile_standard.show()
        self._set_error(self._operation_error, "")
        self._status.setText("Есть несохранённые изменения." if self.dirty else "")
        self._update_actions_enabled()

    def _read_metadata(self) -> None:
        self._set_error(self._operation_error, "")
        try:
            source = load_source(self._source)
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        entity = self._metadata_entity.text()
        get_secret = self._snapshot_secrets()

        async def read() -> str:
            try:
                async with open_source(source, get_secret) as infobase:
                    if not entity.strip():
                        return "\n".join(sorted(await infobase.entity_sets()))
                    info = await infobase.entity_type_for_set(entity.strip())
                    return "\n".join(
                        f"{field.name}: {field.type}" for field in info.properties
                    )
            except AssertionError:
                raise ValueError("1С не вернула корректные метаданные OData.") from None

        self._start_read(
            "Чтение метаданных 1С…",
            lambda: asyncio.run(read()),
            self._show_metadata,
        )

    def _show_metadata(self, text: str) -> None:
        self._status.setText("Метаданные прочитаны.")
        self._metadata_box.setPlainText(text or "Нет опубликованных данных.")
        self._metadata_box.show()

    def _read_preview(self) -> None:
        self._set_error(self._operation_error, "")
        key = self._selected_key(self._profile_list)
        if key is None or key not in self._profiles:
            self._set_error(self._operation_error, "Выберите профиль товаров.")
            return
        try:
            source = load_source(self._source)
            profile = load_profile(section(self._profiles[key], key))
        except ValueError as error:
            self._set_error(self._operation_error, str(error))
            return
        get_secret = self._snapshot_secrets()
        self._start_read(
            "Чтение товаров и цен из 1С…",
            lambda: asyncio.run(preview_catalog(source, profile, get_secret)),
            self._show_preview,
        )

    def _show_preview(self, products: list[Product]) -> None:
        self._status.setText(fill_product_table(self._preview_box, products))

    def _start_read(
        self,
        status: str,
        operation: Callable[[], Any],
        show: Callable[[Any], None],
    ) -> None:
        if self._running:
            return
        self._status.setText(status)
        self._set_error(self._operation_error, "")
        self._show_result = show
        self._set_running(True)
        try:
            self._job = self._executor.submit(operation)
        except RuntimeError as error:
            self._show_result = None
            self._set_running(False)
            self._set_error(self._operation_error, describe_error(error))
            return
        self._timer.start()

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
            result = job.result()
        except SOURCE_ERRORS as error:
            self._status.setText("Проверка не пройдена.")
            self._set_error(self._operation_error, describe_error(error))
        except Exception:
            self._status.setText("Проверка не пройдена.")
            self._set_error(self._operation_error, "Не удалось выполнить проверку 1С.")
        else:
            if show is not None:
                show(result)

    def _set_running(self, running: bool) -> None:
        if self._running == running:
            return
        self._running = running
        self._tabs.setEnabled(not running)
        self._update_actions_enabled()
        self.busy_changed.emit(running)

    def _save(self) -> None:
        if self._running or not self._unlocked or self._form_open():
            return
        try:
            self.storage.save(
                {
                    "source": self._source,
                    "profiles": self._profiles,
                    "scales": self._scales,
                },
                self._pending,
            )
        except (OSError, ValueError) as error:
            self._set_error(self._save_error, describe_error(error))
            return
        self._pending.clear()
        self._dirty = False
        self._edited_forms.clear()
        self._set_error(self._save_error, "")
        self._status.setText("Сохранено.")
        self.saved.emit()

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

    @staticmethod
    def _set_error(label: QLabel, text: str) -> None:
        label.setText(text)
        label.setVisible(bool(text))

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)
