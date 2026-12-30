"""Настройки источника, профилей и весов внутри главного окна."""

from collections.abc import Callable

from filelock import Timeout
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ...infrastructure.jobs import describe_error
from ...infrastructure.storage.local import LocalSettings
from ..widgets.icons import icon_button
from ..widgets.step import Step
from .forms import FormTools


class Access(FormTools):
    def __init__(
        self,
        *,
        set_error: Callable[[QLabel, str], None],
        update_actions_enabled: Callable[[], None],
        ensure_loaded: Callable[[], str | None],
        storage: LocalSettings,
        status: QLabel,
        dialog_parent: QStackedWidget,
        request_secrets: Callable[..., bool],
        access_changed: Callable[[bool], None],
    ) -> None:
        self._unlocked = False
        self.set_error = set_error
        self.update_actions_enabled = update_actions_enabled
        self.ensure_loaded = ensure_loaded
        self.storage = storage
        self.status = status
        self.dialog_parent = dialog_parent
        self.request_secrets = request_secrets
        self.access_changed = access_changed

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
        self._auth_confirm.setAccessibleName(self._auth_confirm_label.text())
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

    def _lock(self) -> None:
        self._unlocked = False
        self._auth_password.clear()
        self._auth_confirm.clear()
        self._password_new.clear()
        self._password_confirm.clear()
        self.set_error(self._auth_error, "")
        self.set_error(self._password_error, "")
        self.access_changed(False)
        self._configure_auth()
        self.update_actions_enabled()

    def _configure_auth(self) -> None:
        self._recovery_button.setVisible(self.storage.admin_path.exists())
        if self.storage.admin_path.exists():
            self._auth_title.setText("Настройки защищены")
            self._auth_hint.setText("Введите пароль настроек.")
            self._auth_password_label.setText("Пароль")
            self._auth_password.setAccessibleName(self._auth_password_label.text())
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
            self.set_error(self._auth_error, "Обратитесь к администратору.")
            return
        self._auth_title.setText("Первый запуск")
        self._auth_hint.setText(
            "Задайте локальный пароль редактора настроек (от 8 до 128 символов). "
            "Он не связан с паролями 1С и весов."
        )
        self._auth_password_label.setText("Новый пароль")
        self._auth_password.setAccessibleName(self._auth_password_label.text())
        self._auth_fields.show()
        self._auth_confirm_label.show()
        self._auth_confirm.show()
        self._auth_button.setText("Задать пароль")
        self._auth_button.show()
        self._auth_password.setFocus()

    def _submit_auth(self) -> None:
        self.set_error(self._auth_error, "")
        if self.storage.admin_path.exists():
            try:
                if not self.storage.check_admin_password(self._auth_password.text()):
                    self.set_error(self._auth_error, "Неверный пароль настроек.")
                    return
            except (OSError, KeyError, TypeError, ValueError):
                self.set_error(
                    self._auth_error,
                    "Не удалось прочитать локальные данные входа в настройки.",
                )
                return
        elif self.storage.path.exists():
            self.set_error(
                self._auth_error, "Отсутствуют локальные данные входа в настройки."
            )
            return
        else:
            if self._auth_password.text() != self._auth_confirm.text():
                self.set_error(self._auth_error, "Пароли не совпадают.")
                return
            try:
                self.storage.set_admin_password(self._auth_password.text())
            except (OSError, ValueError) as error:
                self.set_error(self._auth_error, describe_error(error))
                return

        error = self.ensure_loaded()
        if error is not None:
            self._lock()
            self.set_error(self._auth_error, error)
            return
        self._unlocked = True
        self._auth_password.clear()
        self._auth_confirm.clear()
        self.set_error(self._auth_error, "")
        self.access_changed(True)
        self.update_actions_enabled()

    def _secret_dialog(
        self,
        title: str,
        message: str,
        fields: list[tuple[str, bool]],
        action: str,
        apply: Callable[[list[str]], None],
        *,
        review: bool = False,
    ) -> bool:
        dialog = Step(self.dialog_parent, title)
        layout = dialog.body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        form = self._form(content)
        hint = QLabel(message)
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        form.addRow(hint)
        edits = []
        for caption, hidden in fields:
            field = QLabel(caption)
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setWordWrap(True)
            edit = QLineEdit()
            edit.setAccessibleName(caption)
            if hidden:
                edit.setEchoMode(QLineEdit.EchoMode.Password)
            form.addRow(field, edit)
            edits.append(edit)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        error = self._error_label()
        layout.addWidget(error)

        def submit() -> None:
            if (
                not dialog.isVisible()
                or self.dialog_parent.currentWidget() is not dialog
            ):
                return
            try:
                apply([edit.text() for edit in edits])
            except (OSError, ValueError) as failure:
                if review:
                    show_review(False)
                self.set_error(error, describe_error(failure))
                return
            except Timeout:
                self.set_error(error, "Настройки сейчас заняты. Повторите попытку.")
                return
            dialog.accept()

        if review:

            def show_review(confirming: bool):
                self.set_error(error, "")
                for edit in edits:
                    form.setRowVisible(edit, not confirming)
                scroll.verticalScrollBar().setValue(0)
                next_step.setVisible(not confirming)
                final.setVisible(confirming)
                if confirming:
                    back.setFocus()
                elif edits:
                    edits[0].setFocus()

            next_step = self._form_buttons(
                "Проверить замену", lambda: show_review(True), dialog.reject
            )
            layout.addWidget(next_step)
            final = QWidget()
            buttons = QHBoxLayout(final)
            back = icon_button("Назад", "back", "secondaryButton")
            back.clicked.connect(lambda: show_review(False))
            buttons.addWidget(back)
            buttons.addStretch()
            replace = icon_button(action, "save", "dangerButton")
            replace.clicked.connect(submit)
            buttons.addWidget(replace)
            layout.addWidget(final)
            final.hide()
        else:
            layout.addWidget(self._form_buttons(action, submit, dialog.reject))
        accepted = dialog.run(edits[0] if edits else scroll)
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

        if not self.request_secrets(
            "Создать код восстановления",
            "Подтвердите текущий пароль настроек. Новый код заменит прежний.",
            [("Текущий пароль", True)],
            "Создать код",
            issue,
        ):
            return
        dialog = Step(self.dialog_parent, "Код восстановления")
        layout = dialog.body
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
        dialog.run(close)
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

        if self.request_secrets(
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
            self.set_error(self._password_error, describe_error(error))
            return
        self._password_new.clear()
        self._password_confirm.clear()
        self.set_error(self._password_error, "")
        self.status.setText("Пароль настроек изменён.")
