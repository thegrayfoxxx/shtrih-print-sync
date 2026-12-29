"""Просмотр проверенных, пропущенных и исключённых товаров."""

from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QListWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...domain.catalog import CatalogResult, Product
from ...presentation.formatting import warning_overview
from ..widgets.icons import glyph_icon


def product_table() -> QTableWidget:
    table = QTableWidget(0, 4)
    table.setHorizontalHeaderLabels(["ПЛУ", "Код", "Цена за кг", "Название"])
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    for column, width in enumerate((64, 84, 110)):
        table.setColumnWidth(column, width)
    return table


def fill_product_table(table: QTableWidget, products: list[Product]) -> None:
    table.setRowCount(len(products))
    for row, product in enumerate(products):
        rubles, kopecks = divmod(product.price_kopecks, 100)
        values = (
            str(product.plu),
            str(product.code),
            f"{rubles},{kopecks:02d} ₽",
            product.name,
        )
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(row, column, item)
    table.setFixedHeight(
        min(220, 48 + sum(table.rowHeight(row) for row in range(min(8, len(products)))))
    )


class CatalogPreview(QWidget):
    """Таблица проверенных товаров и отдельная вкладка пропущенных."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.tabs = QTabWidget()
        products_page = QWidget()
        products_layout = QVBoxLayout(products_page)
        products_layout.setContentsMargins(0, 0, 0, 0)
        self.table = product_table()
        products_layout.addWidget(self.table)
        self.tabs.addTab(products_page, glyph_icon("catalog"), "Товары")
        skipped_page = QWidget()
        skipped_layout = QVBoxLayout(skipped_page)
        skipped_layout.setContentsMargins(0, 0, 0, 0)
        self.skipped_hint = QLabel()
        self.skipped_hint.setWordWrap(True)
        skipped_layout.addWidget(self.skipped_hint)
        self.skipped = QListWidget()
        self.skipped.setAlternatingRowColors(True)
        self.skipped.setFixedHeight(180)
        skipped_layout.addWidget(self.skipped)
        self.tabs.addTab(skipped_page, glyph_icon("error", "#a84e44"), "Пропущено")
        excluded_page = QWidget()
        excluded_layout = QVBoxLayout(excluded_page)
        excluded_layout.setContentsMargins(0, 0, 0, 0)
        self.excluded_hint = QLabel()
        self.excluded_hint.setWordWrap(True)
        excluded_layout.addWidget(self.excluded_hint)
        self.excluded = QListWidget()
        self.excluded.setAlternatingRowColors(True)
        self.excluded.setFixedHeight(180)
        excluded_layout.addWidget(self.excluded)
        self.tabs.addTab(excluded_page, glyph_icon("remove", "#a84e44"), "Исключено")
        layout.addWidget(self.tabs)

    def show_catalog(self, catalog: CatalogResult) -> None:
        fill_product_table(self.table, catalog.products)
        price_periods = dict(catalog.price_periods)
        for row, product in enumerate(catalog.products):
            if period := price_periods.get(product.plu):
                item = self.table.item(row, 2)
                if item is not None:
                    item.setToolTip(f"Цена действует с {period}")
        notices = catalog.summary
        issue_lines = [
            *notices.skipped,
            *(issue.message() for issue in notices.warnings),
        ]
        skipped_count, warning_count = len(notices.skipped), len(notices.warnings)
        summary = f"К выгрузке: {len(catalog.products)}. Пропущено: {skipped_count}."
        if catalog.excluded:
            summary += f" Исключено вручную: {len(catalog.excluded)}."
        if catalog.inactive_exclusions:
            summary += (
                f" Исключений вне текущего отбора: {catalog.inactive_exclusions}."
            )
        if overview := warning_overview(notices):
            summary += " " + overview
        self.skipped.clear()
        self.skipped.addItems(issue_lines)
        for index, line in enumerate(issue_lines):
            item = self.skipped.item(index)
            if item is not None:
                item.setToolTip(line)
        self.skipped.setVisible(bool(issue_lines))
        if issue_lines:
            details = []
            if skipped_count:
                details.append(
                    f"Пропущено товаров: {skipped_count}. "
                    "Их прежние данные на весах сохранятся."
                )
            if warning_count:
                details.append(f"Предупреждений: {warning_count}.")
            self.skipped_hint.setText(" ".join(details))
        else:
            self.skipped_hint.setText("Пропущенных товаров нет.")
        self.excluded.clear()
        self.excluded.addItems(list(catalog.excluded))
        self.excluded.setVisible(bool(catalog.excluded))
        excluded_hint = (
            f"Исключено вручную товаров: {len(catalog.excluded)}. "
            "Они не отправляются на весы; их прежние данные на весах сохранятся."
            if catalog.excluded
            else "Исключённых вручную товаров нет."
        )
        if catalog.inactive_exclusions:
            excluded_hint += (
                " Исключений вне текущего отбора: "
                f"{catalog.inactive_exclusions}. Они не входят в текущую выборку "
                "и не перечисляются."
            )
        self.excluded_hint.setText(excluded_hint)
        self.tabs.setTabText(0, f"К выгрузке ({len(catalog.products)})")
        skipped_tab = (
            f"Пропущено ({len(issue_lines)})"
            if not warning_count
            else f"Пропущено ({skipped_count}) · предупреждений: {warning_count}"
        )
        self.tabs.setTabText(1, skipped_tab)
        self.tabs.setTabText(2, f"Исключено ({len(catalog.excluded)})")
        self.tabs.setCurrentIndex(0)
        self.summary.setText(summary)
