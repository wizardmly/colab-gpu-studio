"""Offline Drive media contract. Stream large bodies directly into an ASGI sink."""

import asyncio
import base64
import hashlib
import io
import logging
import os
import tracemalloc
from contextlib import contextmanager, nullcontext
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from app import asset_delivery, atelier_routes, main, review_routes, storage
from app.common import APIError
from app.config import settings
from app.db import Store
from app.gpu import drive, inputs
from app.gpu.google import GoogleService
from app.gpu.repository import Repository
from app.integrations.atelier import AtelierConnector
from app.security import encrypt_secret
from app.users import UserService
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image
from starlette.requests import Request

MB = 1024**2
CHUNK = 65536
VIDEO = bytes(range(256)) * 16
SECRET = "private-body-with-token"


def _asset(repo, data=VIDEO, owner="owner", *, image=False, size=None, **changes):
    size = size or len(data)
    sha = hashlib.sha256(data).hexdigest()
    return repo.store.create("assets", owner, {
        "filename": "作品.png" if image else "作品.mp4", "mime": "image/png" if image else "video/mp4",
        "size": size, "sha256": sha, "storage_key": "artifacts/test.data", "source_job_id": "generated",
        "drive_binding_version": 1, "drive_file_id": "private-id", "drive_account_id": "disk",
        "drive_credential_owner_id": "owner", "local_state": "evicted", "drive_verified": True,
        "cloud_record": {"id": "private-id", "verified": True, "sha256": sha, "size": size}, **changes,
    }, project_id="project")


def _url(asset, route="download"):
    return f"/api/assets/{asset['id']}/{route}"


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setenv("STUDIO_OFFLINE_TEST", "1")
    monkeypatch.setattr(settings, "encryption_key", Fernet.generate_key().decode())
    repo = Repository(Store("sqlite://"))
    user = {"id": "owner", "role": "admin"}
    repo.create("accounts", "owner", {}, record_id="disk")
    repo.create("credentials", "owner", {
        "purpose": "drive", "account_id": "disk", "encrypted_refresh_token": encrypt_secret("refresh"),
        "encrypted_access_token": encrypt_secret("original-token"), "expires_at": 9999999999,
        "client_id": "test", "encrypted_client_secret": encrypt_secret("client-secret"),
    }, record_id="auth")
    monkeypatch.setitem(main.app.dependency_overrides, main.get_store, lambda: repo.store)
    monkeypatch.setitem(main.app.dependency_overrides, main.current_user, lambda: dict(user))
    with_store = SimpleNamespace(repo=repo, user=user, client=TestClient(main.app), asset=_asset(repo))
    try:
        yield with_store
    finally:
        with_store.client.close()
        repo.store.engine.dispose()


class VideoStream(httpx.AsyncByteStream):
    def __init__(self, size, *, fail=False):
        self.size, self.fail, self.closed, self.sent = size, fail, False, 0

    async def __aiter__(self):
        while self.sent < self.size:
            if self.fail:
                raise httpx.ReadTimeout(SECRET)
            chunk = b"x" * min(CHUNK, self.size - self.sent)
            self.sent += len(chunk)
            yield chunk

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed = True


class FakeDrive(httpx.AsyncBaseTransport):
    def __init__(self):
        self.requests, self.statuses, self.closed = [], [], 0
        self.stream = None
        self.body = SECRET.encode()

    async def handle_async_request(self, request):
        assert request.method == "GET"
        assert str(request.url) == "https://www.googleapis.com/drive/v3/files/private-id?alt=media"
        assert request.headers["authorization"] in {"Bearer original-token", "Bearer replacement"}
        assert request.headers["accept-encoding"] == "identity"
        self.requests.append(request)
        if self.statuses:
            status = self.statuses.pop(0)
            if isinstance(status, Exception):
                raise status
            if isinstance(status, httpx.Response):
                return status
            return httpx.Response(status, content=self.body, headers={"Location": "https://bad.invalid/leak"})
        if self.stream:
            return httpx.Response(200, stream=self.stream)
        if value := request.headers.get("range"):
            start, end = map(int, value.removeprefix("bytes=").split("-"))
            return httpx.Response(206, content=VIDEO[start:end+1], headers={
                "Content-Range": f"bytes {start}-{end}/{len(VIDEO)}",
            })
        return httpx.Response(200, content=VIDEO)

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed += 1


@pytest.fixture
def remote(monkeypatch):
    fake = FakeDrive()
    monkeypatch.setattr(drive, "open_drive_media", partial(drive.open_drive_media, async_transport=fake))
    monkeypatch.setattr(drive, "_BACKOFF", (0, 0))
    return fake


@pytest.mark.parametrize("route,requested,start,end", [
    ("download", None, None, None), ("preview", "bytes=0-1023", 0, 1023),
    ("content", "bytes=1024-", 1024, 4095), ("download", "bytes=-512", 3584, 4095),
    ("preview", "bytes=1-99999", 1, 4095), ("content", "bytes=-99999", 0, 4095),
    ("download", "bytes=0-1,5-9", None, None),
])
def test_drive_get_and_ranges(site, remote, route, requested, start, end):
    headers = {"Accept-Encoding": "gzip"}
    if requested:
        headers["Range"] = requested
    response = site.client.get(_url(site.asset, route), headers=headers)
    assert response.status_code == (200 if start is None else 206)
    assert response.content == (VIDEO if start is None else VIDEO[start:end+1])
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-length"] == str(len(response.content))
    assert response.headers["etag"] == f'"{site.asset["sha256"]}"'
    assert response.headers["x-asset-source"] == "drive"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "private, no-cache"
    assert "filename*=utf-8''" in response.headers["content-disposition"]
    assert "content-encoding" not in response.headers
    assert len(remote.requests) == remote.closed == 1
    if start is not None:
        assert remote.requests[0].headers["range"] == f"bytes={start}-{end}"
        assert response.headers["content-range"] == f"bytes {start}-{end}/4096"
    else:
        assert "range" not in remote.requests[0].headers and "content-range" not in response.headers
    assert not storage.asset_path(site.asset).exists()


def test_no_media_requests_for_head_invalid_ranges_and_conditional_get(site, remote, monkeypatch):
    for route in ("download", "preview", "content"):
        r = site.client.head(_url(site.asset, route))
        assert r.status_code == 200 and not r.content
        assert r.headers["content-length"] == "4096" and r.headers["content-type"] == "video/mp4"
        assert r.headers["accept-ranges"] == "bytes" and r.headers["x-asset-source"] == "drive"
        assert r.headers["etag"] == f'"{site.asset["sha256"]}"'
    for value in ("bytes=4096-", "bytes=-0", "bytes=8-1", "bytes=-", "bytes=" + "9"*5000 + "-"):
        r = site.client.get(_url(site.asset), headers={"Range": value})
        assert r.status_code == 416 and r.headers["content-range"] == "bytes */4096"
        assert not r.content
    site.repo.store.update("assets", site.asset["id"], {"local_state": "cached"}, "owner")
    monkeypatch.setattr(asset_delivery, "asset_path", lambda *_: pytest.fail("disk access"))
    monkeypatch.setattr(asset_delivery, "resolve_asset_drive_binding", lambda *_: pytest.fail("binding lookup"))
    for tag in ("*", f'"other", W/"{site.asset["sha256"]}"'):
        r = site.client.get(_url(site.asset), headers={"If-None-Match": tag})
        assert r.status_code == 304 and not r.content
    assert not remote.requests


def test_local_file_is_pinned_before_headers_and_open_race_rereads_owner(site, remote, monkeypatch):
    asset = site.asset
    st = site.repo.store
    st.update("assets", asset["id"], {"local_state": "cached"}, "owner")
    path = storage.asset_path(asset)
    path.parent.mkdir(parents=True)
    path.write_bytes(VIDEO)
    os.utime(path, (100, 100))
    r = site.client.get(_url(asset), headers={"Range": "bytes=1-3000", "Accept-Encoding": "gzip"})
    assert r.status_code == 206 and r.content == VIDEO[1:3001]
    assert "content-encoding" not in r.headers and r.headers["x-asset-source"] == "local"
    assert path.stat().st_mtime > 100 and not remote.requests
    assert site.client.head(_url(asset)).headers["content-length"] == str(len(VIDEO))
    old_open = asset_delivery.anyio.open_file

    async def race(*args, **kwargs):
        st.update("assets", asset["id"], {"local_state": "evicted", "drive_file_id": "private-id"}, "owner")
        path.unlink()
        return await old_open(*args, **kwargs)

    st.update("assets", asset["id"], {"drive_file_id": "stale"}, "owner")
    monkeypatch.setattr(asset_delivery.anyio, "open_file", race)
    r = site.client.get(_url(asset))
    assert r.status_code == 200 and r.content == VIDEO and r.headers["x-asset-source"] == "drive"


@pytest.mark.asyncio
@pytest.mark.parametrize("method,requested,status", [
    ("GET", None, 200), ("GET", "bytes=17-100000", 206),
    ("HEAD", None, 200), ("HEAD", "bytes=17-100000", 206), ("GET", "bytes=999999-", 416),
])
async def test_local_descriptor_survives_unlink_after_headers(site, remote, monkeypatch, method, requested, status):
    data = VIDEO * 33
    asset = _asset(site.repo, data, local_state="cached")
    path = storage.asset_path(asset)
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    if os.name == "nt":
        # Windows denies unlink of an open file. Model the pinned inode with a private copy.
        pinned = path.with_suffix(".pinned")
        pinned.write_bytes(data)
        original_open = asset_delivery.anyio.open_file

        async def open_once(name, mode):
            assert name == path and path.exists()
            return await original_open(pinned, mode)

        monkeypatch.setattr(asset_delivery.anyio, "open_file", open_once)
    scope = {**_scope(asset), "method": method, "extensions": {"http.response.pathsend": {}}}
    if requested:
        scope["headers"].append((b"range", requested.encode()))
    response = asset_delivery.deliver_asset(site.repo.store, asset, Request(scope))
    expected = data[17:100001] if status == 206 else b"" if status == 416 else data
    chunks = []

    async def send(message):
        if message["type"] == "http.response.start":
            assert not response._pinned.closed
            path.unlink()
            assert message["status"] == status
            headers = httpx.Headers(message["headers"])
            assert headers["content-length"] == str(len(expected))
            assert headers["etag"] == f'"{asset["sha256"]}"'
            assert headers["cache-control"] == "private, no-cache" and headers["vary"] == "Cookie, Authorization"
            assert headers["x-asset-source"] == "local" and headers["x-accel-buffering"] == "no"
            assert headers["accept-ranges"] == "bytes" and "filename*=utf-8''" in headers["content-disposition"]
            if status == 206:
                assert headers["content-range"] == f"bytes 17-100000/{len(data)}"
            elif status == 416:
                assert headers["content-range"] == f"bytes */{len(data)}"
        else:
            assert message["type"] == "http.response.body" and not path.exists()
            assert len(message["body"]) <= CHUNK
            chunks.append(message["body"])

    await response(scope, None, send)
    assert b"".join(chunks) == (b"" if method == "HEAD" else expected)
    assert response._pinned.closed and not remote.requests


@pytest.mark.asyncio
async def test_local_cancellation_closes_pinned_file(site):
    asset = _asset(site.repo, local_state="cached")
    path = storage.asset_path(asset)
    path.parent.mkdir(parents=True)
    path.write_bytes(VIDEO)
    scope = _scope(asset)
    response = asset_delivery.deliver_asset(site.repo.store, asset, Request(scope))

    async def cancel(message):
        if message["type"] == "http.response.body":
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await response(scope, None, cancel)
    assert response._pinned.closed


def _assert_error(response, status, code, retryable=False):
    assert response.status_code == status
    payload = response.json()
    assert payload == {
        "data": None, "request_id": response.headers["x-request-id"],
        "error": {"code": code, "message": payload["message"], "retryable": retryable},
        "code": code, "message": payload["message"],
    }
    for private in (SECRET, "private-id", "original-token", "bad.invalid", "googleapis.com"):
        assert private not in response.text


@pytest.mark.parametrize("upstream,expected,code,attempts,retry", [
    (403, 403, "DRIVE_ACCESS_DENIED", 1, False), (404, 404, "DRIVE_ASSET_NOT_FOUND", 1, False),
    (410, 404, "DRIVE_ASSET_NOT_FOUND", 1, False), (429, 503, "DRIVE_RATE_LIMITED", 3, True),
    (302, 502, "DRIVE_UPSTREAM_UNAVAILABLE", 1, True), (500, 502, "DRIVE_UPSTREAM_UNAVAILABLE", 1, True),
    (502, 502, "DRIVE_UPSTREAM_UNAVAILABLE", 3, True), (503, 502, "DRIVE_UPSTREAM_UNAVAILABLE", 3, True),
    (504, 504, "DRIVE_UPSTREAM_UNAVAILABLE", 3, True),
    (httpx.ConnectTimeout(SECRET), 504, "DRIVE_UPSTREAM_UNAVAILABLE", 1, True),
    (httpx.ReadError(SECRET), 502, "DRIVE_UPSTREAM_UNAVAILABLE", 1, True),
])
def test_redacted_upstream_failures(site, remote, caplog, upstream, expected, code, attempts, retry):
    remote.statuses = [upstream] * attempts
    caplog.set_level(logging.INFO)
    response = site.client.get(_url(site.asset), headers={"Range": "bytes=0-0"})
    _assert_error(response, expected, code, retry)
    assert remote.closed == 1 and len(remote.requests) == attempts
    assert all(s not in caplog.text for s in (SECRET, "private-id", "original-token", "bad.invalid"))


def test_rate_limit_403_and_first_body_timeout(site, remote):
    remote.statuses = [403]
    remote.body = b'{"error":{"errors":[{"reason":"userRateLimitExceeded"}]}}'
    _assert_error(site.client.get(_url(site.asset)), 503, "DRIVE_RATE_LIMITED", True)
    remote.stream = VideoStream(4096, fail=True)
    _assert_error(site.client.get(_url(site.asset)), 504, "DRIVE_UPSTREAM_UNAVAILABLE", True)
    assert remote.stream.closed and remote.closed == 2


def test_retry_success_and_if_range_mismatch(site, remote):
    remote.statuses = [503, 429]
    headers = {"Range": "bytes=1-10", "If-Range": '"other"'}
    response = site.client.get(_url(site.asset), headers=headers)
    assert response.status_code == 200 and response.content == VIDEO
    assert len(remote.requests) == 3 and all("range" not in req.headers for req in remote.requests)


@pytest.mark.parametrize("status,headers", [
    (206, {"Content-Range": "bytes 1-1024/4096"}),
    (206, {"Content-Range": "bytes 0-1023/4096", "Content-Length": "4096"}),
    (200, {"Content-Encoding": "gzip"}),
    (200, {}),
])
def test_bad_upstream_metadata_or_short_first_chunk_is_rejected(site, remote, status, headers):
    remote.stream = VideoStream(5)
    remote.statuses = [httpx.Response(status, headers=headers, stream=remote.stream)]
    r = site.client.get(_url(site.asset), headers={"Range": "bytes=0-1023"})
    _assert_error(r, 502, "DRIVE_UPSTREAM_UNAVAILABLE", True)
    assert remote.stream.closed and remote.closed == 1


@pytest.mark.parametrize("statuses,oauth_ok", [([401], True), ([401, 401], True), ([401], False)])
def test_rejected_unexpired_token_forces_one_refresh(site, remote, monkeypatch, statuses, oauth_ok):
    calls = []

    def refresh(request):
        assert request.url.host == "oauth2.googleapis.com"
        calls.append(request)
        if oauth_ok:
            return httpx.Response(200, json={"access_token": "replacement", "expires_in": 3600})
        return httpx.Response(400, text=SECRET)

    client = httpx.Client(transport=httpx.MockTransport(refresh))

    def oauth_client(service):
        service._client = client
        return client

    monkeypatch.setattr(GoogleService, "client", property(oauth_client))
    remote.statuses = list(statuses)
    response = site.client.get(_url(site.asset))
    if len(statuses) > 1 or not oauth_ok:
        _assert_error(response, 409, "DRIVE_AUTH_REQUIRED")
    else:
        assert response.content == VIDEO
    assert len(calls) == 1 and client.is_closed and remote.closed == 1
    assert len(remote.requests) == (2 if oauth_ok else 1)
    if oauth_ok:
        assert remote.requests[1].headers["authorization"] == "Bearer replacement"


def test_offline_guard_without_injection(site):
    _assert_error(site.client.get(_url(site.asset)), 503, "DRIVE_OFFLINE_BLOCKED")
    with pytest.raises(APIError) as exc, storage.open_asset_file(site.asset, site.repo):
        pytest.fail("offline file unexpectedly opened")
    assert exc.value.code == "DRIVE_OFFLINE_BLOCKED"


def test_injected_client_cannot_override_redirect_refusal(site, monkeypatch):
    fake = FakeDrive()
    fake.statuses = [302]
    client = httpx.AsyncClient(transport=fake, follow_redirects=True)
    monkeypatch.setattr(drive, "open_drive_media", partial(drive.open_drive_media, async_client_factory=lambda: client))
    _assert_error(site.client.get(_url(site.asset)), 502, "DRIVE_UPSTREAM_UNAVAILABLE", True)
    assert client.is_closed and len(fake.requests) == 1


@pytest.mark.parametrize("flag", ["removed", "disconnecting"])
def test_disconnected_missing_and_invalid_auth(site, remote, flag):
    repo = site.repo
    repo.update("accounts", "disk", {flag: True}, "owner")
    _assert_error(site.client.get(_url(site.asset)), 409, "DRIVE_ACCOUNT_DISCONNECTED")
    repo.update("accounts", "disk", {flag: False}, "owner")
    repo.update("credentials", "auth", {"scope": "openid"}, "owner")
    _assert_error(site.client.get(_url(site.asset)), 409, "DRIVE_AUTH_REQUIRED")
    assert site.client.head(_url(site.asset)).status_code == 409
    repo.store.update("assets", site.asset["id"], {"cloud_record": {}, "local_state": "cached"}, "owner")
    _assert_error(site.client.get(_url(site.asset)), 404, "ASSET_FILE_MISSING")
    assert not remote.requests


def test_shared_identity_is_only_for_registered_owners_historical_file(site, remote):
    member = _asset(site.repo, owner="member")
    site.user.update(id="other", role="user")
    for route in ("download", "preview", "content"):
        _assert_error(site.client.get(_url(member, route), headers={"If-None-Match": "*"}), 404, "NOT_FOUND")
    site.user.update(id="member")
    _assert_error(site.client.get(_url(member)), 404, "ASSET_FILE_MISSING")
    assert not remote.requests
    site.repo.store.create("users", "member", {"compute_policy": {"account_access": "none"}}, record_id="member")
    response = site.client.get(_url(member) + "?drive_file_id=forged&drive_account_id=forged")
    assert response.content == VIDEO and len(remote.requests) == 1


def _scope(asset, version="2.4"):
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": version}, "http_version": "1.1",
        "method": "GET", "path": _url(asset), "scheme": "http", "query_string": b"",
        "headers": [(b"accept-encoding", b"gzip")], "server": ("testserver", 80),
    }


@pytest.mark.asyncio
async def test_32_mib_real_asgi_stream_has_bounded_peak(site, remote):
    total = 32 * MB
    asset = _asset(site.repo, size=total)
    remote.stream = VideoStream(total)
    sent = 0

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        nonlocal sent
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert dict(message["headers"])[b"content-length"] == str(total).encode()
        elif chunk := message.get("body"):
            assert len(chunk) == CHUNK
            sent += len(chunk)
            assert remote.stream.sent - sent <= 2 * CHUNK

    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        await main.app(_scope(asset), receive, send)
        peak = tracemalloc.get_traced_memory()[1] - baseline
    finally:
        tracemalloc.stop()
    print(f"32 MiB ASGI stream, peak increase {peak:,} bytes")
    assert sent == total and peak < 4 * MB
    assert remote.stream.closed and remote.closed == 1
    assert not storage.asset_path(asset).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["headers", "body"])
async def test_disconnect_closes_upstream_and_returns_permit(site, remote, monkeypatch, when):
    monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 1)
    asset = _asset(site.repo, size=8 * MB)
    remote.stream = VideoStream(asset["size"])
    scope = _scope(asset, "2.3")
    disconnected = asyncio.Event()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        assert asset_delivery._active_streams == 1
        if when == "headers" or message["type"] == "http.response.body":
            disconnected.set()
            await asyncio.Event().wait()

    response = asset_delivery.deliver_asset(site.repo.store, asset, Request(scope))
    await asyncio.wait_for(response(scope, receive, send), timeout=3)
    assert remote.stream.closed and remote.closed == 1 and remote.stream.sent == CHUNK
    assert asset_delivery._active_streams == 0


@pytest.mark.asyncio
async def test_concurrency_budget_is_shared_across_event_loops(site, remote, monkeypatch):
    monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 1)
    monkeypatch.setattr(asset_delivery, "_STREAM_TIMEOUT", 0.025)
    async with asset_delivery._stream_slot():
        monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 2)
        async with asset_delivery._stream_slot():
            assert asset_delivery._active_streams == 2
            monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 1)
        response = await asyncio.to_thread(site.client.get, _url(site.asset))
        _assert_error(response, 503, "DRIVE_STREAM_BUSY", True)
        assert not remote.requests
    assert (await asyncio.to_thread(site.client.get, _url(site.asset))).content == VIDEO
    assert asset_delivery._active_streams == 0


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (600, 300), "blue").save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def sync_remote(monkeypatch):
    fake = SimpleNamespace(data=_png(), status=200, requests=[], closed=0, locked=set(), files=[])
    temporary_file = storage.tempfile.TemporaryFile

    def scratch(*, dir):
        assert dir == settings.data_dir
        source = temporary_file(dir=dir)
        fake.files.append(source)
        return source

    monkeypatch.setattr(storage, "tempfile", SimpleNamespace(TemporaryFile=scratch))

    class Transport(httpx.BaseTransport):
        def handle_request(self, request):
            assert not fake.locked
            assert not fake.files[-1].closed and not list(settings.data_dir.glob("*.tmp"))
            assert request.url.host == "www.googleapis.com" and request.url.params["alt"] == "media"
            assert request.headers["authorization"] == "Bearer original-token"
            fake.requests.append(request)
            if isinstance(fake.status, Exception):
                raise fake.status
            return httpx.Response(fake.status, content=fake.data, headers={"Location": "https://bad.invalid"})

        def close(self):
            fake.closed += 1

    monkeypatch.setattr(drive, "download_verified", partial(drive.download_verified, transport=Transport()))
    yield fake
    assert all(source.closed for source in fake.files)
    assert not list(settings.data_dir.glob("*.tmp"))


def _resolve(repo, asset):
    return inputs.resolve_input_images(
        lambda aid: repo.store.get("assets", aid, "owner"), "project",
        {"parameters": {"photo": {"type": "image", "max_edge": 128}}}, {"photo": asset["id"]}, repo,
    )


@pytest.mark.parametrize("state", ["cached", "evicted"])
def test_changed_reference_is_rejected_before_download_or_tempfile(site, sync_remote, state):
    asset = _asset(site.repo, sync_remote.data, image=True, local_state=state)
    snapshot = {"input_files": [{"asset_id": asset["id"], "asset_sha256": "0" * 64, "compacted": True}]}
    with pytest.raises(APIError) as exc:
        inputs.restore_input_files(snapshot, "project", lambda _: asset, site.repo)
    assert (exc.value.code, exc.value.status) == ("INPUT_ASSET_CHANGED", 409)
    assert not sync_remote.requests and not sync_remote.files


def test_reference_reuse_and_compacted_b3_retry_outside_locks(site, sync_remote, monkeypatch):
    repo, st = site.repo, site.repo.store
    UserService(st).ensure_super_admin()
    st.create("projects", "owner", {"title": "test"}, record_id="project")
    asset = _asset(repo, sync_remote.data, image=True)

    @contextmanager
    def track(original, name, *a, **kw):
        with original(*a, **kw) as value:
            sync_remote.locked.add(name)
            try:
                yield value
            finally:
                sync_remote.locked.remove(name)

    monkeypatch.setattr(st, "admission_lock", partial(track, st.admission_lock, "admission"))
    monkeypatch.setattr(st.Session, "begin", partial(track, st.Session.begin, "write"))
    jpeg_encode = inputs._jpeg

    def encode_from_disk(source, max_edge):
        assert source is sync_remote.files[-1] and os.fstat(source.fileno()).st_size == len(sync_remote.data)
        return jpeg_encode(source, max_edge)

    monkeypatch.setattr(inputs, "_jpeg", encode_from_disk)
    bound, files = _resolve(repo, asset)
    assert sync_remote.files[0].closed
    assert bound == {"photo": "input_photo.jpg"} and files[0]["asset_sha256"] == asset["sha256"]
    with Image.open(io.BytesIO(base64.b64decode(files[0]["content_b64"]))) as jpeg:
        assert jpeg.format == "JPEG" and jpeg.size == (128, 64)
    job, _ = repo.create_job("owner", {"project_id": "project"}, "job", admitted={"snapshot": {"input_files": files}})
    jid = job["id"]
    repo.transition_job(jid, "owner", "failed", "failed", {}, 1)
    assert repo.get("jobs", jid, "owner")["snapshot"]["input_files"][0]["compacted"]
    sync_remote.status = 404
    url = f"/api/gpu/jobs/{jid}/attempts"
    response = site.client.post(url, headers={"Idempotency-Key": "retry"})
    _assert_error(response, 409, "INPUT_ASSET_DRIVE_UNAVAILABLE")
    assert repo.get("jobs", jid, "owner")["state"] == "failed"
    sync_remote.status = 200
    assert site.client.post(url, headers={"Idempotency-Key": "retry"}).status_code == 202
    retried = repo.get("jobs", jid, "owner")
    assert retried["state"] == "queued" and retried["snapshot"]["input_files"] == files
    assert len(sync_remote.requests) == sync_remote.closed == 3
    assert not storage.asset_path(asset).exists()


@pytest.mark.parametrize("failure", ["hash", "size", "limit", "auth", "removed", "redirect", "timeout", "missing"])
def test_reference_failures_never_encode_or_expose_unverified_content(site, sync_remote, failure):
    asset = _asset(site.repo, sync_remote.data, image=True, size=32 * MB + 1 if failure == "limit" else None)
    if failure == "hash":
        sync_remote.data = b"!" + sync_remote.data[1:]
    elif failure == "size":
        sync_remote.data += b"!"
    elif failure == "auth":
        site.repo.update("credentials", "auth", {"revoked": True}, "owner")
    elif failure == "removed":
        site.repo.update("accounts", "disk", {"removed": True}, "owner")
    elif failure == "redirect":
        sync_remote.status = 302
    elif failure == "timeout":
        sync_remote.status = httpx.ReadTimeout(SECRET)
    elif failure == "missing":
        site.repo.store.update("assets", asset["id"], {"cloud_record": {}}, "owner")
    with pytest.raises(APIError) as exc:
        _resolve(site.repo, asset)
    expected = ("INPUT_ASSET_MISSING", 404) if failure == "missing" else ("INPUT_ASSET_DRIVE_UNAVAILABLE", 409)
    assert (exc.value.code, exc.value.status) == expected and SECRET not in exc.value.message
    assert len(sync_remote.requests) == sync_remote.closed == int(failure in {"hash", "size", "redirect", "timeout"})


def test_thumbnail_rebuild_and_temp_cleanup(site, sync_remote, tmp_path):
    asset = _asset(site.repo, sync_remote.data, image=True)
    url = _url(asset, "thumbnail")
    r = site.client.get(url, headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and "content-encoding" not in r.headers
    with Image.open(io.BytesIO(r.content)) as thumbnail:
        assert thumbnail.format == "WEBP" and thumbnail.size == (480, 240)
    assert site.client.get(url).content == r.content and sync_remote.closed == 1
    thumb = storage.thumbnail_path(asset)
    thumb.unlink()
    sync_remote.data = b"!" + sync_remote.data[1:]
    _assert_error(site.client.get(url), 502, "DRIVE_UPSTREAM_UNAVAILABLE", True)
    assert not thumb.exists() and not list(tmp_path.rglob("*.tmp"))
    oversized = _asset(site.repo, size=50 * MB + 1, image=True)
    _assert_error(site.client.get(_url(oversized, "thumbnail")), 413, "ASSET_TOO_LARGE")
    assert sync_remote.closed == 2 and not list(tmp_path.rglob("*.tmp"))


@pytest.mark.parametrize("tamper", [False, True])
def test_atelier_streaming_file_and_verified_readback(site, sync_remote, tmp_path, monkeypatch, tamper):
    repo, asset = site.repo, site.asset
    sync_remote.data = VIDEO
    job = repo.create("jobs", "owner", {"state": "completed", "output_asset_ids": [asset["id"]]}, "project")
    sent = []

    def handler(request):
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=[{"id": "project"}])
        if request.url.path == "/api/projects/project/assets":
            return httpx.Response(200, json=[])
        if request.url.path == "/api/assets/upload":
            assert VIDEO in request.content and not list(tmp_path.rglob("*.tmp"))
            assert not sync_remote.files[0].closed
            sent.append(True)
            return httpx.Response(200, json={"id": "remote", "size": len(VIDEO), "sha256": asset["sha256"]})
        assert request.url.path == "/api/assets/remote/download"
        return httpx.Response(200, content=VIDEO)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        connector = AtelierConnector("https://atelier.tizenty.xyz", "user", "password", client)
        connector._logged_in, connector._csrf_token = True, "test"
        monkeypatch.setattr(atelier_routes, "connection", lambda *_: nullcontext((connector, {})))
        if tamper:
            sync_remote.data = b"!" + VIDEO[1:]
            with pytest.raises(APIError, match="DRIVE_UPSTREAM_UNAVAILABLE"):
                atelier_routes.export_job(repo.store, "owner", job["id"], "project")
            assert not sent
        else:
            result = atelier_routes.export_job(repo.store, "owner", job["id"], "project")
            assert sent == [True] and result["receipts"][0]["remote_asset_id"] == "remote"
    assert sync_remote.closed == 1 and sync_remote.files[0].closed and not list(tmp_path.rglob("*.tmp"))


def test_smoke_acceptance_hashes_the_whole_output_in_64_kib_reads(site, monkeypatch):
    from tests.test_review_admission import request, valid_model, valid_workflow

    repo = site.repo
    model = valid_model(repo)
    repo.update("models", model["id"], {"review_approved": True, "license_accepted": True}, "owner")
    workflow = valid_workflow(repo)
    wid = workflow["id"]
    repo.update("workflows", wid, {"review_approved": True}, "owner")
    data = VIDEO * 64 + b"last chunk"
    asset = _asset(repo, data, local_state="cached")
    job = repo.create("jobs", "owner", {
        "state": "completed", "provider": "colab", "target_workflow_id": wid,
        "workflow_key": workflow["workflow_key"], "workflow_version": workflow["workflow_version"],
        "target_model_id": model["model_id"], "output_asset_ids": [asset["id"]],
        "requested_spec": {"key": {"variant": "GPU", "accelerator": "T4", "shape": "STANDARD"}},
        "gpu_diagnostics": {"device_name": "Tesla T4", "cuda_available": True},
        "smoke_compatibility_signature": review_routes._smoke_compatibility_signature(wid, workflow, model["revision"]),
        "snapshot": {"workflow_smoke": True},
    })
    repo.create("leases", "owner", {"owner_job_id": job["id"], "state": "deleted"})
    reads = []

    class Reader(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            return super().read(size)

    monkeypatch.setattr(review_routes, "open_asset_file", lambda *_: Reader(data))
    body = {"job_id": job["id"], "confirmed": True}
    result = review_routes.accept_smoke(wid, body, request(), site.user, repo.store)
    assert result.status_code == 200 and repo.get("jobs", job["id"])["smoke_accepted"]
    assert reads == [CHUNK] * 6
