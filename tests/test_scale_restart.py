"""После аварии устанавливаем состояние по эмулятору, а не по журналу."""

import os
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from shtrih_print_sync.application.results import Outcome, OutcomeStatus
from shtrih_print_sync.domain.catalog import CatalogResult, Product
from shtrih_print_sync.domain.settings import Scale, Settings
from shtrih_print_sync.infrastructure.jobs import run_scales
from shtrih_print_sync.infrastructure.scales.client import open_scale
from shtrih_print_sync.infrastructure.scales.preflight import plan_scale
from shtrih_print_sync.infrastructure.scales.upload import upload_scale
from shtrih_print_sync.infrastructure.storage.files import data_dir, operation_lock
from shtrih_print_sync.infrastructure.storage.history import History

INTERRUPTED = 74
HOST = "127.0.0.1"
ITEM = Product(37, 1037, "Тест", 15000)
OLD = replace(ITEM, price_kopecks=10000)
pytestmark = [
    pytest.mark.udp,
    pytest.mark.skipif(
        "SHTRIH_TEST_EMULATOR_PORT" not in os.environ,
        reason="Requires a fresh loopback emulator",
    ),
]


def _scale(port, stage):
    return Scale(
        "Тест",
        HOST,
        port,
        0,
        "unused",
        "test",
        fast_load=stage == "description",
        upload_descriptions=stage == "description",
    )


def _before_history(scale):
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    history = History(directory / "history.sqlite3")
    history.record(
        "check", Outcome("test", "Тест", OutcomeStatus.SUCCESS, "До"), "test"
    )

    def interrupt(outcome):
        assert outcome.ok
        print("history", flush=True)
        os._exit(INTERRUPTED)

    run_scales(
        Settings({}, {}, {"test": scale}),
        ["test"],
        "sync",
        lambda _: "30",
        lambda _: None,
        interrupt,
        before_upload=lambda key: history.begin_sync(key, scale.name, "restart", 0),
        prepared={"test": CatalogResult([ITEM], [])},
    )
    raise AssertionError("Не получен итог обмена")


def _interrupt_upload(port, stage):
    scale = _scale(port, stage)
    if stage == "history":
        _before_history(scale)
    item = replace(ITEM, description="Состав") if scale.upload_descriptions else ITEM
    send = socket.socket.send

    def interrupt(sock, packet):
        # SDK отправляет даже одну запись каталога командой 0x55.
        if len(packet) < 3 or packet[2] != 0x55:
            return send(sock, packet)
        assert sock.getpeername() == (HOST, port)
        if stage == "applied":
            sent = send(sock, packet)
            assert sent == len(packet)
        elif stage == "lost":
            # Пакет покидает клиент, но не доходит до эмулятора.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink:
                sink.bind((HOST, 0))
                sock.connect(sink.getsockname())
                sent = send(sock, packet)
                assert sent == len(packet)
        print(stage, flush=True)
        os._exit(INTERRUPTED)

    with patch.object(socket.socket, "send", interrupt):
        upload_scale(scale, "30", [item])
    raise AssertionError("Не достигнута запись ПЛУ")


def _restart(port, stage):
    scale = _scale(port, stage)
    item = ITEM
    if stage == "description":
        item = replace(ITEM, description="Состав")
        with open_scale(scale, "30") as client:
            assert client.read_mode().mode_flags & (1 << 14)
            assert client.read_message_line(item.plu, 1).text == item.description
            assert client.read_extended_plu(item.plu).price_minor == OLD.price_kopecks
            # Только для собственного эмулятора: имитация ручного восстановления.
            client.set_fast_load(False)
            assert not client.read_mode().mode_flags & (1 << 14)
    if stage == "history":
        with operation_lock("exchange"):
            history = History(data_dir() / "history.sqlite3")
            assert len(history.pending_syncs()) == 1
            assert history.recent()[1][-1] == "До"
            assert "свер" in history.recent()[0][-1]
            assert not history.last_successes()
    applied = stage in ("applied", "history")
    (entry,) = plan_scale(scale, "30", [item])
    assert entry.status == ("unchanged" if applied else "changed")
    assert entry.previous_price == (ITEM if applied else OLD).price_kopecks
    with open_scale(scale, "30") as client:
        assert client.read_extended_plu(item.plu).price_minor == entry.previous_price
    result = upload_scale(scale, "30", [item])
    assert result.written == int(not applied)
    assert result.verified_lines == 0
    assert plan_scale(scale, "30", [item])[0].status == "unchanged"


@pytest.mark.parametrize("stage", ["lost", "applied", "description", "history"])
def test_reconcile_after_interrupted_upload(tmp_path, stage, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts.check_udp import emulator

    with emulator(layout=1) as port:
        assert upload_scale(_scale(port, stage), "30", [OLD]).written == 1
        cmd = [sys.executable, "-m", "tests.test_scale_restart", stage]
        env = {
            **os.environ,
            "LOCALAPPDATA": str(tmp_path),
            "SHTRIH_TEST_EMULATOR_PORT": str(port),
        }
        stopped = subprocess.run(
            [*cmd, "interrupt"], env=env, capture_output=True, timeout=30
        )
        assert stopped.returncode == INTERRUPTED, stopped.stderr
        assert stopped.stdout.strip() == stage.encode()
        subprocess.run([*cmd, "restart"], env=env, check=True, timeout=30)


if __name__ == "__main__":
    operation = _restart if sys.argv[2] == "restart" else _interrupt_upload
    operation(int(os.environ["SHTRIH_TEST_EMULATOR_PORT"]), sys.argv[1])
