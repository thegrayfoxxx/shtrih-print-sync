"""Запуск UDP-тестов на собственном пустом эмуляторе."""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from shtrih_print_sync.domain.settings import Scale
from shtrih_print_sync.infrastructure.scales.client import check_scale

HOST = "127.0.0.1"


def check_ready(process: subprocess.Popen, port: int, log: Path) -> None:
    # Между выбором порта и bind его мог занять другой процесс.
    # До чтения ждём подтверждения bind именно от нашего экземпляра.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Эмулятор завершился с кодом {process.returncode}")
        if f"listening on {HOST}:{port} (UDP)" in log.read_text(encoding="utf-8"):
            scale = Scale("Эмулятор", HOST, port, 0, "unused", "retail")
            print(
                f"UDP {HOST}:{port}, вместимость ПЛУ: {check_scale(scale, '30')}",
                file=sys.stderr,
                flush=True,
            )
            return
        time.sleep(0.1)
    raise TimeoutError("Эмулятор не подтвердил запуск")


def run_tests(port: int, report: Path) -> None:
    env = os.environ.copy()
    env.pop("SHTRIH_TEST_DRIVER", None)
    env.pop("SHTRIH_TEST_LOCAL_PORT", None)
    env["SHTRIH_TEST_EMULATOR_PORT"] = str(port)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            "udp",
            "-rs",
            f"--junitxml={report}",
            "tests/test_scale.py",
            "tests/test_multisource_e2e.py",
            "tests/test_scale_restart.py",
            "tests/test_automation.py",
        ],
        env=env,
        timeout=180,
        check=True,
    )
    cases = ElementTree.parse(report).findall(".//testcase")
    if not cases or any(case.find("skipped") is not None for case in cases):
        raise RuntimeError("Набор UDP пуст или содержит пропущенные проверки")


@contextmanager
def _emulator_directory() -> Generator[str]:
    directory = TemporaryDirectory()
    try:
        yield directory.name
    finally:
        # Windows иногда освобождает журнал позже завершения процесса-обёртки.
        deadline = time.monotonic() + 5
        while True:
            try:
                directory.cleanup()
                break
            except PermissionError as error:
                if (
                    getattr(error, "winerror", None) != 32
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.1)


@contextmanager
def emulator(*, layout: int = 0) -> Generator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((HOST, 0))
        port = probe.getsockname()[1]
    with _emulator_directory() as tmp:
        log = Path(tmp) / "emulator.log"
        with (
            log.open("wb") as stream,
            subprocess.Popen(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-m",
                    "shtrih_print_emulator",
                    "--host",
                    HOST,
                    "--port",
                    str(port),
                    "--database",
                    ":memory:",
                    "--layout",
                    str(layout),
                ],
                cwd=tmp,
                stdout=stream,
                stderr=subprocess.STDOUT,
            ) as process,
        ):
            try:
                check_ready(process, port, log)
                yield port
                if process.poll() is not None:
                    raise RuntimeError("Эмулятор остановился во время проверки")
            except BaseException:
                print(
                    log.read_text(encoding="utf-8", errors="replace"), file=sys.stderr
                )
                raise
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def main() -> None:
    with TemporaryDirectory() as tmp, emulator() as port:
        run_tests(port, Path(tmp) / "udp.xml")


if __name__ == "__main__":
    main()
