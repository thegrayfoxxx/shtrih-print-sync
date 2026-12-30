"""Просмотр отчёта с возвратом к исходному списку в том же окне."""

from collections.abc import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .icons import icon_button
from .operator import label


class ReportStack(QStackedWidget):
    returned = Signal()

    def __init__(self, overview: QWidget, title: str, origin: QWidget):
        super().__init__()
        self.origin = origin
        self.pending: Callable[[], None] | None = None
        self.addWidget(overview)
        self.report = QWidget()
        self.addWidget(self.report)
        layout = QVBoxLayout(self.report)
        self.title = label(title, "subtitle")
        layout.addWidget(self.title)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setAccessibleName(title)
        layout.addWidget(self.text, 1)
        actions = QHBoxLayout()
        self.back = icon_button("Назад", "back", "secondaryButton")
        self.back.clicked.connect(self.return_to_list)
        actions.addWidget(self.back)
        actions.addStretch()
        self.journal = icon_button("В журнал", "journal", "secondaryButton")
        self.journal.hide()
        actions.addWidget(self.journal)
        copy = icon_button("Скопировать", "copy", "secondaryButton")
        copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self.text.toPlainText())
        )
        actions.addWidget(copy)
        self.copy = copy
        self.confirm = icon_button("Подтвердить", "success", "primaryButton")
        self.confirm.clicked.connect(self._apply)
        self.confirm.hide()
        actions.addWidget(self.confirm)
        layout.addLayout(actions)

    def ask(self, title: str, text: str, action: str, callback: Callable[[], None]):
        if self.pending is not None:
            return
        self.pending = callback
        self.title.setText(title)
        self.confirm.setText(action)
        self.confirm.show()
        self.copy.hide()
        self.back.setText("Отмена")
        self.show_report(text)
        self.back.setFocus()

    def _apply(self):
        callback = self.pending
        if callback is not None and self.report.isVisible():
            self.return_to_list()
            callback()

    def show_report(self, text: str):
        self.text.setAccessibleName(self.title.text())
        self.text.setPlainText(text)
        self.setCurrentWidget(self.report)
        self.text.setFocus()

    def return_to_list(self):
        if self.currentWidget() is not self.report:
            return
        self._reset()
        self.returned.emit()
        self.origin.setFocus()

    def _reset(self):
        self.pending = None
        self.setCurrentIndex(0)
        self.text.clear()
        self.confirm.hide()
        self.journal.hide()
        self.copy.show()
        self.back.setText("Назад")

    def keyPressEvent(self, event):
        if self.currentWidget() is self.report and event.key() == Qt.Key.Key_Escape:
            self.return_to_list()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        if self.currentWidget() is self.report:
            self._reset()
        super().hideEvent(event)
