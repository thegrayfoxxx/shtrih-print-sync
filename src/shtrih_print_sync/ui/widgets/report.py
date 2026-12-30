"""Просмотр отчёта с возвратом к исходному списку в том же окне."""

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
        copy = icon_button("Скопировать", "copy", "secondaryButton")
        copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self.text.toPlainText())
        )
        actions.addWidget(copy)
        layout.addLayout(actions)

    def show_report(self, text: str):
        self.text.setPlainText(text)
        self.setCurrentWidget(self.report)
        self.text.setFocus()

    def return_to_list(self):
        if self.currentWidget() is not self.report:
            return
        self.setCurrentIndex(0)
        self.text.clear()
        self.origin.setFocus()
        self.returned.emit()

    def keyPressEvent(self, event):
        if self.currentWidget() is self.report and event.key() == Qt.Key.Key_Escape:
            self.return_to_list()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        if self.currentWidget() is self.report:
            self.setCurrentIndex(0)
            self.text.clear()
        super().hideEvent(event)
