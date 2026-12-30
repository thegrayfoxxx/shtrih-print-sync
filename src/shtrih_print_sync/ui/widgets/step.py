"""Временный шаг внутри страницы. Уход из раздела равнозначен отмене."""

from PySide6.QtCore import QEventLoop, Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .icons import icon_button
from .operator import label


class Step(QWidget):
    def __init__(self, host: QStackedWidget, title: str):
        super().__init__(host)
        self.host = host
        self.loop = QEventLoop(self)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 12, 20, 12)
        self.body.addWidget(label(title, "detail"))

    def run(self, focus: QWidget) -> bool:
        if not self.host.isVisible() or isinstance(self.host.currentWidget(), Step):
            return False
        origin = QApplication.focusWidget()
        previous = self.host.currentWidget()
        if previous is None:
            return False
        self.host.addWidget(self)
        self.host.setCurrentWidget(self)
        focus.setFocus()
        try:
            return self.isVisible() and self.loop.exec() == 1
        finally:
            if self.host.currentWidget() is self:
                self.host.setCurrentWidget(previous)
            self.host.removeWidget(self)
            if origin and origin.isVisible() and self.host.isVisible():
                origin.setFocus()

    def accept(self):
        if self.isVisible() and self.host.currentWidget() is self:
            self.loop.exit(1)

    def reject(self):
        self.loop.exit(0)

    def hideEvent(self, event):
        self.reject()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)


def question(
    host: QStackedWidget,
    title: str,
    message: str,
    action: str,
    *,
    danger: bool = False,
    cancel_text: str = "Отмена",
) -> bool:
    step = Step(host, title)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    text = label(message)
    text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
    scroll.setWidget(text)
    step.body.addWidget(scroll, 1)
    buttons = QHBoxLayout()
    cancel = icon_button(cancel_text, "back", "secondaryButton")
    cancel.clicked.connect(step.reject)
    buttons.addWidget(cancel)
    buttons.addStretch()
    confirm = icon_button(
        action,
        "remove" if danger else "success",
        "dangerButton" if danger else "primaryButton",
    )
    confirm.clicked.connect(step.accept)
    buttons.addWidget(confirm)
    step.body.addLayout(buttons)
    try:
        return step.run(cancel)
    finally:
        step.deleteLater()
