"""Локальная справка для кассира."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .widgets.icons import glyph_icon, icon_button
from .widgets.operator import fit_page, label, page_layout
from .widgets.report import ReportStack

UNKNOWN_VERSION = "не определена"
NOTICES = Path(__file__).resolve().parents[1] / "THIRD-PARTY.txt"

SECTIONS = (
    (
        "selection",
        "select",
        "Выбор весов",
        "На странице «Выгрузка» отметьте нужные весы в таблице или выберите "
        "группу в списке «Мои весы». Группа только расставляет отметки среди "
        "включённых устройств. Перед запуском проверьте отметки и ассортимент "
        "в каждой строке.",
    ),
    (
        "upload",
        "export",
        "Обычная и частичная выгрузка",
        "Нажмите «Выгрузить на выбранные весы». Обычная выгрузка читает товары "
        "и цены из 1С и записывает их на все отмеченные весы. Если часть "
        "товаров пропущена или для некоторых весов нет данных, появится "
        "предупреждение о частичной выгрузке. "
        "Нажмите «Подтвердить частичную выгрузку», чтобы записать проверенные "
        "позиции, или «Отменить выгрузку», чтобы ничего не менять. Пропущенные "
        "товары останутся на весах без изменений. Предупреждения о сокращении "
        "названий или пересчёте срока годности не требуют подтверждения.",
    ),
    (
        "automation",
        "later",
        "Автовыгрузка по расписанию",
        "Администратор управляет расписаниями на вкладке «Настройки → Обслуживание "
        "→ Автовыгрузка». Служба работает и при закрытой программе. "
        "Если администратор разрешил паузу, на странице «Выгрузка» нажмите "
        "«Пауза 30 мин». Пауза не отменяет уже начатую запись. "
        "При сообщении «Требуется сверка ПЛУ» сообщите администратору, "
        "на каких весах нужно проверить цены.",
    ),
    (
        "stop",
        "later",
        "Остановка после текущих весов",
        "Во время выгрузки на несколько устройств нажмите «Остановить после "
        "текущих весов». Текущие весы закончат запись и включённые проверки, а остальные "
        "получат итог «Не обработано». Чтобы отправить на них данные, отметьте "
        "нужные весы и запустите новую выгрузку.",
    ),
    (
        "retry",
        "refresh",
        "Повтор и свежие цены",
        "«Повторить выгрузку (N)» отправляет уже подготовленный ассортимент "
        "только на отмеченные весы с ошибками. Подготовленные цены действуют 10 минут с "
        "начала чтения 1С. Если срок истёк, программа предложит заново "
        "прочитать цены и обновить всю группу. Чтобы получить свежие цены "
        "сразу, снова нажмите «Выгрузить на выбранные весы». Пока доступен "
        "повтор, автоматическая установка обновления ждёт. После ручной "
        "установки потребуется заново прочитать цены.",
    ),
    (
        "journal",
        "journal",
        "Журнал",
        "В подробностях ошибки нажмите «В журнал», чтобы открыть её запись. "
        "Если запуск скрыт фильтрами, команда «Вернуться к фильтрам» восстановит выборку. "
        "В «Журнале» каждая строка — отдельный запуск: подготовка, результаты "
        "по весам и повторные попытки. Выберите запуск, чтобы увидеть "
        "подробности. «Принято без сверки» означает, что весы приняли "
        "изменения, но программа проверила не все записанные данные. "
        "При частичной записи проверьте товар на весах до печати этикетки. "
        "Поиск и фильтры помогают найти весы, операцию или "
        "сообщение. Сводка остаётся доступной, даже если старые технические "
        "записи удалены. Если программа закрылась во время записи, при запуске "
        "откройте предупреждение «Нет итога выгрузки», если оно появилось. "
        "До повтора попросите администратора проверить "
        "план записи и фактическую цену на весах.",
    ),
    (
        "diagnostics",
        "diagnostics",
        "Диагностика и поддержка",
        "«Проверить связь» читает вместимость ПЛУ и не меняет каталог весов. "
        "Если ошибка повторилась, выберите запуск в журнале и нажмите "
        "«Скопировать диагностику». В отчёт попадут сводка, результаты "
        "попыток, время, способ связи и коды ошибок. Отчёт больше 5 МиБ "
        "программа предложит сохранить в файл. Перед отправкой удалите из копии "
        "адреса, названия товаров и цены. Укажите условный номер весов, версию "
        "программы и время ошибки. Причину по конкретным весам можно открыть кнопкой "
        "«Подробности…».",
    ),
    (
        "keyboard",
        "view",
        "Клавиатура",
        "F1 — открыть эту справку.\n"
        "Ctrl+1 — страница «Выгрузка».\n"
        "Ctrl+2 — журнал.\n"
        "Tab и Shift+Tab — перейти к следующему или предыдущему полю и кнопке.\n"
        "Пробел — отметить весы или нажать выбранную кнопку.\n"
        "Отдельного сочетания для выгрузки нет: отметьте весы и нажмите "
        "«Выгрузить на выбранные весы».",
    ),
)


class HelpPage(QWidget):
    """Памятка кассира, доступная без пароля администратора."""

    def __init__(self, version: str | None):
        super().__init__()
        normalized = (version or "").strip()
        self.version = normalized or None
        self.setObjectName("helpPage")
        self.setAccessibleName("Справка")
        self.setAccessibleDescription(
            "Памятка кассира по выгрузке на весы, журналу и диагностике."
        )

        layout = page_layout(
            self,
            "Справка",
            "Памятка кассира без интернета.",
        )
        layout.setSpacing(10)
        self._page_layout = layout

        self.version_label = label(
            f"Установленная версия: {self.version or UNKNOWN_VERSION}"
        )
        self.version_label.setObjectName("helpVersion")
        self.version_label.setAccessibleName("Установленная версия программы")
        self.version_label.setAccessibleDescription(self.version_label.text())
        version_font = self.version_label.font()
        version_font.setBold(True)
        self.version_label.setFont(version_font)
        layout.addWidget(self.version_label)
        self.search = QLineEdit()
        self.search.setAccessibleName("Поиск по справке")
        self.search.setPlaceholderText("Поиск по справке")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)

        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("helpScroll")
        self.scroll_area.setAccessibleName("Памятка кассира")
        self.scroll_area.setAccessibleDescription(
            "Прокручиваемый текст справки. Используйте Tab и Shift+Tab для "
            "перехода между элементами."
        )
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        self.content = QWidget()
        self.content.setObjectName("helpContent")
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(0, 0, 6, 0)
        content_layout.setSpacing(10)
        self.sections: dict[str, QFrame] = {}
        self.no_results = label(
            "Разделов не найдено. Измените запрос или очистите поиск."
        )
        self.no_results.hide()
        content_layout.addWidget(self.no_results)
        for key, glyph, title, text in SECTIONS:
            panel = self._section(key, glyph, title, text)
            self.sections[key] = panel
            content_layout.addWidget(panel)
        licenses = icon_button("Лицензии и уведомления (Qt, LGPL v3)", "view")
        licenses.clicked.connect(self._show_licenses)
        content_layout.addWidget(licenses)
        licenses.setVisible(NOTICES.is_file())
        content_layout.addStretch(1)
        self.scroll_area.setWidget(self.content)
        self.reports = ReportStack(self.scroll_area, "Лицензии и уведомления", licenses)
        self.search.textChanged.connect(self._filter)
        self.reports.currentChanged.connect(
            lambda index: self.search.setVisible(index == 0)
        )
        layout.addWidget(self.reports, 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        fit_page(self._page_layout, self.height())

    def _filter(self, value: str):
        needle = value.strip().casefold().replace("ё", "е")
        matches = 0
        for key, _, title, body in SECTIONS:
            found = needle in f"{title} {body}".casefold().replace("ё", "е")
            self.sections[key].setVisible(found)
            matches += int(found)
        self.no_results.setVisible(matches == 0)
        self.scroll_area.verticalScrollBar().setValue(0)

    def _show_licenses(self) -> None:
        try:
            text = NOTICES.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            text = "Не удалось прочитать файл лицензий."
        self.reports.show_report(text)

    def _section(self, key: str, glyph: str, title: str, text: str) -> QFrame:
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setAccessibleName(f"Раздел: {title}")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(12, 10, 12, 10)
        panel_layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        icon = QLabel()
        icon.setObjectName(f"help{key.title()}Icon")
        icon.setPixmap(glyph_icon(glyph).pixmap(18, 18))
        icon.setFixedSize(18, 18)
        icon.setAccessibleName("")
        icon.setAccessibleDescription(f"Значок раздела «{title}»")
        header.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        heading = label(title)
        heading.setObjectName(f"help{key.title()}Title")
        heading.setAccessibleName(title)
        heading_font = heading.font()
        heading_font.setBold(True)
        heading.setFont(heading_font)
        header.addWidget(heading, 1)
        panel_layout.addLayout(header)

        body = label(text)
        body.setObjectName(f"help{key.title()}Text")
        body.setAccessibleName(title)
        body.setAccessibleDescription(text)
        panel_layout.addWidget(body)
        return panel
