import asyncio
import hashlib
import json
import socket
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from shtrih_print_sync import update_package
from shtrih_print_sync.updates import Update, UpdateCheckError

VERSION = "1.2.3"
REPOSITORY = "https://github.com/thegrayfoxxx/shtrih-print-sync"
SETUP_NAME = "ShtrihPrintSync-Setup.exe"


@dataclass(frozen=True)
class Reply:
    body: bytes
    status: int = 200
    content_length: int | None = None
    abort: bool = False


@contextmanager
def _serve(
    routes: dict[str, Reply],
) -> Generator[tuple[str, list[str]]]:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            requests.append(path)
            reply = routes.get(path, Reply(b"not found", status=404))
            self.send_response(reply.status)
            length = (
                len(reply.body)
                if reply.content_length is None
                else reply.content_length
            )
            self.send_header("Content-Length", str(length))
            if reply.abort:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(reply.body)
            if reply.abort:
                self.wfile.flush()
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.fixture
def signing_key(monkeypatch: pytest.MonkeyPatch) -> ed25519.Ed25519PrivateKey:
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    monkeypatch.setattr(update_package, "PUBLIC_KEY", raw)
    return key


def _manifest(
    version: str,
    package: bytes,
    *,
    sha256: str | None = None,
    size: int | None = None,
) -> bytes:
    payload = {
        "version": version,
        "sha256": hashlib.sha256(package).hexdigest() if sha256 is None else sha256,
        "size": len(package) if size is None else size,
    }
    return json.dumps(payload, separators=(",", ":")).encode()


def _routes(
    version: str,
    manifest: bytes,
    signature: bytes,
    package: Reply,
) -> dict[str, Reply]:
    prefix = f"/v{version}"
    return {
        f"{prefix}/update-manifest.json": Reply(manifest),
        f"{prefix}/update-manifest.sig": Reply(signature),
        f"{prefix}/{SETUP_NAME}": package,
    }


def _use_server(monkeypatch: pytest.MonkeyPatch, base: str) -> None:
    monkeypatch.setattr(update_package, "RELEASE_DOWNLOAD_URL", base)
    # Local test servers are plain HTTP. Production URL validation is covered
    # separately, while these tests exercise the real streaming and file code.
    monkeypatch.setattr(update_package, "_validate_initial_url", lambda url: None)
    monkeypatch.setattr(update_package, "_validate_redirect_url", lambda url: None)


def _download(
    data_directory: Path,
    version: str = VERSION,
    *,
    on_progress: Callable[[update_package.UpdateProgress], None] | None = None,
) -> Path:
    update = Update(
        version,
        f"{REPOSITORY}/releases/tag/v{version}",
    )
    return asyncio.run(
        update_package.download_update(
            update,
            data_directory,
            on_progress=on_progress,
        )
    )


def _target(data_directory: Path, version: str = VERSION) -> Path:
    return data_directory / "updates" / f"ShtrihPrintSync-Setup-{version}.exe"


def _assert_no_package(data_directory: Path, version: str = VERSION) -> None:
    updates = data_directory / "updates"
    assert not _target(data_directory, version).exists()
    if updates.exists():
        assert list(updates.iterdir()) == []


def test_download_update_verifies_signature_hash_and_size(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer payload" * 100
    manifest = _manifest(VERSION, package)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, requests):
        _use_server(monkeypatch, base)
        result = _download(tmp_path)

    assert result == _target(tmp_path)
    assert result.read_bytes() == package
    assert list(result.parent.iterdir()) == [result]
    assert requests == [
        f"/v{VERSION}/update-manifest.json",
        f"/v{VERSION}/update-manifest.sig",
        f"/v{VERSION}/{SETUP_NAME}",
    ]


def test_download_update_reports_stages_and_signed_totals(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer payload" * 10_000
    manifest = _manifest(VERSION, package)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))
    progress: list[update_package.UpdateProgress] = []

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        result = _download(tmp_path, on_progress=progress.append)

    messages = [item.message for item in progress]
    manifest_stage = "Скачиваем манифест обновления…"
    signature_stage = "Скачиваем подпись обновления…"
    verify_stage = "Проверяем подпись обновления…"
    download_stage = "Скачиваем установщик обновления…"
    integrity_stage = "Проверяем целостность установщика…"

    assert messages[0] == manifest_stage
    assert (
        messages.index(manifest_stage)
        < messages.index(signature_stage)
        < messages.index(verify_stage)
        < messages.index(download_stage)
    )

    download = [item for item in progress if item.message == download_stage]
    assert download[0] == update_package.UpdateProgress(download_stage, 0, len(package))
    assert download[-1].received == len(package)
    assert download[-1].total == len(package)
    received = [item.received for item in download if item.received is not None]
    assert len(received) == len(download)
    assert received == sorted(received)

    assert progress[-1] == update_package.UpdateProgress(integrity_stage)
    other_stages = [item for item in progress if item.message != download_stage]
    assert all(item.received is None and item.total is None for item in other_stages)
    assert result == _target(tmp_path)
    assert result.read_bytes() == package


def test_download_progress_is_throttled(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer payload" * 10_000
    manifest = _manifest(VERSION, package)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))
    progress: list[update_package.UpdateProgress] = []
    monkeypatch.setattr(update_package, "_PROGRESS_INTERVAL", 3600.0)

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        _download(tmp_path, on_progress=progress.append)

    download = [
        item for item in progress if item.message == "Скачиваем установщик обновления…"
    ]
    assert [item.received for item in download] == [0, len(package)]


def test_cached_package_reports_only_cache_message_without_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"already verified installer")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    _use_server(monkeypatch, f"http://127.0.0.1:{port}")
    progress: list[update_package.UpdateProgress] = []

    assert _download(tmp_path, on_progress=progress.append) == target
    assert progress == [
        update_package.UpdateProgress("Используем уже скачанный установщик.")
    ]


def test_tampered_manifest_signature_is_rejected(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package)
    signature = signing_key.sign(manifest)
    tampered = manifest[:-1] + b" "
    routes = _routes(VERSION, tampered, signature, Reply(package))
    progress: list[update_package.UpdateProgress] = []

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path, on_progress=progress.append)

    assert "Подпись обновления недействительна." in str(error.value)
    messages = [item.message for item in progress]
    assert messages[-1] == "Проверяем подпись обновления…"
    assert "Скачиваем установщик обновления…" not in messages
    assert "Проверяем целостность установщика…" not in messages
    assert all(item.received is None and item.total is None for item in progress)
    _assert_no_package(tmp_path)


def test_valid_signature_with_wrong_manifest_version_is_rejected(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest("9.9.9", package)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    assert "Версия в манифесте" in str(error.value)
    _assert_no_package(tmp_path)


def test_valid_signature_with_wrong_sha256_is_rejected(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package, sha256="0" * 64)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    assert "Контрольная сумма" in str(error.value)
    _assert_no_package(tmp_path)


def test_truncated_package_is_rejected_and_temporary_file_removed(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package, size=len(package) + 10)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    assert "загружен не полностью" in str(error.value)
    _assert_no_package(tmp_path)


def test_oversized_package_is_rejected_and_temporary_file_removed(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package, size=len(package) - 1)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    assert "больше заявленного" in str(error.value)
    _assert_no_package(tmp_path)


def test_manifest_size_over_cap_is_rejected(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package, size=update_package.MAX_PACKAGE_BYTES + 1)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError):
            _download(tmp_path)

    _assert_no_package(tmp_path)


def test_stream_failure_is_safe_and_cleans_temporary_file(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer payload" * 100
    manifest = _manifest(VERSION, package)
    broken = Reply(package[:16], content_length=len(package), abort=True)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), broken)

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    message = str(error.value)
    assert message
    assert "127.0.0.1" not in message
    _assert_no_package(tmp_path)


def test_offline_download_raises_safe_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    _use_server(monkeypatch, f"http://127.0.0.1:{port}")
    with pytest.raises(UpdateCheckError) as error:
        _download(tmp_path)

    message = str(error.value)
    assert message
    assert "127.0.0.1" not in message
    _assert_no_package(tmp_path)


def test_cached_verified_package_is_returned_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"already verified installer")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    _use_server(monkeypatch, f"http://127.0.0.1:{port}")

    assert _download(tmp_path) == target
    assert target.read_bytes() == b"already verified installer"


@pytest.mark.parametrize(
    "url",
    [
        f"https://github.com/thegrayfoxxx/shtrih-print-sync/releases/download/v1.2.3/{SETUP_NAME}",
        "https://github.com/thegrayfoxxx/shtrih-print-sync/releases/download/v9.9.9/update-manifest.json",
    ],
)
def test_initial_url_accepts_only_canonical_github_release_urls(url: str) -> None:
    update_package._validate_initial_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://release-assets.githubusercontent.com/github-production-release-asset/1?a=b",
        "https://objects.githubusercontent.com/release-asset",
        "https://github-releases.githubusercontent.com/release-asset",
    ],
)
def test_redirect_url_accepts_official_github_asset_hosts(url: str) -> None:
    update_package._validate_redirect_url(url)


@pytest.mark.parametrize(
    "validate",
    [
        update_package._validate_initial_url,
        update_package._validate_redirect_url,
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/thegrayfoxxx/shtrih-print-sync/releases/download/v1.2.3/file",
        "https://evil.example/releases/download/v1.2.3/file",
        "https://github.com.evil.example/releases/download/v1.2.3/file",
        "https://user@github.com/releases/download/v1.2.3/file",
        "https://github.com@evil.example/releases/download/v1.2.3/file",
        "https://github.com:444/releases/download/v1.2.3/file",
        "https://github.com:bad/releases/download/v1.2.3/file",
        "https://github.com/releases/download/v1.2.3/file#fragment",
        "https:///releases/download/v1.2.3/file",
    ],
)
def test_download_url_rejects_insecure_or_untrusted_urls(
    validate: Callable[[str], None], url: str
) -> None:
    with pytest.raises(UpdateCheckError):
        validate(url)


def test_initial_url_rejects_wrong_github_path() -> None:
    with pytest.raises(UpdateCheckError):
        update_package._validate_initial_url(
            "https://github.com/other/repo/releases/download/v1.2.3/file"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/thegrayfoxxx/shtrih-print-sync/releases/download/v1.2.3/file",
        "https://github.com/releases/download/v1.2.3/file",
    ],
)
def test_redirect_url_rejects_github_page_host(url: str) -> None:
    with pytest.raises(UpdateCheckError):
        update_package._validate_redirect_url(url)


def test_invalid_public_key_fails_safely(
    tmp_path: Path,
    signing_key: ed25519.Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = b"installer"
    manifest = _manifest(VERSION, package)
    routes = _routes(VERSION, manifest, signing_key.sign(manifest), Reply(package))
    monkeypatch.setattr(update_package, "PUBLIC_KEY", b"short")

    with _serve(routes) as (base, _):
        _use_server(monkeypatch, base)
        with pytest.raises(UpdateCheckError) as error:
            _download(tmp_path)

    assert "Не удалось проверить подпись" in str(error.value)
    _assert_no_package(tmp_path)
