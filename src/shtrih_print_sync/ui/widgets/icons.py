"""Фирменная иконка приложения и пиктограммы интерфейса."""

from functools import cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QPushButton

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
ASSETS = Path(__file__).resolve().parents[2] / "assets"

# Контурные пиктограммы на сетке 24 × 24.
GLYPHS = {
    "export": "M12 3v12m-5-5 5 5 5-5 M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4",
    "journal": "M9 6h11M9 12h11M9 18h11 M4 6h1M4 12h1M4 18h1",
    "settings": (
        "M10 3h4l.7 2.8 2.1 1.2 2.8-.8 2 3.5-2.1 2v2.5l2.1 2-2 3.5"
        "-2.8-.8-2.1 1.2L14 22h-4l-.7-2.9-2.1-1.2-2.8.8-2-3.5 2.1-2v-2.5"
        "l-2.1-2 2-3.5 2.8.8 2.1-1.2z M15 12.5a3 3 0 1 1-6 0 3 3 0 0 1 6 0z"
    ),
    "source": "M8 3v5m8-5v5M6 8h12v3a6 6 0 0 1-12 0z M12 17v4",
    "catalog": "M4 7l8-4 8 4v10l-8 4-8-4z M4 7l8 4 8-4 M12 11v10",
    "scale": "M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z M7 12a5 5 0 0 1 10 0 M12 12l2-3",
    "lock": "M7 10V7a5 5 0 0 1 10 0v3 M5 10h14v11H5z M12 14v3",
    "diagnostics": "M3 12h4l3-7 4 14 3-7h4",
    "refresh": "M20 8a8 8 0 1 0 .1 8 M20 3v5h-5",
    "prepare": "M6 3h9l4 4v14H6z M14 3v5h5 M9 13h7m-7 4h5",
    "select": "M3 6l1.5 1.5L7 5m-4 7 1.5 1.5L7 11m-4 7 1.5 1.5L7 17 M11 7h10m-10 6h10m-10 6h10",
    "clear": "M3 6h4m-4 6h4m-4 6h4 M11 6h10m-10 6h10m-10 6h10",
    "copy": "M8 7h12v14H8z M16 7V3H4v14h4",
    "external": "M13 4h7v7m0-7-9 9 M17 13v7H4V7h7",
    "later": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z M12 7v5l3 2",
    "close": "M6 6l12 12M18 6 6 18",
    "view": "M3 12s3-6 9-6 9 6 9 6-3 6-9 6-9-6-9-6z M14.5 12a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0z",
    "add": "M12 5v14M5 12h14",
    "edit": "M4 16 15 5l4 4-11 11H4z M13 7l4 4",
    "remove": "M4 6h16M9 6V3h6v3m3 0-1 14H7L6 6m4 4v6m4-6v6",
    "save": "M5 3h12l3 3v15H4V3z M8 3v6h8V3 M8 21v-7h8v7",
    "back": "M20 12H4m0 0 6-6m-6 6 6 6",
    "success": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z M8 12l3 3 5-6",
    "error": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z M12 7.5v5M12 16h.01",
}

BUTTON_COLORS = {"primaryButton": "#fffdf8", "dangerButton": "#a84e44"}


def _render(renderer: QSvgRenderer, size: int) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return pixmap


def app_icon() -> QIcon:
    icon = QIcon()
    small = QSvgRenderer(str(ASSETS / "icon-small.svg"))
    full = QSvgRenderer(str(ASSETS / "icon.svg"))
    for size in ICON_SIZES:
        renderer = small if size <= 24 else full
        if renderer.isValid():
            icon.addPixmap(_render(renderer, size))
    return icon


@cache
def glyph_icon(name: str, color: str = "#245448") -> QIcon:
    path = GLYPHS[name]
    icon = QIcon()
    for mode, stroke in (
        (QIcon.Mode.Normal, color),
        (QIcon.Mode.Disabled, "#8a8377"),
    ):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<path d="{path}" fill="none" stroke="{stroke}" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )
        renderer = QSvgRenderer(QByteArray(svg.encode("ascii")))
        for size in (16, 20, 24, 32, 40, 48):
            icon.addPixmap(_render(renderer, size), mode)
    return icon


def set_button_icon(widget: QPushButton, name: str) -> None:
    color = BUTTON_COLORS.get(widget.objectName(), "#245448")
    widget.setIcon(glyph_icon(name, color))
    widget.setIconSize(QSize(16, 16))


def icon_button(text: str, name: str, role: str = "") -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(role)
    set_button_icon(widget, name)
    return widget
