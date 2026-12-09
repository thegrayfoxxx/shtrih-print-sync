import asyncio
import socket
import ssl
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from threading import Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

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
def serve(
    status: int, *locations: str, tls: ssl.SSLContext | None = None
) -> Generator[tuple[str, list[str]]]:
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
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        scheme = "https" if tls is not None else "http"
        yield f"{scheme}://127.0.0.1:{server.server_port}/releases/latest", requests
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


def test_update_rejects_an_untrusted_certificate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "certificate.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    with serve(302, TAG_URL, tls=tls) as (url, requests):
        monkeypatch.setattr(updates, "LATEST_RELEASE_URL", url)
        with pytest.raises(
            UpdateCheckError, match="сертификат GitHub.*Код проверки:"
        ) as error:
            asyncio.run(check_for_update("0.2.0"))

    assert error.value.http_status is None
    assert "127.0.0.1" not in str(error.value)
    assert requests == []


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
