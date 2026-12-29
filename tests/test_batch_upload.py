from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from shtrih_print_sdk import (
    CatalogEntryResult,
    CatalogEntryStatus,
    DeviceError,
    ExtendedPlu,
    MessageLine,
    MessageLineResult,
    MessageUploadResult,
    ResponseTimeoutError,
)

from shtrih_print_sync.application.exchange import UNPROCESSED_MESSAGE
from shtrih_print_sync.application.results import (
    PreparationError,
    ScalePlanOutcome,
    ScaleProgress,
)
from shtrih_print_sync.domain.catalog import CatalogResult, Product
from shtrih_print_sync.domain.settings import (
    Profile,
    Scale,
    ScaleTransport,
    Settings,
    Source,
)
from shtrih_print_sync.infrastructure import jobs
from shtrih_print_sync.infrastructure.diagnostics.trace import resolve_report
from shtrih_print_sync.infrastructure.scales import client as scale_client
from shtrih_print_sync.infrastructure.scales.client import ScaleError
from shtrih_print_sync.infrastructure.scales.descriptions import write_descriptions
from shtrih_print_sync.infrastructure.scales.preflight import plan_scale
from shtrih_print_sync.infrastructure.scales.records import planned_product
from shtrih_print_sync.infrastructure.scales.upload import (
    UploadError,
    upload_scale,
    upload_scale_batch,
)
from shtrih_print_sync.presentation.formatting import (
    format_write_plan,
    profile_price_kind_title,
    profile_source_title,
)

DEVICE = Scale("Весы", "127.0.0.1", 1111, 0, "unused", "retail")
SOURCE = Source("http://127.0.0.1", "base", "USER", "PASSWORD")
PROFILE = Profile(
    entity="Catalog_Товары",
    filter="Вес",
    plu="ПЛУ",
    code="Код",
    name="Наименование",
    price="Цена",
    product_key=None,
    prices=None,
)


def test_partial_message_block_reports_acknowledged_line_count():
    client = Mock()
    lines = [
        MessageLine(message_number=1, line_number=number, text="Текст")
        for number in range(1, 4)
    ]
    client.upload_messages.return_value = MessageUploadResult(
        (
            MessageLineResult(1, 1, CatalogEntryStatus.ACKNOWLEDGED),
            MessageLineResult(1, 2, CatalogEntryStatus.REJECTED),
            MessageLineResult(1, 3, CatalogEntryStatus.SKIPPED),
        )
    )
    with pytest.raises(
        ScaleError,
        match=r"не подтверждена строка описания 2.*принято: 1 из 3",
    ):
        write_descriptions(client, lines, batch=True, verify=False, trace=None)
    client.upload_messages.assert_called_once_with(lines, verify=False)


class FakeScale:
    def __init__(
        self,
        records=(),
        *,
        capacity=100,
        decimal_places=2,
        failure=None,
        write_status=CatalogEntryStatus.VERIFIED,
    ):
        self.records = {record.number: record for record in records}
        self.capacity = capacity
        self.decimal_places = decimal_places
        self.failure = failure
        self.write_status = write_status
        self.plu_reads = Counter()
        self.lookups = Counter()
        self.writes = []
        self.events = []
        self.message_capacity = 100
        self.message_line_count = 4
        self.messages = {}

    def set_fast_load(self, enabled):
        self.events.append(("fast_load", enabled))

    def read_plu_capacity(self):
        return self.capacity

    def read_status(self):
        return SimpleNamespace(decimal_places=self.decimal_places)

    def read_extended_plu(self, plu):
        self.plu_reads[plu] += 1
        if plu not in self.records:
            raise DeviceError("read_extended_plu", 139)
        return self.records[plu]

    def find_plu_by_item_code(self, code):
        self.lookups[code] += 1
        for record in self.records.values():
            if record.item_code == code:
                return record.number
        raise DeviceError("find_plu_by_item_code", 156)

    def upload_catalog_blocks(self, records, **_options):
        return self._upload("blocks", records)

    def upload_catalog(self, records, **_options):
        return self._upload("single", records)

    def _upload(self, method, records):
        self.events.append(("upload", method))
        self.writes.append((method, records.copy()))
        entries = []
        for index, record in enumerate(records):
            if self.failure is not None and record.number == self.failure.plu_number:
                entries.append(self.failure)
                entries.extend(
                    CatalogEntryResult(item.number, CatalogEntryStatus.NOT_SENT)
                    for item in records[index + 1 :]
                )
                break
            self.records[record.number] = record
            entries.append(CatalogEntryResult(record.number, self.write_status))
        return SimpleNamespace(entries=tuple(entries))

    def read_message_capacity(self):
        return self.message_capacity

    def read_message_line_count(self):
        return self.message_line_count

    def read_message_line(self, plu, number):
        return MessageLine(
            message_number=plu,
            line_number=number,
            text=self.messages.get((plu, number), ""),
        )

    def write_message_line(self, line):
        self.messages[(line.message_number, line.line_number)] = line.text

    def upload_messages(self, lines, *, verify=True):
        for line in lines:
            self.write_message_line(line)
        status = (
            CatalogEntryStatus.VERIFIED if verify else CatalogEntryStatus.ACKNOWLEDGED
        )
        return MessageUploadResult(
            tuple(
                MessageLineResult(line.message_number, line.line_number, status)
                for line in lines
            )
        )


@pytest.mark.parametrize("description", ["Новый состав", ""])
def test_shared_message_blocks_plan_and_both_upload_modes(monkeypatch, description):
    products = [
        Product(1, 101, "Сыр", 12000, description=description),
        Product(2, 102, "Молоко", 9000, description=None),
    ]
    fake = FakeScale(
        replace(planned_product(product), message_number=1) for product in products
    )
    fake.messages[1, 1] = "Прежний состав"
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    device = replace(DEVICE, fast_load=True, upload_descriptions=True)
    plan = plan_scale(device, "1234", products)
    assert [entry.status for entry in plan] == ["conflict", "unchanged"]
    assert "отдельная ячейка" in plan[0].reason
    for upload in (upload_scale, upload_scale_batch):
        with pytest.raises(UploadError, match="отдельная ячейка") as exc:
            upload(device, "1234", products)
        assert exc.value.result.not_sent == 2
    assert fake.events == []
    assert fake.messages == {(1, 1): "Прежний состав"}


@pytest.mark.parametrize("upload", [upload_scale, upload_scale_batch])
def test_message_timeout_reopens_session_before_writing(monkeypatch, upload):
    first, second = FakeScale(), FakeScale()
    first.read_message_line = Mock(side_effect=ResponseTimeoutError())
    clients = iter([first, second])
    monkeypatch.setattr(
        scale_client, "open_scale", lambda *_: nullcontext(next(clients))
    )
    device = replace(DEVICE, upload_descriptions=True, udp_read_retries=1)
    product = Product(1, 101, "Сыр", 12000, description="Состав")
    assert upload(device, "1234", [product]).written == 1
    assert not first.events and not first.messages
    assert second.messages == {(1, 1): "Состав"}
    assert second.records[1].message_number == 1


@pytest.mark.parametrize(
    "command, code, absent",
    [
        ("read_extended_plu", 139, True),
        ("read_extended_plu", 140, True),
        ("read_extended_plu", 156, False),
        ("find_plu_by_item_code", 139, True),
        ("find_plu_by_item_code", 140, False),
        ("find_plu_by_item_code", 156, True),
    ],
)
def test_absent_codes_depend_on_command(monkeypatch, command, code, absent):
    fake = FakeScale()
    monkeypatch.setattr(fake, command, Mock(side_effect=DeviceError(command, code)))
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    products = [Product(1, 101, "Сыр", 12000)]
    device = replace(DEVICE, verify_item_code=True)
    if absent:
        assert plan_scale(device, "1234", products)[0].status == "new"
    else:
        with pytest.raises(ScaleError, match=f"код {code}"):
            plan_scale(device, "1234", products)
    assert not fake.events


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("verify_plu", [False, True])
@pytest.mark.parametrize("verify_messages", [False, True])
@pytest.mark.parametrize(
    "plu_change, text_change",
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_counts_only_actual_changes(
    monkeypatch, batch, verify_plu, verify_messages, plu_change, text_change
):
    product = Product(1, 101, "Сыр", 12000, description="Состав")
    previous = replace(
        planned_product(product),
        message_number=1,
        price_minor=11000 if plu_change else 12000,
    )
    fake = FakeScale(
        [previous],
        write_status=CatalogEntryStatus.VERIFIED
        if verify_plu
        else CatalogEntryStatus.ACKNOWLEDGED,
    )
    if not text_change:
        fake.messages[1, 1] = "Состав"
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    device = replace(
        DEVICE,
        upload_descriptions=True,
        verify_plu=verify_plu,
        verify_messages=verify_messages,
    )
    upload = upload_scale_batch if batch else upload_scale
    result = upload(device, "30", [product])
    changed = plu_change or text_change
    accepted = (plu_change and not verify_plu) or (text_change and not verify_messages)
    assert result.matched == int(not changed)
    assert result.verified == int(changed and not accepted)
    assert result.accepted == int(accepted)
    assert result.written == int(changed)
    assert result.verified_lines == int(text_change and verify_messages)
    assert result.accepted_lines == int(text_change and not verify_messages)
    assert fake.records[1].price_minor == 12000
    assert fake.messages[1, 1] == "Состав"
    writes = len(fake.writes)
    repeat = upload(device, "30", [product])
    assert repeat.written == repeat.total_lines == 0
    assert len(fake.writes) == writes


@pytest.mark.parametrize("batch", [False, True])
def test_description_written_before_plu_timeout(tmp_path, monkeypatch, batch):
    fake = FakeScale(failure=CatalogEntryResult(1, CatalogEntryStatus.UNKNOWN))
    products = [
        Product(1, 101, "Сыр", 12000, description="Состав"),
        Product(2, 102, "Сок", 9000),
    ]
    device = replace(DEVICE, batch_upload=batch, upload_descriptions=True)
    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)
    assert not outcome.ok and "Частично записано: 1" in outcome.message
    assert "Не отправлено на запись: 1" in outcome.message
    assert "Строк описаний: сверено 1" in outcome.message
    assert "результат записи неизвестен" in outcome.message
    assert len(fake.writes) == 1


@pytest.mark.parametrize("duplicate", [True, False])
def test_incomplete_message_results_block_plu_write(tmp_path, monkeypatch, duplicate):
    fake = FakeScale()
    first = MessageLineResult(1, 1, CatalogEntryStatus.VERIFIED)
    fake.upload_messages = Mock(
        return_value=MessageUploadResult((first, first) if duplicate else (first,))
    )
    device = replace(DEVICE, batch_upload=True, upload_descriptions=True)
    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        device,
        [Product(1, 101, "Сыр", 12000, description="Состав\nМолоко")],
    )
    assert not outcome.ok and not fake.writes
    assert "строк описания" in outcome.message
    assert (
        "Результат неизвестен: 1" if duplicate else "Частично записано: 1"
    ) in outcome.message


@pytest.mark.parametrize("batch", [False, True])
def test_mixed_verification_counts_only_changed_parts(tmp_path, monkeypatch, batch):
    products = [
        Product(1, 101, "Сыр", 12000, description="Состав"),
        Product(2, 102, "Сок", 9000),
        Product(3, 103, "Чай", 8000),
    ]
    fake = FakeScale(
        [
            replace(planned_product(products[0]), message_number=1),
            planned_product(products[2]),
        ]
    )
    device = replace(
        DEVICE, batch_upload=batch, upload_descriptions=True, verify_messages=False
    )
    events = []
    outcome = _run_scales(
        tmp_path, monkeypatch, fake, device, products, on_scale_progress=events.append
    )
    assert outcome.ok
    assert (
        "Совпало: 1. Записано и сверено: 1. Принято без сверки: 1." in outcome.message
    )
    assert "обработано 3 из 3" in events[-1].message


@pytest.mark.parametrize("missing", [False, True])
def test_incomplete_or_duplicate_plu_status_is_not_success(monkeypatch, missing):
    fake = FakeScale()
    first = CatalogEntryResult(1, CatalogEntryStatus.VERIFIED)
    fake.upload_catalog_blocks = Mock(
        return_value=SimpleNamespace(entries=(first,) if missing else (first, first))
    )
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    with pytest.raises(UploadError, match="результатов записи ПЛУ") as error:
        upload_scale_batch(
            DEVICE, "30", [Product(1, 101, "Сыр", 12000), Product(2, 102, "Сок", 9000)]
        )
    result = error.value.result
    assert result.unknown == (1 if missing else 2)
    assert result.verified + result.unknown == 2
    assert fake.upload_catalog_blocks.call_count == 1


def test_sequential_timeout_on_second_message_line(monkeypatch):
    fake = FakeScale()
    fake.write_message_line = Mock(side_effect=[None, ResponseTimeoutError()])
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    device = replace(DEVICE, upload_descriptions=True, verify_messages=False)
    with pytest.raises(UploadError) as error:
        upload_scale(
            device, "30", [Product(1, 101, "Сыр", 12000, description="Состав\nМолоко")]
        )
    result = error.value.result
    assert result.partial == 1 and not result.written
    assert result.accepted_lines == 1 and result.total_lines == 2
    assert not fake.writes and fake.write_message_line.call_count == 2


def test_write_plan_lists_conflicts_and_changes_without_writing(tmp_path, monkeypatch):
    products = [Product(plu, 100 + plu, f"Товар {plu}", 12900) for plu in range(1, 7)]
    products[1] = replace(products[1], price_kopecks=0)
    fake = FakeScale(
        [
            ExtendedPlu(number=2, item_code=102, name="Товар 2", price_minor=11900),
            planned_product(products[2]),
            ExtendedPlu(number=4, item_code=204, name="Чужой товар", price_minor=9000),
            ExtendedPlu(number=7, item_code=105, name="Чужой товар", price_minor=9000),
        ],
        capacity=5,
    )
    saved = fake.records.copy()
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    async def prepare(settings, keys, get_secret, *, trace):
        return {"retail": CatalogResult(products, ["Без цены"])}

    monkeypatch.setattr(jobs, "prepare_upload", prepare)
    device = replace(DEVICE, batch_upload=True, fast_load=True)
    (result,) = jobs.plan_scales(
        Settings({"default": SOURCE}, {"retail": PROFILE}, {"scale": device}),
        ["scale"],
        lambda _env: "1234",
        diagnostics_directory=tmp_path,
    )

    assert not result.ok
    assert [entry.status for entry in result.entries] == [
        "new",
        "changed",
        "unchanged",
        "conflict",
        "conflict",
        "conflict",
    ]
    assert result.entries[1].previous_price == 11900
    assert "занят другим товаром" in result.entries[3].reason
    assert "уже используется в ПЛУ 7" in result.entries[4].reason
    assert "превышает вместимость" in result.entries[5].reason
    assert result.skipped == ("Без цены",)
    plan = format_write_plan(result)
    assert "119,00 → 0,00 ₽/кг" in plan
    assert "обычная этикетка не печатается" in plan
    assert fake.records == saved and fake.events == []


def test_write_plan_includes_source_assortment_and_price_kind_context(
    tmp_path, monkeypatch
):
    source = Source(
        "https://main.example",
        "main",
        "MAIN_USER",
        "MAIN_PASSWORD",
        title="Основная 1С",
    )
    profile = replace(
        PROFILE,
        title="Розничный ассортимент",
        price_kind_title="Розничная",
    )
    device = replace(DEVICE, profile="retail")
    fake = FakeScale()
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    async def prepare(settings, keys, get_secret, *, trace):
        return {"retail": CatalogResult([Product(1, 100, "Яблоки", 12900)], [])}

    monkeypatch.setattr(jobs, "prepare_upload", prepare)
    (result,) = jobs.plan_scales(
        Settings({"default": source}, {"retail": profile}, {"scale": device}),
        ["scale"],
        lambda _env: "1234",
        diagnostics_directory=tmp_path,
    )

    assert result.ok
    assert result.source_title == "Основная 1С"
    assert result.assortment_title == "Розничный ассортимент"
    assert result.price_kind_title == "Розничная"
    plan = format_write_plan(result)
    assert (
        "Источник 1С: Основная 1С · Ассортимент: Розничный ассортимент · "
        "Вид цены: Розничная"
    ) in plan
    assert "main.example" not in plan
    assert "MAIN_PASSWORD" not in plan


def test_write_plan_preparation_failure_keeps_source_and_assortment_context(
    tmp_path, monkeypatch
):
    source = Source(
        "https://main.example",
        "main",
        "MAIN_USER",
        "MAIN_PASSWORD",
        title="Основная 1С",
    )
    profile = replace(PROFILE, title="Розничный ассортимент")
    device = replace(DEVICE, profile="retail")
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    async def prepare(settings, keys, get_secret, *, trace):
        return {
            "retail": PreparationError(
                "session", "default", "retail", "Основная 1С: Нет связи с 1С."
            )
        }

    monkeypatch.setattr(jobs, "prepare_upload", prepare)
    (result,) = jobs.plan_scales(
        Settings({"default": source}, {"retail": profile}, {"scale": device}),
        ["scale"],
        lambda _env: "1234",
        diagnostics_directory=tmp_path,
    )

    assert not result.ok
    assert result.source_title == "Основная 1С"
    assert result.assortment_title == "Розничный ассортимент"
    assert result.price_kind_title == ""
    plan = format_write_plan(result)
    assert "Источник 1С: Основная 1С · Ассортимент: Розничный ассортимент" in plan
    assert "Вид цены:" not in plan
    assert "План не построен: 1С: Основная 1С: Нет связи с 1С." in plan


def test_format_write_plan_omits_uuid_price_kind_from_direct_outcome():
    outcome = ScalePlanOutcome(
        "scale",
        "Весы",
        source_title="Основная 1С",
        assortment_title="Розница",
        price_kind_title="00000000-0000-0000-0000-000000000003",
    )
    plan = format_write_plan(outcome)

    assert "Источник 1С: Основная 1С · Ассортимент: Розница" in plan
    assert "Вид цены:" not in plan
    assert "00000000-0000-0000-0000-000000000003" not in plan


def test_plan_source_title_uses_source_id_or_default_without_endpoint():
    source = Source(
        "https://secret.example",
        "publication",
        "SECRET_USER",
        "SECRET_PASSWORD",
    )
    profile = replace(PROFILE, source_id="branch")
    branch_settings = Settings({"branch": source}, {"retail": profile}, {})
    default_settings = Settings({"default": source}, {"retail": PROFILE}, {})

    assert profile_source_title(branch_settings, "retail") == "branch"
    assert profile_source_title(default_settings, "retail") == "1С"


@pytest.mark.parametrize(
    ("price_kind_title", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("00000000-0000-0000-0000-000000000003", ""),
        ("{00000000-0000-0000-0000-000000000003}", ""),
        (" Розничная ", "Розничная"),
    ],
)
def test_plan_price_kind_title_omits_missing_and_uuid_values(
    price_kind_title, expected
):
    profile = replace(PROFILE, price_kind_title=price_kind_title)
    settings = Settings({"default": SOURCE}, {"retail": profile}, {})
    assert profile_price_kind_title(settings, "retail") == expected


def test_write_plan_timeout_is_not_returned_as_a_complete_plan(monkeypatch):
    class OfflineDuringRead(FakeScale):
        def read_extended_plu(self, plu):
            if plu == 2:
                raise ResponseTimeoutError()
            return super().read_extended_plu(plu)

    fake = OfflineDuringRead()
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    with pytest.raises(ScaleError, match="Истекло время ожидания"):
        plan_scale(
            replace(DEVICE, udp_read_retries=0, fast_load=True),
            "1234",
            [Product(1, 101, "Яблоки", 12900), Product(2, 102, "Груши", 11900)],
        )
    assert fake.plu_reads == Counter({1: 1})
    assert fake.events == []


def _run_scales(
    tmp_path,
    monkeypatch,
    fake,
    device,
    products,
    *,
    on_scale_progress=None,
    action="sync",
    stop_requested=None,
):
    monkeypatch.setattr(scale_client, "open_scale", lambda *_: nullcontext(fake))
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())
    outcomes = []
    settings = Settings({"default": SOURCE}, {"retail": PROFILE}, {"scale": device})
    progress = (
        {} if on_scale_progress is None else {"on_scale_progress": on_scale_progress}
    )
    jobs.run_scales(
        settings,
        ["scale"],
        action,
        lambda _env: "1234",
        lambda _message: None,
        outcomes.append,
        prepared={"retail": CatalogResult(products, [])},
        diagnostics_directory=tmp_path,
        stop_requested=stop_requested,
        **progress,
    )
    (outcome,) = outcomes
    return outcome


def test_unexpected_scale_failure_keeps_other_results_and_safe_trace(
    tmp_path, monkeypatch
):
    def check(scale, *args, **kwargs):
        if scale.port == 1111:
            raise RuntimeError("PRIVATE") from KeyError("SECRET")
        return 42

    monkeypatch.setattr(jobs, "operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(jobs, "check_scale", check)
    settings = Settings(
        {"default": SOURCE},
        {"retail": PROFILE},
        {"first": DEVICE, "next": replace(DEVICE, port=1112)},
    )
    results = []
    jobs.run_scales(
        settings,
        list(settings.scales),
        "check",
        lambda _: "30",
        lambda _: None,
        results.append,
        diagnostics_directory=tmp_path,
    )
    bad, good = results
    assert not bad.ok and good.ok
    assert "Проверка связи" in bad.message and "RuntimeError" in bad.message
    report = resolve_report(tmp_path, bad.diagnostics)
    assert "RuntimeError" in report and "KeyError" in report
    assert (
        "PRIVATE" not in report + bad.message and "SECRET" not in report + bad.message
    )


def _run_scales_many(
    tmp_path,
    monkeypatch,
    devices,
    fakes,
    products,
    *,
    on_scale_progress=None,
    on_progress=None,
    stop_requested=None,
    secret_calls=None,
):
    fakes_by_port = {device.port: fakes[key] for key, device in devices.items()}
    monkeypatch.setattr(
        scale_client,
        "open_scale",
        lambda scale, _password: nullcontext(fakes_by_port[scale.port]),
    )
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    def get_secret(env):
        if secret_calls is not None:
            secret_calls.append(env)
        return "1234"

    outcomes = []
    settings = Settings({"default": SOURCE}, {"retail": PROFILE}, devices)
    jobs.run_scales(
        settings,
        list(devices),
        "sync",
        get_secret,
        on_progress or (lambda _message: None),
        outcomes.append,
        prepared={"retail": CatalogResult(products, [])},
        diagnostics_directory=tmp_path,
        on_scale_progress=on_scale_progress,
        stop_requested=stop_requested,
    )
    return outcomes


@pytest.mark.parametrize(
    ("transport", "batch_upload", "fast_load", "method"),
    [
        (ScaleTransport.UDP, True, False, "blocks"),
        (ScaleTransport.DRIVER, True, True, "blocks"),
        (ScaleTransport.UDP, False, True, "single"),
    ],
)
def test_upload_preserves_fields_and_only_writes_changes(
    tmp_path, monkeypatch, transport, batch_upload, fast_load, method
):
    existing = ExtendedPlu(
        number=1,
        item_code=100,
        name="Старое название",
        price_minor=8000,
        tare_grams=150,
        shelf_life_days=3,
        group_code_or_date=42,
        barcode_format=2,
    )
    unchanged = ExtendedPlu(number=2, item_code=200, name="Товар 2", price_minor=20000)
    fake = FakeScale([existing, unchanged])
    device = replace(
        DEVICE, transport=transport, batch_upload=batch_upload, fast_load=fast_load
    )
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]

    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)

    assert outcome.ok
    assert "Подтверждено 2, записано 1" in outcome.message
    assert fake.writes == [
        (method, [replace(existing, name="Товар 1", price_minor=12900)])
    ]
    assert fake.plu_reads == Counter({1: 1, 2: 1})
    expected_events = [("upload", method)]
    if fast_load:
        expected_events = [("fast_load", True), *expected_events, ("fast_load", False)]
    assert fake.events == expected_events

    fake.writes.clear()
    fake.events.clear()
    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)

    assert outcome.ok
    assert "Подтверждено 2, записано 0" in outcome.message
    assert fake.writes == []
    assert fake.events == []
    assert fake.plu_reads == Counter({1: 2, 2: 2})


def test_plu_readback_disabled_reports_device_acceptance_not_verification(
    tmp_path, monkeypatch
):
    existing = ExtendedPlu(
        number=1, item_code=100, name="Старое название", price_minor=8000
    )
    fake = FakeScale([existing], write_status=CatalogEntryStatus.ACKNOWLEDGED)
    device = replace(
        DEVICE,
        batch_upload=True,
        fast_load=True,
        verify_plu=False,
    )

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        device,
        [Product(1, 100, "Новое название", 12900)],
    )

    assert outcome.ok
    assert "Принято 1, записано 1" in outcome.message
    assert "Подтверждено" not in outcome.message
    assert "Контрольное чтение ПЛУ отключено." in outcome.message
    assert fake.records[1].price_minor == 12900


def test_message_readback_disabled_reports_device_acceptance_not_verification(
    tmp_path, monkeypatch
):
    existing = ExtendedPlu(number=1, item_code=100, name="Товар", price_minor=12900)
    fake = FakeScale([existing])
    device = replace(
        DEVICE,
        upload_descriptions=True,
        verify_messages=False,
    )

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        device,
        [Product(1, 100, "Товар", 12900, description="Состав")],
    )

    assert outcome.ok
    assert "Принято 1, записано 1" in outcome.message
    assert "Подтверждено" not in outcome.message
    assert "Контрольное чтение описаний отключено." in outcome.message
    assert fake.messages[(1, 1)] == "Состав"


def test_message_readback_flag_without_descriptions_keeps_verified_outcome(
    tmp_path, monkeypatch
):
    existing = ExtendedPlu(
        number=1, item_code=100, name="Старое название", price_minor=8000
    )
    fake = FakeScale([existing])
    device = replace(
        DEVICE,
        upload_descriptions=False,
        verify_messages=False,
    )

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        device,
        [Product(1, 100, "Новое название", 12900)],
    )

    assert outcome.ok
    assert "Подтверждено 1, записано 1" in outcome.message
    assert "Записано и сверено: 1. Принято без сверки: 0." in outcome.message


@pytest.mark.parametrize("batch_upload", [False, True])
@pytest.mark.parametrize(
    ("existing_code", "expected"),
    [
        (999, "ПЛУ 2 занят другим товаром"),
        (100, "Код товара 100 уже используется в ПЛУ 2"),
    ],
)
def test_upload_checks_entire_catalog_before_writing(
    tmp_path, monkeypatch, batch_upload, existing_code, expected
):
    fake = FakeScale(
        [ExtendedPlu(number=2, item_code=existing_code, name="Товар", price_minor=5000)]
    )
    device = replace(DEVICE, batch_upload=batch_upload, fast_load=True)
    if existing_code == 999:
        products = [
            Product(1, 100, "Товар 1", 10000),
            Product(2, 200, "Товар 2", 20000),
        ]
    else:
        products = [Product(1, 100, "Товар 1", 10000)]

    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)

    assert not outcome.ok
    assert expected in outcome.message
    assert fake.events == []


@pytest.mark.parametrize(
    ("capacity", "decimal_places", "expected"),
    [(1, 2, "превышает вместимость весов"), (100, 3, "два знака после запятой")],
)
def test_batch_upload_checks_scale_settings_before_writing(
    tmp_path, monkeypatch, capacity, decimal_places, expected
):
    fake = FakeScale(capacity=capacity, decimal_places=decimal_places)
    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        replace(DEVICE, batch_upload=True),
        [Product(1, 100, "Товар 1", 10000), Product(2, 200, "Товар 2", 20000)],
    )

    assert not outcome.ok
    assert expected in outcome.message
    assert fake.writes == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            CatalogEntryStatus.ACKNOWLEDGED,
            "запись подтверждена, но данные не удалось проверить",
        ),
        (CatalogEntryStatus.UNKNOWN, "результат записи неизвестен"),
        (CatalogEntryStatus.VERIFICATION_FAILED, "проверка после записи не прошла"),
        (CatalogEntryStatus.REJECTED, "весы отклонили запись"),
        (CatalogEntryStatus.NOT_SENT, "запись не отправлена"),
    ],
)
def test_batch_upload_reports_failure_and_does_not_retry(
    tmp_path, monkeypatch, status, expected
):
    error = (
        ResponseTimeoutError() if status is CatalogEntryStatus.ACKNOWLEDGED else None
    )
    fake = FakeScale(failure=CatalogEntryResult(7, status, error))
    products = [
        Product(number, 100 + number, f"Товар {number}", 10000 + number)
        for number in range(1, 9)
    ]

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        replace(DEVICE, batch_upload=True, fast_load=True),
        products,
    )

    assert not outcome.ok
    assert "Подтверждено 6 из 8" in outcome.message
    assert f"ПЛУ 7: {expected}" in outcome.message
    assert "ПЛУ 8: запись не отправлена" in outcome.message
    report = resolve_report(tmp_path, outcome.diagnostics)
    assert "Не отправлено на запись:" in report
    if status is not CatalogEntryStatus.NOT_SENT:
        assert f"Результат записи: {status.name}" in report
    [(method, records)] = fake.writes
    assert method == "blocks"
    assert [record.number for record in records] == list(range(1, 9))
    assert fake.events == [
        ("fast_load", True),
        ("upload", "blocks"),
        ("fast_load", False),
    ]


@pytest.mark.parametrize("recovery_fails", [False, True])
def test_lost_fast_load_reply_triggers_recovery(monkeypatch, recovery_fails):
    class DisconnectedScale(FakeScale):
        def set_fast_load(self, enabled):
            super().set_fast_load(enabled)
            raise ResponseTimeoutError()

    initial = DisconnectedScale()
    recovery = DisconnectedScale() if recovery_fails else FakeScale()
    clients = iter([initial, recovery])
    monkeypatch.setattr(
        scale_client, "open_scale", lambda *_: nullcontext(next(clients))
    )
    device = replace(DEVICE, batch_upload=True, fast_load=True)

    with pytest.raises(ScaleError) as raised:
        upload_scale_batch(device, "1234", [Product(1, 10, "Товар", 100)])

    assert "Включение режима быстрой загрузки" in str(raised.value)
    assert ("нажмите «Отмена»" in str(raised.value)) == recovery_fails
    assert initial.events == [("fast_load", True), ("fast_load", False)]
    assert recovery.events == [("fast_load", False)]


def test_batch_upload_with_no_products_fails(tmp_path, monkeypatch):
    fake = FakeScale()
    outcome = _run_scales(
        tmp_path, monkeypatch, fake, replace(DEVICE, batch_upload=True), []
    )

    assert not outcome.ok
    assert "Выборка весовых товаров пуста" in outcome.message
    assert fake.writes == []


@pytest.mark.parametrize("batch_upload", [False, True])
def test_lookup_new_plu_only_skips_lookup_for_existing_plu(
    tmp_path, monkeypatch, batch_upload
):
    existing = ExtendedPlu(
        number=1, item_code=100, name="Старое название", price_minor=8000
    )
    fake = FakeScale([existing])
    device = replace(DEVICE, batch_upload=batch_upload, lookup_new_plu_only=True)
    products = [Product(1, 100, "Новое название", 12900)]

    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)

    assert outcome.ok
    assert "Подтверждено 1, записано 1" in outcome.message
    assert fake.lookups == Counter()
    assert fake.writes == [
        (
            "blocks" if batch_upload else "single",
            [replace(existing, name="Новое название", price_minor=12900)],
        )
    ]

    fake.writes.clear()
    outcome = _run_scales(tmp_path, monkeypatch, fake, device, products)

    assert outcome.ok
    assert "Подтверждено 1, записано 0" in outcome.message
    assert fake.lookups == Counter()
    assert fake.writes == []


def test_upload_checks_code_lookup_for_existing_plu_by_default(tmp_path, monkeypatch):
    existing = ExtendedPlu(number=1, item_code=100, name="Товар", price_minor=8000)
    fake = FakeScale([existing])

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        DEVICE,
        [Product(1, 100, "Товар", 12900)],
    )

    assert outcome.ok
    assert fake.lookups == Counter({100: 1})


def test_lookup_new_plu_only_still_checks_new_plu_code(tmp_path, monkeypatch):
    fake = FakeScale(
        [ExtendedPlu(number=2, item_code=100, name="Другой", price_minor=5000)]
    )
    device = replace(DEVICE, lookup_new_plu_only=True)

    outcome = _run_scales(
        tmp_path, monkeypatch, fake, device, [Product(1, 100, "Новый", 10000)]
    )

    assert not outcome.ok
    assert "Код товара 100 уже используется в ПЛУ 2" in outcome.message
    assert fake.lookups == Counter({100: 1})
    assert fake.events == []


def test_lookup_new_plu_only_rejects_plu_of_another_product(tmp_path, monkeypatch):
    fake = FakeScale(
        [ExtendedPlu(number=1, item_code=999, name="Другой", price_minor=5000)]
    )
    device = replace(DEVICE, lookup_new_plu_only=True)

    outcome = _run_scales(
        tmp_path, monkeypatch, fake, device, [Product(1, 100, "Товар", 10000)]
    )

    assert not outcome.ok
    assert "ПЛУ 1 занят другим товаром" in outcome.message
    assert fake.lookups == Counter()
    assert fake.writes == []


def test_scale_progress_reports_stages_and_confirmed_count(tmp_path, monkeypatch):
    existing = ExtendedPlu(
        number=1, item_code=100, name="Старое название", price_minor=8000
    )
    unchanged = ExtendedPlu(number=2, item_code=200, name="Товар 2", price_minor=20000)
    fake = FakeScale([existing, unchanged])
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]
    events = []

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        DEVICE,
        products,
        on_scale_progress=events.append,
    )

    assert outcome.ok
    assert all(isinstance(event, ScaleProgress) for event in events)
    assert {(event.key, event.index, event.total) for event in events} == {
        ("scale", 1, 1)
    }
    messages = [event.message for event in events]
    assert messages[0] == "Подключение к весам…"
    assert "Сверка ассортимента с весами…" in messages
    assert "Сверка ассортимента: 1 из 2…" in messages
    assert "Сверка ассортимента: 2 из 2…" in messages
    assert "Запись и проверка изменённых ПЛУ: 1…" in messages
    assert messages[-1] == "Запись и проверка: подтверждено 2 из 2."


def test_batch_scale_progress_uses_stages_without_percentage(tmp_path, monkeypatch):
    fake = FakeScale()
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]
    events = []

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        replace(DEVICE, batch_upload=True),
        products,
        on_scale_progress=events.append,
    )

    assert outcome.ok
    messages = [event.message for event in events]
    assert messages[0] == "Подключение к весам…"
    assert "Сверка ассортимента с весами…" in messages
    assert "Запись блока изменённых ПЛУ: 2 и контрольное чтение…" in messages
    assert messages[-1] == "Запись и проверка: подтверждено 2 из 2."
    assert all("%" not in message for message in messages)


@pytest.mark.parametrize("batch_upload", [False, True])
def test_stop_during_write_finishes_current_scale_and_skips_following(
    tmp_path, monkeypatch, batch_upload
):
    stopped = {"requested": False}

    class StopAfterWriteScale(FakeScale):
        def _upload(self, method, records):
            result = super()._upload(method, records)
            stopped["requested"] = True
            return result

    first = StopAfterWriteScale()
    second = FakeScale()
    devices = {
        "first": replace(
            DEVICE,
            name="Первые весы",
            port=1111,
            batch_upload=batch_upload,
            fast_load=True,
        ),
        "second": replace(
            DEVICE,
            name="Вторые весы",
            port=2222,
            batch_upload=batch_upload,
            fast_load=True,
        ),
    }
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]
    progress = []
    messages = []
    secret_calls = []

    outcomes = _run_scales_many(
        tmp_path,
        monkeypatch,
        devices,
        {"first": first, "second": second},
        products,
        on_scale_progress=progress.append,
        on_progress=messages.append,
        stop_requested=lambda: stopped["requested"],
        secret_calls=secret_calls,
    )

    assert [outcome.key for outcome in outcomes] == ["first", "second"]
    first_outcome, second_outcome = outcomes
    assert first_outcome.ok and not first_outcome.unprocessed
    assert "Подтверждено 2, записано 2" in first_outcome.message
    assert first.records[1].price_minor == 12900
    assert first.records[2].price_minor == 20000
    assert first.writes
    expected_method = "blocks" if batch_upload else "single"
    assert {method for method, _records in first.writes} == {expected_method}
    if batch_upload:
        assert [record.number for record in first.writes[0][1]] == [1, 2]
    else:
        assert [
            record.number for _method, records in first.writes for record in records
        ] == [1, 2]
    assert first.events[0] == ("fast_load", True)
    assert first.events[-1] == ("fast_load", False)

    assert second.events == []
    assert second.plu_reads == Counter()
    assert second.lookups == Counter()
    assert second.writes == []
    assert second.records == {}
    assert not second_outcome.ok
    assert second_outcome.unprocessed
    assert not second_outcome.partial
    assert second_outcome.message == UNPROCESSED_MESSAGE
    assert second_outcome.diagnostics == ""
    assert {event.key for event in progress} == {"first"}
    assert all("Вторые весы" not in message for message in messages)
    assert secret_calls == ["unused"]


@pytest.mark.parametrize("batch_upload", [False, True])
def test_stop_from_scale_progress_finishes_current_scale(
    tmp_path, monkeypatch, batch_upload
):
    stopped = {"requested": False}
    progress = []

    def on_progress(event):
        progress.append(event)
        if event.key == "first" and event.message.startswith("Запись"):
            stopped["requested"] = True

    first = FakeScale()
    second = FakeScale()
    devices = {
        "first": replace(
            DEVICE, name="Первые весы", port=1111, batch_upload=batch_upload
        ),
        "second": replace(
            DEVICE, name="Вторые весы", port=2222, batch_upload=batch_upload
        ),
    }
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]

    outcomes = _run_scales_many(
        tmp_path,
        monkeypatch,
        devices,
        {"first": first, "second": second},
        products,
        on_scale_progress=on_progress,
        stop_requested=lambda: stopped["requested"],
    )

    first_outcome, second_outcome = outcomes
    assert first_outcome.ok and not first_outcome.unprocessed
    assert "Подтверждено 2, записано 2" in first_outcome.message
    assert first.records[1].price_minor == 12900
    assert first.records[2].price_minor == 20000
    assert second.events == [] and second.writes == [] and second.records == {}
    assert not second_outcome.ok
    assert second_outcome.unprocessed
    assert second_outcome.message == UNPROCESSED_MESSAGE


def test_stop_before_first_scale_marks_all_keys_unprocessed(tmp_path, monkeypatch):
    first = FakeScale()
    second = FakeScale()
    devices = {
        "first": replace(DEVICE, name="Первые весы", port=1111),
        "second": replace(DEVICE, name="Вторые весы", port=2222),
    }
    products = [Product(1, 100, "Товар 1", 12900)]
    progress = []
    messages = []
    secret_calls = []

    outcomes = _run_scales_many(
        tmp_path,
        monkeypatch,
        devices,
        {"first": first, "second": second},
        products,
        on_scale_progress=progress.append,
        on_progress=messages.append,
        stop_requested=lambda: True,
        secret_calls=secret_calls,
    )

    assert [outcome.key for outcome in outcomes] == ["first", "second"]
    for outcome in outcomes:
        assert not outcome.ok
        assert outcome.unprocessed
        assert not outcome.partial
        assert outcome.message == UNPROCESSED_MESSAGE
        assert outcome.diagnostics == ""
    assert first.events == second.events == []
    assert first.plu_reads == second.plu_reads == Counter()
    assert first.writes == second.writes == []
    assert first.records == second.records == {}
    assert progress == []
    assert messages == []
    assert secret_calls == []


def test_stop_after_last_scale_leaves_all_outcomes_processed(tmp_path, monkeypatch):
    stopped = {"requested": False}

    class StopAfterWriteScale(FakeScale):
        def _upload(self, method, records):
            result = super()._upload(method, records)
            stopped["requested"] = True
            return result

    first = FakeScale()
    second = StopAfterWriteScale()
    devices = {
        "first": replace(DEVICE, name="Первые весы", port=1111),
        "second": replace(DEVICE, name="Вторые весы", port=2222),
    }
    products = [Product(1, 100, "Товар 1", 12900), Product(2, 200, "Товар 2", 20000)]

    outcomes = _run_scales_many(
        tmp_path,
        monkeypatch,
        devices,
        {"first": first, "second": second},
        products,
        stop_requested=lambda: stopped["requested"],
    )

    assert [outcome.key for outcome in outcomes] == ["first", "second"]
    assert all(outcome.ok for outcome in outcomes)
    assert all(not outcome.unprocessed for outcome in outcomes)
    assert first.records[1].price_minor == 12900
    assert second.records[2].price_minor == 20000
    assert second.events


def test_check_action_does_not_consult_stop_request(tmp_path, monkeypatch):
    fake = FakeScale(capacity=77)
    calls = []

    outcome = _run_scales(
        tmp_path,
        monkeypatch,
        fake,
        DEVICE,
        [],
        action="check",
        stop_requested=lambda: calls.append(True) or True,
    )

    assert outcome.ok
    assert "77" in outcome.message
    assert calls == []
    assert fake.events == []
    assert fake.plu_reads == Counter()


def test_two_sources_plan_and_upload_isolate_failed_source(tmp_path, monkeypatch):
    opened: list[str] = []

    class FakeInfobase:
        def __init__(self, source: Source) -> None:
            self.source = source

        async def __aenter__(self):
            opened.append(self.source.publication)
            if self.source.publication == "main":
                raise OSError("main unavailable")
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(
        jobs, "open_source", lambda source, _get_secret: FakeInfobase(source)
    )
    branch_products = [Product(2, 202, "Филиал", 20000)]

    async def read_catalog(
        infobase, profile, *, trace=None, timezone=None, cutoff=None
    ):
        assert infobase.source.publication == "branch"
        return CatalogResult(branch_products, [])

    monkeypatch.setattr(jobs, "read_catalog", read_catalog)
    monkeypatch.setattr(jobs, "operation_lock", lambda _name: nullcontext())

    main_source = Source(
        "https://main.example",
        "main",
        "MAIN_USER",
        "MAIN_PASSWORD",
        "Europe/Moscow",
        title="Основная",
    )
    branch_source = Source(
        "https://branch.example",
        "branch",
        "BRANCH_USER",
        "BRANCH_PASSWORD",
        "Asia/Vladivostok",
        title="Филиал",
    )
    main_profile = replace(PROFILE, source_id="main")
    branch_profile = replace(PROFILE, source_id="branch")
    main_device = replace(
        DEVICE, name="Основные весы", port=1111, profile="main_profile"
    )
    branch_device = replace(
        DEVICE, name="Весы филиала", port=2222, profile="branch_profile"
    )
    settings = Settings(
        {"main": main_source, "branch": branch_source},
        {"main_profile": main_profile, "branch_profile": branch_profile},
        {"main": main_device, "branch": branch_device},
    )
    main_fake = FakeScale()
    branch_fake = FakeScale()

    def open_scale(scale, _password):
        return nullcontext(branch_fake if scale.port == 2222 else main_fake)

    monkeypatch.setattr(scale_client, "open_scale", open_scale)

    def get_secret(_name):
        return "TOP-SECRET"

    plan = jobs.plan_scales(
        settings,
        ["main", "branch"],
        get_secret,
        diagnostics_directory=tmp_path,
    )
    main_plan, branch_plan = plan
    assert not main_plan.ok
    assert "Основная" in main_plan.error
    assert "main.example" not in main_plan.error
    assert "TOP-SECRET" not in main_plan.error
    assert "MAIN_PASSWORD" not in main_plan.error
    assert branch_plan.ok
    assert [entry.product.plu for entry in branch_plan.entries] == [2]
    assert branch_fake.writes == []
    assert main_fake.writes == []

    outcomes = []
    messages = []
    jobs.run_scales(
        settings,
        ["main", "branch"],
        "sync",
        get_secret,
        messages.append,
        outcomes.append,
        diagnostics_directory=tmp_path,
    )
    main_outcome, branch_outcome = outcomes
    assert [outcome.key for outcome in outcomes] == ["main", "branch"]
    assert not main_outcome.ok
    assert "Основная" in main_outcome.message
    assert "main.example" not in main_outcome.message
    assert main_fake.writes == [] and main_fake.events == []
    assert branch_outcome.ok
    assert "Подтверждено 1, записано 1" in branch_outcome.message
    assert branch_fake.records[2].price_minor == 20000
    assert sorted(opened) == ["branch", "branch", "main", "main"]
