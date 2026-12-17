"""Process-wide public budgets. Never charge a visitor for a singleflight cache hit."""

import asyncio
import math
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from threading import Lock

import httpx

from .asset_delivery import _stream_slot
from .common import APIError
from .config import settings


class PublicError(APIError):
    def __init__(self, code, message, status, retry_after=None):
        super().__init__(code, message, status, retry_after is not None)
        self.retry_after = retry_after


def unavailable(seconds=3):
    return PublicError(
        "PUBLIC_DRIVE_BUSY", "当前外部试听人数较多，请稍后再试", 503, max(1, math.ceil(seconds))
    )


def missing():
    return PublicError("SHARE_NOT_FOUND", "分享链接不存在或已失效", 404)


class Window:
    """Keep active keys ordered by their last successful admission."""

    def __init__(self):
        self.entries = OrderedDict()

    def check(self, key, limit, now, code):
        while self.entries and next(iter(self.entries.values()))[-1] <= now - 60:
            self.entries.popitem(last=False)
        if key not in self.entries and len(self.entries) >= 4096:
            raise PublicError(code, "访问过于频繁，请稍后重试", 429, 60)
        times = self.entries.get(key, deque())
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= limit:
            raise PublicError(code, "访问过于频繁，请稍后重试", 429, max(1, math.ceil(times[0] + 60 - now)))
        return times

    def record(self, key, times, now):
        times.append(now)
        self.entries[key] = times
        self.entries.move_to_end(key)


class PublicGuard:
    def __init__(self):
        self.lock = Lock()
        self.visits, self.ips, self.shares = Window(), Window(), Window()
        self.failures = 0
        self.until = 0

    def visit(self, ip):
        with self.lock:
            now = time.monotonic()
            times = self.visits.check(
                ip, settings.public_share_rate_limit_per_min, now, "PUBLIC_RATE_LIMITED"
            )
            self.visits.record(ip, times, now)

    def check_ip(self, ip):
        with self.lock:
            self.ips.check(
                ip, settings.public_share_drive_ip_per_min, time.monotonic(), "PUBLIC_DRIVE_RATE_LIMITED"
            )

    def check(self, ip, share, *, charge=False):
        with self.lock:
            now = time.monotonic()
            if now < self.until:
                raise unavailable(self.until - now)
            code = "PUBLIC_DRIVE_RATE_LIMITED"
            ips = self.ips.check(ip, settings.public_share_drive_ip_per_min, now, code)
            links = self.shares.check(share, settings.public_share_drive_token_per_min, now, code)
            if charge:
                self.ips.record(ip, ips, now)
                self.shares.record(share, links, now)

    def failed(self, quota=False):
        with self.lock:
            now = time.monotonic()
            self.failures += 1
            if quota or self.failures >= 3:
                self.until = now + settings.public_share_drive_circuit_cooldown_s
                self.failures = 0
            return unavailable(self.until - now if now < self.until else 3)

    @asynccontextmanager
    async def slot(self, ip, share):
        # Bound cache admission work too, but charge only actual provider attempts.
        self.check(ip, share)
        try:
            async with _stream_slot(public=True):
                self.check(ip, share)
                yield
        except APIError as exc:
            if exc.code == "DRIVE_STREAM_BUSY":
                raise unavailable() from None
            raise

    @asynccontextmanager
    async def upstream(self, ip, share):
        self.check(ip, share, charge=True)
        try:
            async with asyncio.timeout(settings.public_share_drive_stream_max_seconds):
                yield
        except PublicError:
            raise
        except APIError as exc:
            if exc.code in {"DRIVE_RATE_LIMITED", "DRIVE_UPSTREAM_UNAVAILABLE"}:
                raise self.failed(exc.code == "DRIVE_RATE_LIMITED") from None
            if exc.status == 404:
                raise missing() from None
            raise unavailable() from None
        except TimeoutError:
            # The wall-clock budget includes downstream backpressure. Real
            # provider timeouts are HTTPX errors mapped by open_drive_media.
            raise unavailable() from None
        except httpx.HTTPError:
            raise self.failed() from None
        else:
            with self.lock:
                self.failures = 0


guard = PublicGuard()
