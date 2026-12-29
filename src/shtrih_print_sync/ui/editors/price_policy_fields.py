"""Правила выгрузки цен и SKU для редакторов ассортимента."""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QLabel,
    QWidget,
)

from ...application.profile_draft import PricePolicies
from ...domain.settings import MissingPrice, MissingSku, MultipleSku
from ...domain.validation import load_price_policies

ZERO_PRICE_HELP = (
    "Прежний режим: разрешает явную нулевую цену и подставляет 0,00 ₽/кг, "
    "если цена отсутствует. Ноль может заменить прежнюю цену ПЛУ; "
    "при нулевой стоимости обычная этикетка не печатается."
)
ALLOW_ZERO_PRICE_HELP = (
    "Разрешает только явную нулевую цену из 1С. Если цена отсутствует, "
    "действует выбранное правило выше; при нулевой стоимости обычная этикетка "
    "не печатается."
)
LEGACY_ZERO_LABEL = "Записать 0,00 ₽/кг (прежний режим)"
MISSING_SKU_HELP = (
    "Если в 1С нет SKU без характеристики и партии. При пропуске прежняя "
    "запись ПЛУ сохраняется. Некорректный или неоднозначный SKU блокирует выгрузку."
)


class PricePolicyFields(QWidget):
    """Одинаковый выбор действий с ценами в мастере и ручном редакторе."""

    def __init__(self) -> None:
        super().__init__()
        self._legacy_zero = False
        self.form = QFormLayout(self)
        self.form.setContentsMargins(0, 0, 0, 0)
        self.form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.missing = QComboBox()
        self.missing.addItem("Остановить выгрузку", MissingPrice.STOP.value)
        self.missing.addItem("Пропустить товар", MissingPrice.SKIP.value)
        self.form.addRow("Если цена отсутствует", self.missing)
        self.allow_zero = QCheckBox("Разрешить нулевую цену из 1С")
        self.allow_zero.setToolTip(ALLOW_ZERO_PRICE_HELP)
        self.form.addRow(self.allow_zero)
        self.wrong_unit = QComboBox()
        self.wrong_unit.addItem("Остановить выгрузку", "stop")
        self.wrong_unit.addItem("Пропустить товар", "skip")
        self.wrong_unit.setToolTip(
            "Цена в другой единице не заменяется нулём. "
            "При пропуске прежняя запись ПЛУ на весах сохраняется."
        )
        self.form.addRow("Если цена не за кг", self.wrong_unit)
        self.missing_sku = QComboBox()
        self.missing_sku.addItem("Остановить выгрузку", MissingSku.STOP.value)
        self.missing_sku.addItem("Пропустить товар", MissingSku.SKIP.value)
        self.missing_sku.setToolTip(MISSING_SKU_HELP)
        self.form.addRow("Если нет подходящего SKU", self.missing_sku)
        self.multiple_sku = QComboBox()
        self.multiple_sku.addItem("Остановить выгрузку", MultipleSku.STOP.value)
        self.multiple_sku.addItem(
            "Использовать единственное назначение ПЛУ", MultipleSku.ASSIGNED.value
        )
        self.multiple_sku.setToolTip(
            "Если у товара несколько SKU без характеристики и партии, можно выбрать "
            "SKU по единственному назначению ПЛУ в правиле УНФ. Общий SKU двух "
            "товаров или несколько назначений всегда блокируют выгрузку."
        )
        self.form.addRow("Если у товара несколько SKU", self.multiple_sku)
        self.hint = QLabel()
        self.hint.setObjectName("subtitle")
        self.hint.setWordWrap(True)
        self.form.addRow(self.hint)
        self.missing.currentIndexChanged.connect(self._missing_changed)
        self.allow_zero.toggled.connect(self._update_hint)
        self._update_hint()
        self.show_units(False)
        self.show_sku(False)

    def _legacy_active(self) -> bool:
        return (
            self._legacy_zero and self.missing.currentData() == MissingPrice.ZERO.value
        )

    def _missing_changed(self) -> None:
        legacy = self._legacy_active()
        if legacy:
            with QSignalBlocker(self.allow_zero):
                self.allow_zero.setChecked(True)
        self.allow_zero.setEnabled(not legacy)
        self.allow_zero.setToolTip(ZERO_PRICE_HELP if legacy else ALLOW_ZERO_PRICE_HELP)
        self._update_hint()

    def _update_hint(self, *_args: object) -> None:
        parts: list[str] = []
        missing = self.missing.currentData()
        if self._legacy_active():
            parts.append(ZERO_PRICE_HELP)
        else:
            if missing == MissingPrice.SKIP:
                parts.append("При пропуске прежняя запись ПЛУ на весах сохраняется.")
            if self.allow_zero.isChecked():
                parts.append(ALLOW_ZERO_PRICE_HELP)
        hint = " ".join(parts)
        self.hint.setText(hint)
        self.hint.setVisible(bool(hint))

    def show_units(self, visible: bool) -> None:
        self.form.setRowVisible(self.wrong_unit, visible)

    def show_sku(self, visible: bool, *, exchange_rule: bool = False) -> None:
        self.form.setRowVisible(self.missing_sku, visible)
        self.form.setRowVisible(self.multiple_sku, exchange_rule)

    def load(self, profile: dict[str, object]) -> None:
        prices = profile.get("prices")
        missing, skip_wrong_unit = load_price_policies(
            profile, prices if isinstance(prices, dict) else {}
        )
        legacy = missing is MissingPrice.ZERO
        allow_zero = profile.get("allow_zero_price") is True
        zero_index = self.missing.findData(MissingPrice.ZERO.value)
        missing_sku = profile.get("missing_sku")
        if missing_sku not in (MissingSku.STOP.value, MissingSku.SKIP.value):
            missing_sku = MissingSku.STOP.value
        with (
            QSignalBlocker(self.missing),
            QSignalBlocker(self.allow_zero),
            QSignalBlocker(self.missing_sku),
            QSignalBlocker(self.multiple_sku),
        ):
            if legacy:
                if zero_index < 0:
                    self.missing.addItem(LEGACY_ZERO_LABEL, MissingPrice.ZERO.value)
            elif zero_index >= 0:
                self.missing.removeItem(zero_index)
            self.missing.setCurrentIndex(self.missing.findData(missing.value))
            self.allow_zero.setChecked(True if legacy else allow_zero)
            self.missing_sku.setCurrentIndex(
                max(0, self.missing_sku.findData(missing_sku))
            )
            default = (
                MultipleSku.ASSIGNED
                if profile.get("exchange_rule")
                else MultipleSku.STOP
            )
            policy = profile.get("multiple_sku", default.value)
            self.multiple_sku.setCurrentIndex(
                max(0, self.multiple_sku.findData(policy))
            )
        self._legacy_zero = legacy
        self.wrong_unit.setCurrentIndex(1 if skip_wrong_unit else 0)
        self._missing_changed()

    def policies(self) -> PricePolicies:
        return PricePolicies(
            multiple_sku=self.multiple_sku.currentData(),
            legacy=self._legacy_active(),
            missing=self.missing.currentData(),
            allow_zero=self.allow_zero.isChecked(),
            missing_sku=self.missing_sku.currentData(),
            wrong_unit=self.wrong_unit.currentData(),
        )

    def save_to(self, profile: dict[str, object]) -> None:
        self.policies().apply(profile)
