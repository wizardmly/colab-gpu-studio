"""Offline capability boundary and public Drive budget integration tests."""

import asyncio
import gc
import hashlib
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from app import asset_delivery, main, share_guard, share_media, share_routes
from app.config import Settings, settings
from app.db import AssetShareRow, Store, utcnow
from app.gpu import cache_gc, drive
from app.gpu.repository import Repository
from app.security import decrypt_secret, sign_session
from app.storage import asset_path, save_asset
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event, select
from sqlalchemy.orm.attributes import set_committed_value
from starlette.requests import Request

AUDIO = b"ID3" + bytes(range(256)) * 600
VIDEO = b"1234ftyp" + b"x" * 4096
PROMPT = "only by permission"


@pytest.fixture
def site(monkeypatch, tmp_path):
    store = Store("sqlite://")
    for uid in ("alice", "bob"):
        store.create("users", uid, {"enabled": True, "username": "hidden-name"}, record_id=uid)
    repo = Repository(store)
    job = repo.create(
        "jobs",
        "alice",
        {
            "state": "completed",
            "workflow_key": "ace-music-v1-flash",
            "snapshot": {"resolved_params": {"caption": PROMPT, "lyrics": "[Verse]\n秋日", "seed": 45678}},
        },
    )
    monkeypatch.setattr(main.app.state, "store", store, raising=False)
    monkeypatch.setattr(main.app.state, "web_root", tmp_path, raising=False)
    (tmp_path / "index.html").write_text("<title>Studio</title><main></main>", encoding="utf-8")
    monkeypatch.setattr(settings, "encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "session_secret", "offline-test-session")
    monkeypatch.setattr(share_guard, "guard", share_guard.PublicGuard())
    with TestClient(main.app) as client:
        asset = save_asset(
            store,
            "alice",
            "private-project",
            AUDIO,
            "清晨.mp3",
            job["id"],
            {
                "sample_rate": 48000,
                "duration_seconds": 33.4,
                "drive_account_id": "hidden-drive",
            },
        )
        yield SimpleNamespace(st=store, client=client, repo=repo, asset=asset, job=job)
    store.engine.dispose()


def auth(uid="alice"):
    return {"Authorization": "Bearer " + sign_session({"uid": uid, "tv": 1, "exp": 9999999999})}


def manage(asset):
    return f"/api/assets/{asset['id']}/share"


def save(site, asset=None, **config):
    response = site.client.post(manage(asset or site.asset), headers=auth(), json=config)
    assert response.status_code == 200, response.status_code
    return response.json()["data"]


def public(link):
    return link["url"].replace("/s/", "/api/public/shares/")


def gone(site, url, headers=None):
    for path in (url, url + "/media"):
        response = site.client.get(path, headers=headers)
        assert response.status_code == 404
        assert response.json()["error"] == {
            "code": "SHARE_NOT_FOUND",
            "message": "分享链接不存在或已失效",
            "retryable": False,
        }
        assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("ttl,days", [("24h", 1), ("7d", 7), ("30d", 30), ("never", None)])
def test_expiry_and_encrypted_identity(site, ttl, days, caplog):
    caplog.set_level(logging.INFO)
    link = save(site, ttl=ttl)
    token = link["url"].split("/")[-1]
    if days:
        assert datetime.fromisoformat(link["expires_at"]) - datetime.fromisoformat(
            link["created_at"]
        ) == timedelta(days=days)
    else:
        assert link["expires_at"] is None
    url = public(link)
    assert site.client.get(url).is_success
    assert site.client.get(link["url"]).is_success
    assert token not in caplog.text
    with site.st.Session.begin() as session:
        row = session.get(AssetShareRow, hashlib.sha256(token.encode()).hexdigest())
        assert token not in row.encrypted_token and decrypt_secret(row.encrypted_token) == token
        row.expires_at = utcnow() - timedelta(seconds=1)
    gone(site, url)
    assert site.client.get(manage(site.asset), headers=auth()).json()["data"] == {
        "active": False,
        "share": None,
    }
    assert site.client.get("/api/shares", headers=auth()).json()["data"] == []
    assert public(save(site)) != url
    gone(site, url)


def test_lifecycle_privacy_and_download(site):
    c = site.client
    link = save(site)
    url = public(link)
    assert link["ttl"] == "7d"
    assert c.get(manage(site.asset), headers=auth()).json()["data"]["share"] == link
    assert c.get("/api/shares", headers=auth()).json()["data"] == [
        {k: v for k, v in link.items() if k != "url"}
    ]
    response = c.get(url)
    data = response.json()["data"]
    assert data == {
        "title": "清晨.mp3",
        "media_type": "audio",
        "mime": "audio/mpeg",
        "size": len(AUDIO),
        "width": None,
        "height": None,
        "duration_seconds": 33.4,
        "sample_rate": 48000,
        "allow_download": False,
        "show_prompt": False,
        "lyrics": "[Verse]\n秋日",
        "credit": "Powered by ACE Music",
        "created_at": link["created_at"],
        "expires_at": link["expires_at"],
        "media_url": url + "/media",
    }
    media = data["media_url"]
    partial_response = c.get(media, headers={"Range": "bytes=1-5000", "Accept-Encoding": "gzip"})
    for r in (response, partial_response, c.get(link["url"])):
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-robots-tag"] == "noindex, nofollow, noarchive"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-content-type-options"] == "nosniff"
    assert partial_response.status_code == 206 and partial_response.content == AUDIO[1:5001]
    assert "content-encoding" not in partial_response.headers
    assert partial_response.headers["content-disposition"] == "inline"
    assert partial_response.headers["accept-ranges"] == "bytes"
    assert partial_response.headers["cache-control"] == "private, no-cache"
    validator = {"If-None-Match": partial_response.headers["etag"]}
    assert c.get(media, headers=validator).status_code == 304
    denied = c.get(media + "?download=1", headers=validator)
    assert denied.status_code == 403 and denied.json()["code"] == "DOWNLOAD_DISABLED"
    assert c.head(media + "?download=1").status_code == 403
    assert save(site, ttl="never", show_prompt=True, allow_download=True)["url"] == link["url"]
    data = c.get(url).json()["data"]
    assert data["prompt"] == PROMPT
    assert c.head(media).headers["content-disposition"] == "inline"
    assert (
        c.get(data["download_url"]).headers["content-disposition"]
        == "attachment; filename*=UTF-8''%E6%B8%85%E6%99%A8.mp3"
    )
    new_url = public(save(site, regenerate=True))
    assert new_url != url
    gone(site, url, validator)
    assert c.delete(manage(site.asset), headers=auth()).is_success
    gone(site, new_url, validator)
    gone(site, "/api/public/shares/" + "x" * 32)


def test_uploaded_media_and_diagnostics(site):
    image = io.BytesIO()
    Image.new("RGB", (12, 20)).save(image, "PNG")
    for content, name, kind in [
        (image.getvalue(), "test.png", "image"),
        (VIDEO, "test.mp4", "video"),
        (AUDIO, "test.mp3", "audio"),
    ]:
        asset = save_asset(site.st, "alice", "p", content, name)
        url = public(save(site, asset))
        data = site.client.get(url).json()["data"]
        assert data["media_type"] == kind and not data.get("credit") and not data.get("lyrics")
        assert site.client.get(url + "/media").content == content
    diag = save_asset(site.st, "alice", "p", b"{}", "debug.json", metadata={"system_smoke": True})
    rejected = site.client.post(manage(diag), headers=auth(), json={})
    assert rejected.status_code == 422 and rejected.json()["code"] == "UNSUPPORTED_SHARE_TYPE"


@pytest.mark.parametrize("method", ["single", "batch", "job"])
def test_cascade(site, method):
    url = public(save(site))
    aid = site.asset["id"]
    if method == "single":
        response = site.client.delete(f"/api/assets/{aid}", headers=auth())
    elif method == "batch":
        response = site.client.post("/api/assets/batch-delete", json={"asset_ids": [aid]}, headers=auth())
    else:
        response = site.client.delete(f"/api/jobs/{site.job['id']}?delete_outputs=true", headers=auth())
    assert response.is_success
    with site.st.Session() as session:
        assert session.scalar(select(AssetShareRow)) is None
    gone(site, url)


def test_identity_boundary_and_page(site):
    c = site.client
    site.st.update("assets", site.asset["id"], {"filename": '<img onerror="alert(1)">.mp3'})
    site.repo.update("jobs", site.job["id"], {"snapshot": {"resolved_params": {"lyrics": "[Instrumental]"}}})
    link = save(site)
    page = c.get(link["url"] + "/")
    assert page.headers["cache-control"] == "private, no-store"
    assert "<img" not in page.text and "&lt;img" in page.text and 'property="og:title"' in page.text
    assert "lyrics" not in c.get(public(link)).json()["data"]
    for method in ("GET", "POST", "DELETE"):
        kwargs = {"json": {}} if method == "POST" else {}
        assert c.request(method, manage(site.asset), **kwargs).status_code == 401
        assert c.request(method, manage(site.asset), headers=auth("bob"), **kwargs).status_code == 404
    assert c.get("/api/shares", headers=auth("bob")).json()["data"] == []
    site.st.update("users", "alice", {"enabled": False})
    gone(site, public(link))
    assert "img" not in c.get(link["url"]).text


@pytest.mark.parametrize("offset,remaining,rotate", [(8, -1, True), (-5, 4, False)])
def test_save_uses_instant_not_database_wall_clock(site, offset, remaining, rotate):
    link = save(site)
    instant = utcnow() + timedelta(hours=remaining)
    session_time = instant.astimezone(timezone(timedelta(hours=offset)))

    # Simulate a TIMESTAMPTZ result in the connection's local time zone.
    @event.listens_for(site.st.Session, "loaded_as_persistent")
    def with_offset(session, row):
        if isinstance(row, AssetShareRow):
            set_committed_value(row, "expires_at", session_time)

    updated = save(site, allow_download=True)
    assert (updated["url"] != link["url"]) == rotate
    if rotate:
        gone(site, public(link))


def test_invalid_encryption_key_fails_closed(site, monkeypatch):
    monkeypatch.setattr(settings, "encryption_key", "")
    response = site.client.post(manage(site.asset), headers=auth(), json={})
    assert response.status_code == 503 and response.json()["code"] == "SHARE_KEY_UNAVAILABLE"
    assert site.client.get("/api/shares", headers=auth()).json()["data"] == []


def test_retained_music_attribution(site):
    site.st.update(
        "assets", site.asset["id"], {"model_id": "ace-music", "resolved_params": {"caption": PROMPT}}
    )
    url = public(save(site))
    assert site.client.delete(f"/api/jobs/{site.job['id']}", headers=auth()).is_success
    data = site.client.get(url).json()["data"]
    assert data["credit"] == "Powered by ACE Music" and "prompt" not in data


@pytest.fixture
def remote(site, monkeypatch):
    monkeypatch.setenv("GPU_STORAGE", "drive")
    monkeypatch.setattr(settings, "local_artifact_cache_max_mb", 8)
    monkeypatch.setattr(drive, "media_access", lambda *a, **kw: "offline")
    asset = site.asset
    asset_path(asset).unlink()
    site.st.update(
        "assets",
        asset["id"],
        {
            "local_state": "evicted",
            "drive_binding_version": 1,
            "drive_account_id": None,
            "cloud_record": {
                "id": "hidden-cloud",
                "verified": True,
                "sha256": asset["sha256"],
                "size": len(AUDIO),
            },
        },
    )
    mock = SimpleNamespace(calls=[], status=200, body=AUDIO, started=Event(), release=Event())
    mock.release.set()

    async def handler(request):
        mock.calls.append(request)
        mock.started.set()
        assert await asyncio.to_thread(mock.release.wait, 5)
        if getattr(mock, "stream", None):
            return httpx.Response(200, stream=mock.stream)
        if request.headers.get("range") and mock.status == 200:
            return httpx.Response(
                206, content=AUDIO[4:9], headers={"Content-Range": f"bytes 4-8/{len(AUDIO)}"}
            )
        await asyncio.sleep(0.05)
        return httpx.Response(mock.status, content=mock.body)

    monkeypatch.setattr(
        drive,
        "open_drive_media",
        partial(drive.open_drive_media, async_transport=httpx.MockTransport(handler)),
    )
    mock.media = public(save(site)) + "/media"
    mock.private = f"/api/assets/{asset['id']}/content"
    return mock


def test_singleflight(site, remote, monkeypatch):
    monkeypatch.setattr(settings, "public_share_drive_ip_per_min", 1)
    assert site.client.head(remote.media).is_success
    assert not remote.calls
    with ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(lambda _: site.client.get(remote.media, headers={"Range": "bytes=4-8"}), range(8))
        )
    assert len(remote.calls) == 1
    for response in results:
        assert response.status_code == 206 and response.content == AUDIO[4:9]
        assert response.headers["x-asset-source"] == "local"
    assert site.st.get("assets", site.asset["id"])["local_state"] == "cached"
    assert site.client.get(remote.media).content == AUDIO
    assert len(remote.calls) == 1


@pytest.mark.asyncio
async def test_stale_evicted_snapshot_can_use_completed_fill(site, remote, monkeypatch):
    monkeypatch.setattr(settings, "public_share_drive_ip_per_min", 1)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "client": ("testclient", 1),
        "method": "GET",
        "path": remote.media,
        "query_string": b"",
        "headers": [],
    }
    stale = share_routes.media(remote.media.split("/")[-2], Request(scope), site.st)
    assert (await asyncio.to_thread(site.client.get, remote.media)).content == AUDIO
    messages = []

    async def send(message):
        messages.append(message)

    await stale(scope, None, send)
    assert dict(messages[0]["headers"])[b"x-asset-source"] == b"local"
    assert len(remote.calls) == 1


async def _visit_from(ip, path):
    transport = httpx.ASGITransport(app=main.app, client=(ip, 3210))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def _observe_join(monkeypatch, count):
    ready = asyncio.Event()
    waiting = share_media._wait_for_fill
    joined = []

    async def observe(flight):
        joined.append(flight)
        if len(joined) == count:
            assert all(job is flight for job in joined)
            ready.set()
        return await waiting(flight)

    monkeypatch.setattr(share_media, "_wait_for_fill", observe)
    return ready


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream", [200, 500])
async def test_leader_and_waiter_cancellation_do_not_cancel_fill(site, remote, monkeypatch, upstream):
    remote.status = upstream
    remote.release.clear()
    ready = _observe_join(monkeypatch, 4)
    loop = asyncio.get_running_loop()
    warnings = []
    original = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, ctx: warnings.append(ctx["message"]))
    try:
        leader = asyncio.create_task(_visit_from("10.0.0.1", remote.media))
        assert await asyncio.to_thread(remote.started.wait, 3)
        followers = [asyncio.create_task(_visit_from(f"10.0.0.{n}", remote.media)) for n in (2, 3, 4)]
        await asyncio.wait_for(ready.wait(), 3)
        for request in (leader, followers.pop()):
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        remote.release.set()
        results = await asyncio.wait_for(asyncio.gather(*followers), 3)
        for response in results:
            if upstream == 200:
                assert response.content == AUDIO and response.headers["x-asset-source"] == "local"
            else:
                assert response.status_code == 503
        assert not share_media._flights and not asset_delivery._public_streams
        assert len(remote.calls) == 1
        await asyncio.sleep(0)
        gc.collect()
        assert not warnings
    finally:
        remote.release.set()
        loop.set_exception_handler(original)


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaust", ["before", "queued"])
async def test_limited_leader_never_rate_limits_another_ip(site, remote, monkeypatch, exhaust):
    monkeypatch.setattr(settings, "public_share_drive_ip_per_min", 1)
    monkeypatch.setattr(settings, "public_share_drive_max_concurrency", 1)
    first, second = "10.0.0.20", "10.0.0.21"
    if exhaust == "before":
        share_guard.guard.check(first, "other", charge=True)
        a, b = await asyncio.gather(_visit_from(first, remote.media), _visit_from(second, remote.media))
    else:
        # Consume the leader's last IP permit after a follower joins but before the slot opens.
        ready = _observe_join(monkeypatch, 2)
        async with asset_delivery._stream_slot(public=True):
            lead = asyncio.create_task(_visit_from(first, remote.media))
            async with asyncio.timeout(3):
                while not share_media._flights:
                    await asyncio.sleep(0.005)
            other = asyncio.create_task(_visit_from(second, remote.media))
            await asyncio.wait_for(ready.wait(), 3)
            share_guard.guard.check(first, "other", charge=True)
        a, b = await asyncio.wait_for(asyncio.gather(lead, other), 3)
    assert a.status_code == 429 and a.json()["code"] == "PUBLIC_DRIVE_RATE_LIMITED"
    assert b.content == AUDIO and b.headers["x-asset-source"] == "local"
    assert len(remote.calls) == 1 and not share_media._flights


def test_publish_waits_for_periodic_gc(site, remote, monkeypatch):
    remote.release.clear()
    contended = Event()
    original = cache_gc.file_lock

    @contextmanager
    def observe(handle, **kwargs):
        with original(handle, **kwargs) as acquired:
            if not acquired:
                contended.set()
            yield acquired

    monkeypatch.setattr(cache_gc, "file_lock", observe)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(site.client.get, remote.media)
        assert remote.started.wait(3)
        with cache_gc._try_lock(settings.data_dir / "assets/.cache-gc.lock") as locked:
            assert locked
            remote.release.set()
            assert contended.wait(3)
        result = pending.result()
    assert result.content == AUDIO and result.headers["x-asset-source"] == "local"
    assert len(remote.calls) == 1


def test_bad_digest_and_disk_fallback(site, remote, monkeypatch):
    remote.body = b"z" * len(AUDIO)
    assert site.client.get(remote.media).status_code == 503
    assert not asset_path(site.asset).exists()
    assert not list((settings.data_dir / "assets").glob("*.partial"))
    remote.body = AUDIO
    monkeypatch.setattr(cache_gc.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    result = site.client.get(remote.media, headers={"Range": "bytes=4-8"})
    assert result.status_code == 206 and result.content == AUDIO[4:9]
    assert result.headers["x-asset-source"] == "drive"
    assert len(remote.calls) == 2


def test_reserved_private_slot(site, remote, monkeypatch):
    monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 2)
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", 0)
    monkeypatch.setattr(settings, "public_share_drive_timeout_s", 0.1)
    remote.release.clear()
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(site.client.get, remote.media)
        try:
            assert remote.started.wait(3)
            response = site.client.get(remote.media)
            assert response.status_code == 503 and response.headers["retry-after"]
            remote.started.clear()
            private = pool.submit(site.client.get, remote.private, headers=auth())
            assert remote.started.wait(3)
            assert asset_delivery._active_streams == 2
        finally:
            remote.release.set()
        assert first.result().content == private.result().content == AUDIO
    assert asset_delivery._active_streams == asset_delivery._public_streams == 0


@pytest.mark.parametrize("setting", ["public_share_drive_ip_per_min", "public_share_drive_token_per_min"])
def test_drive_limit(site, remote, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, 1)
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", 0)
    assert site.client.get(remote.media).is_success
    response = site.client.get(remote.media, headers={"X-Forwarded-For": "203.0.113.5"})
    assert response.status_code == 429 and response.headers["retry-after"]
    assert response.json()["code"] == "PUBLIC_DRIVE_RATE_LIMITED"
    assert len(remote.calls) == 1


def test_public_limit(site, monkeypatch):
    monkeypatch.setattr(settings, "public_share_rate_limit_per_min", 2)
    link = save(site)
    assert site.client.get(link["url"]).is_success
    assert site.client.get(public(link)).is_success
    response = site.client.get(public(link) + "/media", headers={"X-Forwarded-For": "203.0.113.5"})
    assert response.status_code == 429 and response.headers["retry-after"]
    assert response.json()["code"] == "PUBLIC_RATE_LIMITED"
    page = site.client.get(link["url"])
    assert page.status_code == 429 and "重试" in page.text and page.headers["retry-after"]


@pytest.mark.parametrize("status,count", [(429, 1), (403, 1), (500, 3)])
def test_breaker(site, remote, monkeypatch, status, count):
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", 0)
    remote.status, remote.body = status, b"userRateLimitExceeded private"
    for _ in range(count):
        assert site.client.get(remote.media).status_code == 503
    remote.status, remote.body = 200, AUDIO
    result = site.client.get(remote.media)
    assert result.status_code == 503 and result.headers["retry-after"]
    assert "private" not in result.text
    assert len(remote.calls) == count
    local = save_asset(site.st, "alice", "p", VIDEO, "test.mp4")
    assert site.client.get(public(save(site, local)) + "/media").content == VIDEO
    assert site.client.get(remote.private, headers=auth()).content == AUDIO


@pytest.mark.parametrize("backfill", [0, 1])
def test_revoke_during_cold_read(site, remote, monkeypatch, backfill):
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", backfill)
    remote.release.clear()
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(site.client.get, remote.media)
        try:
            assert remote.started.wait(3)
            assert site.client.delete(manage(site.asset), headers=auth()).is_success
        finally:
            remote.release.set()
        result = pending.result()
        assert result.status_code == 404 and result.json()["code"] == "SHARE_NOT_FOUND"
    assert asset_delivery._public_streams == 0


class _Stream(httpx.AsyncByteStream):
    def __init__(self, fault):
        self.fault = fault
        self.closed = False

    async def __aiter__(self):
        yield AUDIO[: drive.MEDIA_CHUNK]
        if self.fault == "error":
            raise httpx.ReadTimeout("upstream")
        if self.fault != "eof":
            yield AUDIO[drive.MEDIA_CHUNK :]

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disconnect", "send_error", "deadline", "eof", "error"])
async def test_only_broken_upstream_opens_circuit(site, remote, monkeypatch, mode):
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", 0)
    monkeypatch.setattr(settings, "public_share_drive_stream_max_seconds", 0.2 if mode == "deadline" else 5)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4" if mode == "send_error" else "2.3"},
        "method": "GET",
        "path": remote.media,
        "query_string": b"",
        "headers": [],
    }
    hit = asyncio.Event()
    token = remote.media.split("/")[-2]

    async def receive():
        await hit.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            hit.set()
            if mode == "send_error":
                raise BrokenPipeError
            if mode in ("disconnect", "deadline"):
                await asyncio.Event().wait()

    async def stalled_receive():
        await asyncio.Event().wait()

    for _ in range(3):
        remote.stream = _Stream(mode)
        hit.clear()
        response = share_routes.media(token, Request(scope), site.st)
        listener = receive if mode == "disconnect" else stalled_receive
        await asyncio.wait_for(response(scope, listener, send), timeout=3)
        assert hit.is_set() and remote.stream.closed
        assert asset_delivery._active_streams == asset_delivery._public_streams == 0

    remote.stream = None
    monkeypatch.setattr(settings, "public_share_drive_stream_max_seconds", 5)
    next_read = await asyncio.to_thread(site.client.get, remote.media)
    if mode in ("disconnect", "send_error", "deadline"):
        assert share_guard.guard.until == 0 and share_guard.guard.failures == 0
        assert next_read.content == AUDIO and len(remote.calls) == 4
    else:
        assert next_read.status_code == 503 and len(remote.calls) == 3


def test_drive_deadline_releases_slot(site, remote, monkeypatch):
    monkeypatch.setattr(settings, "public_share_drive_backfill_max_mb", 0)
    monkeypatch.setattr(settings, "public_share_drive_stream_max_seconds", 0.01)
    for _ in range(3):
        response = site.client.get(remote.media)
        assert response.status_code == 503 and response.headers["retry-after"]
        assert asset_delivery._active_streams == asset_delivery._public_streams == 0
    assert share_guard.guard.until == 0 and share_guard.guard.failures == 0


def test_cooldown_expiry_restores_default_retry(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 100)
    monkeypatch.setattr(share_guard, "time", clock)
    guard = share_guard.PublicGuard()
    assert guard.failed(quota=True).retry_after == settings.public_share_drive_circuit_cooldown_s
    clock.monotonic = lambda: 100 + settings.public_share_drive_circuit_cooldown_s
    assert guard.failed().retry_after == 3


@pytest.mark.asyncio
async def test_one_global_slot_fails_public_immediately(monkeypatch):
    monkeypatch.setattr(settings, "local_drive_stream_max_concurrency", 1)
    monkeypatch.setattr(
        asset_delivery,
        "asyncio",
        SimpleNamespace(
            timeout=asyncio.timeout,
            sleep=lambda _: pytest.fail("unavailable public slot should not queue"),
        ),
    )
    async with asset_delivery._stream_slot():
        with pytest.raises(share_guard.PublicError) as err:
            async with share_guard.PublicGuard().slot("ip", "link"):
                pytest.fail("reserved slot used")
        assert err.value.status == 503 and err.value.retry_after == 3


def test_window_has_bounded_memory_and_expires():
    window = share_guard.Window()
    for key in range(4096):
        window.record(key, window.check(key, 1, 0, "LIMIT"), 0)
    with pytest.raises(share_guard.PublicError) as raised:
        window.check(4096, 1, 59, "LIMIT")
    assert raised.value.status == 429 and len(window.entries) == 4096
    assert not window.check(4096, 1, 60, "LIMIT")
    assert not window.entries


def test_clamp():
    cfg = Settings(
        _env_file=None,
        local_drive_stream_max_concurrency=4,
        public_share_drive_max_concurrency=99,
        public_share_drive_timeout_s=999,
        public_share_drive_backfill_max_mb=-1,
    )
    assert cfg.public_share_drive_max_concurrency == 2 and cfg.public_share_drive_timeout_s < 10
    assert cfg.public_share_drive_backfill_max_mb == 0
