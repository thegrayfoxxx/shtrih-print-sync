"""Проверки границы 1С на изолированном стенде с временным сертификатом."""

import asyncio
import ssl
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address

import pytest
from aiohttp import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from shtrih_print_sync.application.results import PreparationError
from shtrih_print_sync.domain.settings import Profile, Settings
from shtrih_print_sync.infrastructure import jobs
from shtrih_print_sync.infrastructure.diagnostics import trace as diagnostics
from shtrih_print_sync.infrastructure.diagnostics.settings import (
    LOG_LEVELS,
    LogSettings,
)
from shtrih_print_sync.infrastructure.diagnostics.trace import Trace, resolve_report
from shtrih_print_sync.infrastructure.storage.decoding import load_source


def _settings(port):
    source = load_source(
        {
            "url": f"https://127.0.0.1:{port}/PRIVATE_BASE",
            "username_env": "PRIVATE_LOGIN",
            "password_env": "PRIVATE_PASSWORD",
        }
    )
    profile = Profile(
        "Catalog_Goods",
        "DeletionMark eq false",
        "PLU",
        "Code",
        "Description",
        "Price",
        None,
        None,
    )
    return Settings({"default": source}, {"shop": profile}, {})


async def _prepare(port, directory):
    with Trace("Подготовка", directory) as trace:
        results = await jobs.prepare_profiles(
            _settings(port), ["shop"], lambda key: f"PRIVATE_VALUE_{key}", trace=trace
        )
    failure = results["shop"]
    assert isinstance(failure, PreparationError)
    report = resolve_report(directory, trace.reference)
    records = "".join(
        p.read_text(encoding="utf-8")
        for p in (directory / "diagnostics").glob("*.jsonl")
    )
    for text in (records, report, failure.message):
        assert "PRIVATE" not in text
    return failure.message, report, records


@pytest.mark.parametrize("level", LOG_LEVELS)
def test_nested_http_error_keeps_only_type_and_numeric_status(
    tmp_path, monkeypatch, level
):
    monkeypatch.setattr(
        diagnostics, "load_log_settings", lambda _: LogSettings(level=level)
    )

    class HttpClientError(ClientError):
        status = 403
        headers = {"Set-Cookie": "PRIVATE_COOKIE"}

    def fail(source, secret):
        error = HttpClientError(f"Authorization: Bearer {secret(source.password_env)}")
        raise error from ValueError("https://PRIVATE_HOST/?token=PRIVATE_TOKEN")

    monkeypatch.setattr(jobs, "open_source", fail)
    _, report, records = asyncio.run(_prepare(443, tmp_path))
    for text in (report, records):
        assert "HttpClientError, status=403" in text
        assert "ValueError" in text


def _server_context(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "loopback.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(pem)
    finally:
        pem.unlink()
    return context


def test_untrusted_certificate_stops_preparation_before_http(tmp_path):
    accepted = []

    def connected(reader, writer):
        accepted.append(True)
        writer.close()

    async def run():
        async with await asyncio.start_server(
            connected, "127.0.0.1", 0, ssl=_server_context(tmp_path)
        ) as server:
            return await _prepare(server.sockets[0].getsockname()[1], tmp_path)

    message, report, _ = asyncio.run(run())
    assert not accepted
    assert "ClientConnectorCertificateError" in report
    assert "сертификат" in message
