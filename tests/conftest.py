"""Credential-free offline gate: actual transports and sockets fail closed."""
import ipaddress
import json
import os
import secrets
import shutil
import socket
import tempfile
import traceback
from pathlib import Path
from weakref import WeakSet

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

_WINDOWS_TEMP = os.getenv("TEMP") if os.name == "nt" else None
_ROOT = tempfile.TemporaryDirectory(
    prefix="t", dir=Path(_WINDOWS_TEMP).resolve() if _WINDOWS_TEMP else None, ignore_cleanup_errors=True,
)
# A shared pytest-of-user directory can belong to another Windows login/session.
os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", _ROOT.name)
os.environ.update(GPU_REAL_ENABLED="0", GPU_STORAGE="local", DATABASE_URL="sqlite:///:memory:",
                  DATA_DIR=_ROOT.name, ENVIRONMENT="offline-test", GOOGLE_APPLICATION_CREDENTIALS="")
COUNTS = dict(real_runtime_create_count=0, real_runtime_delete_count=0,
              real_mcp_call_count=0, real_colab_oauth_call_count=0)
ATTEMPTS = []


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if os.name != "nt" or config.option.basetemp:
        return
    # Give pytest its own short directory alongside DATA_DIR to avoid MAX_PATH.
    temp_root = Path(_ROOT.name).parent
    while True:
        basetemp = temp_root / f"p{secrets.token_urlsafe(4)}"
        try:
            basetemp.mkdir(mode=0o700)
        except FileExistsError:
            continue
        break

    engines = WeakSet()

    def remember_engine(connection):
        engine = connection.engine
        database = engine.url.database
        if engine.dialect.name == "sqlite" and database and Path(database).is_relative_to(basetemp):
            engines.add(engine)

    def cleanup():
        event.remove(Engine, "engine_connect", remember_engine)
        # Pooled SQLite connections can still hold Windows files open after fixture teardown.
        for engine in list(engines):
            engine.dispose()
        shutil.rmtree(basetemp, ignore_errors=True)

    event.listen(Engine, "engine_connect", remember_engine)
    config.option.basetemp = str(basetemp)
    config.add_cleanup(cleanup)


def deny(*args, **kwargs):
    request = next((arg for arg in args if isinstance(arg, httpx.Request)), None)
    if request is not None:
        url = str(request.url)
        if "colaboratory.googleapis.com" in url and "/mcp" in url:
            COUNTS["real_mcp_call_count"] += 1
        elif "colaboratory.googleapis.com" in url and request.method == "DELETE":
            COUNTS["real_runtime_delete_count"] += 1
        elif "colaboratory.googleapis.com" in url and request.method == "POST":
            COUNTS["real_runtime_create_count"] += 1
        elif any(host in url for host in ("oauth2.googleapis.com", "accounts.google.com")):
            COUNTS["real_colab_oauth_call_count"] += 1
    ATTEMPTS.append({"stack": traceback.format_stack(limit=12)})
    raise AssertionError("Offline test forbids real outbound network: " + "".join(ATTEMPTS[-1]["stack"]))


def require_loopback(address):
    if isinstance(address, tuple) and address:
        try:
            if address[0] == "localhost" or ipaddress.ip_address(address[0]).is_loopback:
                return
        except ValueError:
            pass
    deny(address)


def loopback_only(connect):
    def guarded(sock, address):
        require_loopback(address)
        return connect(sock, address)
    return guarded


@pytest.fixture(autouse=True)
def offline_gate(monkeypatch, tmp_path):
    from app.config import settings
    monkeypatch.setenv("GPU_REAL_ENABLED", "0")
    monkeypatch.setenv("GPU_STORAGE", "local")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    create_connection = socket.create_connection

    def local_connection(address, *args, **kwargs):
        require_loopback(address)
        return create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", local_connection)
    monkeypatch.setattr(socket.socket, "connect", loopback_only(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", loopback_only(socket.socket.connect_ex))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    start = len(ATTEMPTS)
    yield
    assert len(ATTEMPTS) == start, "Real network was attempted (even if caught by application)"
    assert all(count == 0 for count in COUNTS.values())


def pytest_sessionfinish(session, exitstatus):
    audit = os.getenv("STUDIO_OFFLINE_AUDIT", "").strip()
    if not audit or audit == "0":
        return
    target = Path("docs/offline-evidence/network-audit.json" if audit == "1" else audit)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({**COUNTS, "blocked_attempts": ATTEMPTS,
                                  "test_exit_status": int(exitstatus)}, indent=2))
