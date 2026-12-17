"""Capability-checked delivery. Only the leader reserves space or opens Drive."""

import asyncio
import hashlib
import os
from concurrent.futures import Future
from threading import Lock

import anyio
from fastapi.responses import Response

from . import share_guard
from .asset_delivery import _AssetResponse
from .common import APIError
from .config import settings
from .gpu import cache_gc, drive
from .gpu.repository import Repository
from .share_guard import PublicError, missing, unavailable
from .storage import asset_path, resolve_asset_drive_binding, touch_asset_lru

_flights: dict[str, tuple[str, Future]] = {}
_lock = Lock()


class _DiskFailure(Exception):
    pass


def _publish(repo, asset, binding, tmp):
    with tmp.open("rb") as saved:
        if hashlib.file_digest(saved, "sha256").hexdigest() != binding.sha256:
            raise drive.media_error()
    path = asset_path(asset)
    path.parent.mkdir(parents=True, exist_ok=True)
    with cache_gc._try_lock(tmp.parent / ".cache-gc.lock", timeout=1.5) as acquired:
        if not acquired:
            return False
        current = repo.store.get("assets", asset["id"], asset["owner_id"])
        if not current:
            raise missing()
        if current.get("local_state") != "evicted":
            return path.is_file()
        if resolve_asset_drive_binding(repo, current) != binding:
            raise unavailable()
        os.replace(tmp, path)
        try:
            touch_asset_lru(path, throttle_s=0)
            repo.store.update(
                "assets", asset["id"], {"local_state": "cached", "local_evicted_at": None}, asset["owner_id"]
            )
        except Exception:
            path.unlink(missing_ok=True)
            raise
    cache_gc.run_cache_gc(repo.store, fresh_id=asset["id"])
    return True


async def _fill(repo, asset, binding, ip, share):
    tmp = None
    try:
        tmp = await anyio.to_thread.run_sync(cache_gc.reserve_backfill, repo, binding.size)
        if tmp is None:
            return False
        async with share_guard.guard.upstream(ip, share):
            async with await anyio.open_file(tmp, "r+b") as target:
                async with drive.open_drive_media(repo, binding, retry_transient=False) as (response, length):
                    written = 0
                    async for chunk in response.aiter_bytes(drive.MEDIA_CHUNK):
                        if written + len(chunk) > binding.size:
                            raise drive.media_error()
                        try:
                            written += await target.write(chunk)
                        except OSError:
                            # Do not let the Drive adapter classify disk errors as provider outages.
                            raise _DiskFailure from None
                    if written != length or written != binding.size:
                        raise drive.media_error()
            return await anyio.to_thread.run_sync(_publish, repo, asset, binding, tmp)
    except (OSError, _DiskFailure):
        return False
    finally:
        if tmp:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                # The periodic collector reaps abandoned reservations.
                pass


async def _run_flight(repo, asset, binding, ip, share):
    key = asset["id"]
    try:
        # A request may still hold an evicted snapshot after a prior fill.
        current = await asyncio.to_thread(repo.store.get, "assets", key, asset["owner_id"])
        if not current:
            raise missing()
        if current.get("local_state") != "evicted":
            return True
        async with share_guard.guard.slot(ip, share):
            return await _fill(repo, asset, binding, ip, share)
    finally:
        with _lock:
            del _flights[key]


async def _wait_for_fill(flight):
    # Never cancel the shared job when a browser leaves. A detached waiter
    # must also retrieve a later failure from its own loop-local wrapper.
    waiter = asyncio.wrap_future(flight)
    try:
        return await asyncio.shield(waiter)
    except asyncio.CancelledError:
        waiter.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        raise


def _join_or_start(repo, asset, binding, ip, share):
    key = asset["id"]
    with _lock:
        if active := _flights.get(key):
            origin_ip, flight = active
            # A different IP cannot bypass its own limit by racing a fill.
            # Reuse the leader's permit for same-IP concurrent range reads.
            if origin_ip != ip:
                share_guard.guard.check_ip(ip)
            return flight, False
        if len(_flights) >= 4096:
            raise unavailable()
        share_guard.guard.check(ip, share)
        # Schedule outside the request's cancellation scope. Retain the
        # concurrent Future so other ASGI loops can join too.
        flight = asyncio.run_coroutine_threadsafe(
            _run_flight(repo, asset, binding, ip, share), asyncio.get_running_loop()
        )
        _flights[key] = (ip, flight)
        return flight, True


async def _rehydrate(repo, asset, binding, ip, share):
    if (
        asset.get("local_state") != "evicted"
        or not cache_gc._enabled()
        or binding.size > settings.public_share_drive_backfill_max_mb * 1024**2
    ):
        return False
    while True:
        try:
            flight, leader = _join_or_start(repo, asset, binding, ip, share)
        except PublicError:
            # A completed fill may have consumed the final permit between
            # the initial asset lookup and admission. Hot reads still work.
            current = await asyncio.to_thread(repo.store.get, "assets", asset["id"], asset["owner_id"])
            if current and current.get("local_state") == "cached":
                return True
            raise
        try:
            return await _wait_for_fill(flight)
        except PublicError as exc:
            if leader or exc.status != 429:
                raise
            # The leader lost its last permit while queued. Elect again
            # under each remaining caller's own limits.


class PublicMedia(_AssetResponse):
    def __init__(self, st, asset, request, headers, share_id, authorize):
        super().__init__(st, asset, request, headers)
        self.ip = request.client.host if request.client else "unknown"
        self.share = share_id
        self.authorize = authorize

    async def __call__(self, scope, receive, send):
        started = False

        async def track(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await super().__call__(scope, receive, track)
        except (APIError, OSError, KeyError, ValueError) as exc:
            if started:
                # A truncated Content-Length signals interruption. Never append JSON to media.
                return
            if isinstance(exc, PublicError):
                raise
            if isinstance(exc, KeyError) or isinstance(exc, APIError) and exc.status == 404:
                raise missing() from None
            raise unavailable() from None

    async def _send_drive(self, scope, receive, send):
        repo = await asyncio.to_thread(Repository, self.st)
        binding = await asyncio.to_thread(
            resolve_asset_drive_binding, repo, self.asset, raise_disconnected=True
        )
        if not binding:
            raise missing()
        headers = dict(self.headers)
        headers["x-asset-source"] = "drive"
        try:
            byte_range = self._requested_range(binding.size)
        except ValueError:
            return await self._unsatisfied_range(headers, binding.size)(scope, receive, send)
        if self.request.method == "HEAD":
            share_guard.guard.check(self.ip, self.share)
            start, end = byte_range or (0, binding.size - 1)
            headers["content-length"] = str(end - start + 1)
            if byte_range:
                headers["content-range"] = f"bytes {start}-{end}/{binding.size}"
            return await Response(status_code=206 if byte_range else 200, headers=headers)(
                scope, receive, send
            )

        if await _rehydrate(repo, self.asset, binding, self.ip, self.share):
            # Revocation or permission changes during a cold download must win.
            await asyncio.to_thread(self.authorize)
            self.path = asset_path(self.asset)
            if await self._try_local(scope, receive, send):
                return

        async with (
            share_guard.guard.slot(self.ip, self.share),
            share_guard.guard.upstream(self.ip, self.share),
        ):
            async with drive.open_drive_media(repo, binding, byte_range, retry_transient=False) as (
                upstream,
                length,
            ):
                await asyncio.to_thread(self.authorize)
                if not await self._relay(upstream, length, headers, scope, receive, send):
                    raise drive.media_error()
