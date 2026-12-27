"""Общие элементы страниц окна оператора."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from .local import journal_time

ERROR_COLOR = QColor("#A84E44")
PARTIAL_COLOR = QColor("#825C23")
OK_COLOR = QColor("#457B6D")
RESULT_COLOR = QColor("#6E6053")


def announce(widget: QWidget, message: str) -> None:
    if QAccessible.isActive():
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(widget, message))


def local_time(value: str) -> str:
    timestamp = journal_time(value)
    return timestamp.strftime("%d.%m.%Y %H:%M") if timestamp else "Дата неизвестна"


def first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0] if lines else ""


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
