"""Owner-checked, private media responses for both hot files and Drive archives."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from threading import Lock

import anyio
import httpx
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from .common import APIError, own
from .config import settings
from .gpu import drive
from .gpu.repository import Repository
from .storage import asset_path, missing_asset, resolve_asset_drive_binding, touch_asset_lru

_STREAM_TIMEOUT = 10
_slot_lock = Lock()
_active_streams = 0
_public_streams = 0


@asynccontextmanager
async def _stream_slot(*, public=False):
    global _active_streams, _public_streams
    # All event loops share one process budget, even when the limit changes.
    try:
        async with asyncio.timeout(settings.public_share_drive_timeout_s if public else _STREAM_TIMEOUT):
            while True:
                with _slot_lock:
                    # Reserve both budgets atomically. A single global slot is private.
                    total = settings.local_drive_stream_max_concurrency
                    subset = min(settings.public_share_drive_max_concurrency, total // 2)
                    if public and subset <= 0:
                        raise APIError("DRIVE_STREAM_BUSY", "当前云盘回源并发较高，请稍后重试", 503, True)
                    if _active_streams < total and (not public or _public_streams < subset):
                        _active_streams += 1
                        _public_streams += int(public)
                        break
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise APIError("DRIVE_STREAM_BUSY", "当前云盘回源并发较高，请稍后重试", 503, True) from None
    try:
        yield
    finally:
        with _slot_lock:
            _active_streams -= 1
            _public_streams -= int(public)


def asset_cache_headers(etag: str) -> dict[str, str]:
    return {
        "Cache-Control": "private, no-cache",
        "ETag": etag,
        "Vary": "Cookie, Authorization",
        "X-Accel-Buffering": "no",
    }


def etag_matches(request, etag: str) -> bool:
    return any(
        tag.strip().removeprefix("W/").removeprefix("w/") in {etag, "*"}
        for tag in request.headers.get("if-none-match", "").split(",")
    )


def _parse_range(value, total):
    if not value or "," in value:
        return None
    unit, _, value = value.partition("=")
    if unit.strip().lower() != "bytes":
        return None
    match = re.fullmatch(r"([0-9]*)-([0-9]*)", value.strip())
    if not match or not any(match.groups()):
        raise ValueError
    first, last = match.groups()
    start = int(first) if first else max(0, total - int(last))
    end = min(int(last), total - 1) if first and last else total - 1
    if start > end:
        raise ValueError
    return start, end


def deliver_asset(st, asset, request):
    etag = f'"{asset.get("sha256") or asset["id"]}"'
    headers = asset_cache_headers(etag)
    if etag_matches(request, etag):
        return Response(status_code=304, headers=headers)
    return _AssetResponse(st, asset, request, headers)


class _AssetResponse(FileResponse):
    def __init__(self, st, asset, request, headers):
        self.st, self.asset, self.request = st, asset, request
        path = asset_path(asset) if asset.get("local_state") != "evicted" else None
        super().__init__(path or "", media_type=asset["mime"], filename=asset["filename"], headers=headers)
        self.headers["accept-ranges"] = "bytes"

    async def __call__(self, scope, receive, send):
        if self.path and await self._try_local(scope, receive, send):
            return
        await self._send_drive(scope, receive, send)

    async def _try_local(self, scope, receive, send):
        self._pinned = None
        try:
            self._pinned = await anyio.open_file(self.path, "rb")
            self.stat_result = os.fstat(self._pinned.fileno())
        except FileNotFoundError:
            self.asset = await asyncio.to_thread(
                own, self.st, "assets", self.asset["id"], {"id": self.asset["owner_id"]}
            )
            return False
        else:
            await asyncio.to_thread(touch_asset_lru, self.path)
            self.set_stat_headers(self.stat_result)
            self.headers["X-Asset-Source"] = "local"
            await self._send_local(scope, receive, send)
            return True
        finally:
            if self._pinned is not None:
                with anyio.CancelScope(shield=True):
                    await self._pinned.aclose()

    def _requested_range(self, total):
        validator = self.request.headers.get("if-range")
        if validator is not None and validator not in (self.headers["etag"], self.headers.get("last-modified")):
            return None
        return _parse_range(",".join(self.request.headers.getlist("range")), total)

    @staticmethod
    def _unsatisfied_range(headers, total):
        headers["content-range"] = f"bytes */{total}"
        headers["content-length"] = "0"
        return Response(status_code=416, headers=headers)

    async def _send_local(self, scope, receive, send):
        # GC may unlink the path at any point after open. Only read the pinned descriptor.
        total = self.stat_result.st_size
        headers = dict(self.headers)
        try:
            byte_range = self._requested_range(total)
        except ValueError:
            return await self._unsatisfied_range(headers, total)(scope, receive, send)
        start, end = byte_range or (0, total - 1)
        status = 206 if byte_range else 200
        length = end - start + 1
        if byte_range:
            headers["content-range"] = f"bytes {start}-{end}/{total}"
            headers["content-length"] = str(length)
        if self.request.method == "HEAD":
            return await Response(status_code=status, headers=headers)(scope, receive, send)
        if start:
            await self._pinned.seek(start)

        async def body():
            remaining = length
            while remaining:
                chunk = await self._pinned.read(min(remaining, drive.MEDIA_CHUNK))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

        await StreamingResponse(body(), status_code=status, headers=headers)(scope, receive, send)

    async def _send_drive(self, scope, receive, send):
        repo = await asyncio.to_thread(Repository, self.st)
        binding = await asyncio.to_thread(resolve_asset_drive_binding, repo, self.asset, raise_disconnected=True)
        if not binding:
            raise missing_asset()
        headers = dict(self.headers)
        headers["x-asset-source"] = "drive"
        headers["content-length"] = str(binding.size)
        if self.request.method == "HEAD":
            await asyncio.to_thread(drive.media_access, repo, binding, head=True)
            return await Response(headers=headers)(scope, receive, send)
        try:
            byte_range = self._requested_range(binding.size)
        except ValueError:
            return await self._unsatisfied_range(headers, binding.size)(scope, receive, send)

        # Enclose the whole ASGI send, even cancellation before the first iterator step.
        async with _stream_slot(), drive.open_drive_media(repo, binding, byte_range) as (upstream, length):
            await self._relay(upstream, length, headers, scope, receive, send)

    async def _relay(self, upstream, length, headers, scope, receive, send):
        headers["content-length"] = str(length)
        if upstream.status_code == 206:
            headers["content-range"] = upstream.headers["content-range"]
        chunks = upstream.aiter_bytes(drive.MEDIA_CHUNK)
        first = await anext(chunks, b"")
        if len(first) != min(length, drive.MEDIA_CHUNK):
            raise drive.media_error()

        # A downstream disconnect can cancel the iterator at any yield, leaving
        # unread bytes. Only an actual read failure or invalid EOF is a Drive error.
        upstream_failed = False

        async def body():
            nonlocal upstream_failed
            remaining = length - len(first)
            yield first
            try:
                async for chunk in chunks:
                    remaining -= len(chunk)
                    if remaining < 0:
                        upstream_failed = True
                        return
                    yield chunk
                upstream_failed = remaining != 0
            except (httpx.HTTPError, OSError):
                # Headers are committed. Leave the Content-Length short.
                upstream_failed = True

        try:
            await StreamingResponse(body(), status_code=upstream.status_code, headers=headers)(scope, receive, send)
        except (ClientDisconnect, OSError):
            # ASGI 2.4 uses a send error instead of an http.disconnect event.
            pass
        return not upstream_failed
