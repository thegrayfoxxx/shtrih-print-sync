"""Общие элементы страниц окна оператора."""

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QAccessible,
    QAccessibleAnnouncementEvent,
    QColor,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

ERROR_COLOR = QColor("#A84E44")
PARTIAL_COLOR = QColor("#825C23")
OK_COLOR = QColor("#457B6D")
RESULT_COLOR = QColor("#6E6053")


class ActionRow(QWidget):
    """Переносит действия под основную кнопку, если подписи не помещаются."""

    def __init__(self) -> None:
        super().__init__()
        self.controls = QHBoxLayout(self)
        self.controls.setContentsMargins(0, 0, 0, 0)
        self.controls.setSpacing(8)

    def reflow(self) -> None:
        widths = [
            item.minimumSize().width()
            for index in range(self.controls.count())
            if (item := self.controls.itemAt(index)) is not None and not item.isEmpty()
        ]
        required = sum(widths) + self.controls.spacing() * (len(widths) - 1)
        self.controls.setDirection(
            QBoxLayout.Direction.TopToBottom
            if required > self.width()
            else QBoxLayout.Direction.LeftToRight
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.reflow()


def announce(widget: QWidget, message: str) -> None:
    if QAccessible.isActive():
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(widget, message))


def label(text: str, role: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    widget.setObjectName(role)
    return widget


def page_layout(widget: QWidget, title: str, description: str) -> QVBoxLayout:
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(26, 22, 26, 22)
    layout.setSpacing(14)
    layout.addWidget(label(title, "pageTitle"))
    if description:
        layout.addWidget(label(description, "subtitle"))
    return layout


def fit_page(layout: QVBoxLayout, height: int, *, description: bool = True):
    compact = height < 480
    layout.setContentsMargins(*((14, 6, 14, 6) if compact else (26, 22, 26, 22)))
    layout.setSpacing(6 if compact else 14)
    for index in range(2 if description else 1):
        item = layout.itemAt(index)
        if item and (widget := item.widget()):
            widget.setVisible(not compact)


def table(columns: list[str], stretch_column: int) -> QTableWidget:
    widget = QTableWidget(0, len(columns))
    widget.setHorizontalHeaderLabels(columns)
    widget.verticalHeader().hide()
    widget.verticalHeader().setDefaultSectionSize(38)
    widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setAlternatingRowColors(True)
    widget.horizontalHeader().setMinimumSectionSize(96)
    widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    widget.horizontalHeader().setSectionResizeMode(
        stretch_column, QHeaderView.ResizeMode.Stretch
    )
    return widget
