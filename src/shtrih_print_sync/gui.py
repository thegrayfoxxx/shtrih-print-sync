"""Запуск GUI и совместимые импорты классов окна и страниц."""

import os
import sqlite3
import sys
from pathlib import Path

from filelock import Timeout
from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QProxyStyle,
    QStyle,
    QWidget,
)

from .icons import app_icon
from .jobs import (
    data_dir,
    operation_lock,
)
from .journal import JournalPage as JournalPage
from .local import History, LocalSettings
from .operator_widgets import (
    page_layout,
)
from .ui.exchange import ExchangePage as ExchangePage
from .ui.exchange import journal_target as journal_target
from .ui.window import TITLE
from .ui.window import OperatorWindow as OperatorWindow

# Цветовая палитра по кругу Иттен: основной — приглушённая сосна-бирюза,
# дополняющий — глина/терракота, ошибка — тёплая глина.
PRIMARY_COLOR = QColor("#457B6D")
PRIMARY_DARK = QColor("#2E534B")
WHITE = QColor("#FFFFFF")


class CheckBoxStyle(QProxyStyle):
    """Рисует чекбокс с видимой галочкой в цвете бренда вместо синего."""

    def drawPrimitive(self, element, option, painter, widget=None):
        if element != QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            super().drawPrimitive(element, option, painter, widget)
            return
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        rect = option.rect.adjusted(1, 1, -1, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if option.state & QStyle.StateFlag.State_On:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(PRIMARY_COLOR)
            painter.drawRoundedRect(rect, 4, 4)
            inner = rect.adjusted(4, 4, -4, -4)
            pen = QPen(WHITE, 2.2)
            painter.setPen(pen)
            cx = inner.center()
            painter.drawLine(inner.left(), cx.y(), cx.x(), inner.bottom())
            painter.drawLine(cx.x(), inner.bottom(), inner.right(), inner.top())
        else:
            frame = PRIMARY_COLOR if enabled else QColor("#A89C8E")
            pen = QPen(frame, 1.6 if enabled else 1.2)
            painter.setPen(pen)
            painter.setBrush(WHITE)
            painter.drawRoundedRect(rect, 4, 4)
        painter.restore()


def _package_dir() -> Path:
    """Каталог пакета: в режиме разработки — исходный, в собранном exe — _MEIPASS."""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass) / "shtrih_print_sync"
    return Path(__file__).resolve().parent


def initialize_style(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setStyle(CheckBoxStyle())
    app.setFont(QFont("Segoe UI", 10))
    app.setWindowIcon(app_icon())
    theme = (_package_dir() / "theme.qss").read_text(encoding="utf-8")
    app.setStyleSheet(theme)


def startup_error(app: QApplication, message: str) -> int:
    window = QMainWindow()
    window.setWindowTitle(TITLE)
    body = QWidget()
    window.setCentralWidget(body)
    page_layout(body, TITLE, message)
    window.show()
    app.exec()
    return 1


def main() -> int:
    if os.name != "nt":
        return 1
    app = QApplication(sys.argv)
    app.setApplicationName(TITLE)
    initialize_style(app)
    try:
        with operation_lock("application"):
            directory = data_dir()
            storage = LocalSettings(directory)
            window = OperatorWindow(
                storage, History.try_open(directory / "history.sqlite3")
            )
            window.show()
            window.updates.start_update_checks()
            return app.exec()
    except Timeout:
        return startup_error(app, "Программа уже открыта.")
    except (OSError, sqlite3.Error):
        return startup_error(app, "Не удалось открыть локальные данные приложения.")
