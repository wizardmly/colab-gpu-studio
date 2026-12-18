"""Persistent queue and independent watchdog processes. No browser dependency."""

import argparse
import logging
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .config import settings
from .db import Store
from .gpu.cache_gc import cache_gc_stale, run_cache_gc
from .gpu.scheduler import Scheduler

log = logging.getLogger("studio.worker")
running = True


def stop(*_):
    global running
    running = False


def _job_loop(store, interval, done):
    while not done.is_set():
        try:
            result = Scheduler(store).tick_jobs()
            if result.get("advanced"):
                log.info("job=%s state=%s", result.get("job_id"), result.get("state"))
        except Exception as exc:
            log.error("job tick failed: %s", type(exc).__name__)
        done.wait(max(0.1, interval))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["worker", "watchdog"], default="worker", nargs="?")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    store = Store(settings.database_url)
    lanes = 1 if args.once or args.mode != "worker" else int(os.getenv("GPU_WORKER_CONCURRENCY", "2"))
    if not 1 <= lanes <= 4:
        parser.error("GPU_WORKER_CONCURRENCY must be between 1 and 4")
    done = threading.Event()
    with ThreadPoolExecutor(max_workers=lanes, thread_name_prefix="gpu-job") as pool:
        for _ in range(lanes - 1):
            pool.submit(_job_loop, store, args.interval, done)
        try:
            _main_loop(store, args)
        finally:
            done.set()


def _main_loop(store, args):
    last_ccu_tick = 0.0
    next_cache_check = 0.0
    while running:
        try:
            scheduler = Scheduler(store)
            result = scheduler.watchdog() if args.mode == "watchdog" else scheduler.tick()
            if args.mode == "watchdog":
                try:
                    scheduler.keepalive_retained_instances()
                except Exception as exc:  # noqa: BLE001 - best-effort warm keepalive
                    log.warning("keepalive tick failed: %s", type(exc).__name__)
            if args.mode == "worker" and os.getenv("STUDIO_ATELIER_ENABLED", "0") == "1":
                from .atelier_routes import auto_export_tick

                auto_export_tick(store)
            if args.mode == "worker" and time.time() - last_ccu_tick >= 60:
                # Balance snapshots and leaked-runtime detection: read-only, no CU cost.
                last_ccu_tick = time.time()
                try:
                    from .gpu.ccu import tick_ccu
                    from .gpu.repository import Repository

                    tick_ccu(Repository(store))
                except Exception as exc:  # noqa: BLE001 - never stop the queue for accounting
                    log.warning("ccu tick failed: %s", type(exc).__name__)
            if result.get("advanced"):
                log.info("job=%s state=%s", result.get("job_id"), result.get("state"))
        except Exception as exc:
            # Exception bodies and provider HTTP responses can contain credentials.
            log.error("worker tick failed: %s", type(exc).__name__)
        if time.monotonic() >= next_cache_check:
            next_cache_check = time.monotonic() + settings.local_artifact_cache_evict_interval_s
            try:
                if args.mode == "watchdog" or cache_gc_stale():
                    run_cache_gc(store)
            except Exception as exc:
                log.warning("cache collection failed: %s", type(exc).__name__)
        if args.once:
            break
        time.sleep(max(0.1, args.interval))


if __name__ == "__main__":
    main()
