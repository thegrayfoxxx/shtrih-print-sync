import asyncio
import socket
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from shtrih_print_sync import updates
from shtrih_print_sync.updates import (
    CachedReleaseCheck,
    ReleaseCheck,
    Update,
    UpdateCheckError,
    check_for_update,
    load_cached_check,
    save_cached_check,
)

TAG_PATH = "/thegrayfoxxx/shtrih-print-sync/releases/tag/v1.10.0"
TAG_URL = f"https://github.com{TAG_PATH}"


@contextmanager
def serve(status: int, *locations: str) -> Generator[tuple[str, list[str]]]:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            self.send_response(status)
            for location in locations:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/releases/latest", requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("location", [TAG_URL, TAG_PATH])
def test_github_redirect_is_used_without_following_it(
    monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    with serve(302, location) as (url, requests):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        release = asyncio.run(check_for_update("0.2.0"))

    assert release == ReleaseCheck("1.10.0", 302)
    assert release.update_for("1.9.9") == Update("1.10.0", TAG_URL)
    assert release.update_for("1.10.0") is None
    assert release.update_for("1.10.1") is None
    assert requests == ["/releases/latest"]


@pytest.mark.parametrize(
    "locations",
    [
        (),
        (TAG_URL, TAG_URL),
        (TAG_URL.replace("https:", "http:"),),
        (f"https://evil.example{TAG_PATH}",),
        (f"//github.com{TAG_PATH}",),
        (f"https://github.com@evil.example{TAG_PATH}",),
        (f"https://github.com:443{TAG_PATH}",),
        (TAG_URL.replace("shtrih-print-sync", "other-repo"),),
        (f"{TAG_URL}-rc.1",),
        (f"{TAG_URL}+build",),
        (TAG_URL.replace("1.10.0", "1.010.0"),),
        (f"{TAG_URL}?secret=private",),
        (f"{TAG_URL}#section",),
    ],
)
def test_unexpected_redirect_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, locations: tuple[str, ...]
) -> None:
    with serve(302, *locations) as (url, requests):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        with pytest.raises(UpdateCheckError, match="неожиданный ответ") as error:
            asyncio.run(check_for_update("0.2.0"))

    assert error.value.http_status == 302
    assert "private" not in str(error.value)
    assert requests == ["/releases/latest"]


@pytest.mark.parametrize("status", [200, 403, 404, 429, 500])
def test_other_responses_report_http_status(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    with serve(status) as (url, _):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        with pytest.raises(UpdateCheckError, match=f"HTTP {status}") as error:
            asyncio.run(check_for_update("0.2.0"))
        assert error.value.http_status == status


def test_connection_error_does_not_expose_underlying_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(updates, "LATEST_RELEASE_URL", f"http://127.0.0.1:{port}")
    with pytest.raises(UpdateCheckError, match="Не удалось подключиться") as error:
        asyncio.run(check_for_update("0.2.0"))
    assert error.value.http_status is None
    assert "127.0.0.1" not in str(error.value)


def test_timeout_has_its_own_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(updates, "CHECK_TIMEOUT", 0.001)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        monkeypatch.setattr(
            updates, "LATEST_RELEASE_URL", f"http://127.0.0.1:{port}/releases/latest"
        )
        with pytest.raises(UpdateCheckError, match="не ответил вовремя"):
            asyncio.run(check_for_update("0.2.0"))


def test_cache_saves_verified_result_without_a_url(tmp_path: Path) -> None:
    check = CachedReleaseCheck(12345, ReleaseCheck("0.2.4", 302))
    assert load_cached_check(tmp_path) is None
    save_cached_check(tmp_path, check)
    assert load_cached_check(tmp_path) == check
    assert "https://" not in (tmp_path / updates.CHECK_CACHE).read_text()


@pytest.mark.parametrize(
    "content",
    [
        "{",
        '{"checked_at": true, "latest_version": "0.2.4", "http_status": 302}',
        '{"checked_at": 123, "latest_version": "0.2.4-rc.1", "http_status": 302}',
        '{"checked_at": 123, "latest_version": "0.2.4", "http_status": 500}',
    ],
)
def test_corrupt_or_unsuccessful_cache_is_ignored(tmp_path: Path, content: str) -> None:
    (tmp_path / updates.CHECK_CACHE).write_text(content, encoding="utf-8")
    assert load_cached_check(tmp_path) is None
