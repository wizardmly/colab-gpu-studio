"""Offline tests for persistent WebP thumbnail disk caching, pre-generation, and HTTP 304 / private cache headers."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from app import main, storage
from app.common import APIError
from app.db import Store
from fastapi.responses import FileResponse, Response
from PIL import Image
from starlette.datastructures import Headers


def _drive_coro(coro):
    """Execute a pure in-memory coroutine without creating an OS event-loop self-pipe."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coro.close()
    raise AssertionError("coroutine did not complete in a single step")


def _png_bytes(width: int = 1200, height: int = 900, color: tuple[int, int, int] = (40, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _fake_request(path: str = "/api/assets/a1/thumbnail", *, headers: dict[str, str] | None = None, method: str = "GET"):
    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path, netloc="localhost:8788"),
        headers=Headers(headers or {}),
        state=SimpleNamespace(),
    )


def test_save_asset_pregenerates_thumbnail_and_endpoint_serves_cached_file_without_redecoding(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    user = {"id": "owner-1", "role": "admin"}
    proj = store.create("projects", user["id"], {"title": "p1"})

    asset = storage.save_asset(store, user["id"], proj["id"], _png_bytes(), "hero.png")
    thumb = storage.thumbnail_path(asset)
    assert thumb.is_file() and thumb.stat().st_size > 0
    with Image.open(thumb) as im:
        assert im.format == "WEBP"
        assert max(im.size) == storage.THUMBNAIL_MAX_EDGE

    # Serving an already-cached thumbnail must NEVER invoke Pillow again.
    monkeypatch.setattr(
        storage.Image,
        "open",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should hit disk cache without Pillow decode")),
    )
    resp = main.thumbnail(asset["id"], _fake_request(), user=user, st=store)
    assert isinstance(resp, FileResponse)
    assert resp.path == thumb
    assert resp.media_type == "image/webp"
    assert resp.headers["cache-control"] == "private, max-age=86400, immutable"
    assert resp.headers["etag"] == f'"{asset["sha256"]}-480"'
    assert resp.headers["vary"] == "Cookie, Authorization"


def test_thumbnail_lazily_generates_for_legacy_asset_and_supports_etag_304(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    user = {"id": "owner-1", "role": "admin"}
    proj = store.create("projects", user["id"], {"title": "p1"})

    asset = storage.save_asset(store, user["id"], proj["id"], _png_bytes(800, 600), "legacy.png")
    thumb = storage.thumbnail_path(asset)
    thumb.unlink()
    assert not thumb.exists()

    # First miss lazily generates the 480px WebP on disk.
    resp = main.thumbnail(asset["id"], _fake_request(), user=user, st=store)
    assert isinstance(resp, FileResponse)
    assert thumb.is_file()
    with Image.open(thumb) as im:
        assert im.format == "WEBP"
        assert max(im.size) <= 480

    # Subsequent conditional requests with matching ETag (strong or weak) return 304 without decoding.
    monkeypatch.setattr(
        storage.Image,
        "open",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("304 must not decode image")),
    )
    etag = f'"{asset["sha256"]}-480"'
    r_304 = main.thumbnail(asset["id"], _fake_request(headers={"If-None-Match": etag}), user=user, st=store)
    assert r_304.status_code == 304
    assert r_304.headers["etag"] == etag
    assert r_304.headers["cache-control"] == "private, max-age=86400, immutable"

    r_weak_304 = main.thumbnail(
        asset["id"], _fake_request(headers={"If-None-Match": f"W/{etag}"}), user=user, st=store
    )
    assert r_weak_304.status_code == 304


def test_delete_asset_file_removes_thumbnail_and_non_image_returns_404(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "data_dir", tmp_path)
    store = Store(f"sqlite:///{tmp_path / 'studio.db'}")
    user = {"id": "owner-1", "role": "admin"}
    proj = store.create("projects", user["id"], {"title": "p1"})

    img_asset = storage.save_asset(store, user["id"], proj["id"], _png_bytes(400, 300), "to-delete.png")
    thumb = storage.thumbnail_path(img_asset)
    assert storage.asset_path(img_asset).is_file()
    assert thumb.is_file()

    storage.delete_asset_file(img_asset)
    assert not storage.asset_path(img_asset).exists()
    assert not thumb.exists()

    mp4_bytes = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 32
    vid_asset = storage.save_asset(store, user["id"], proj["id"], mp4_bytes, "clip.mp4")
    with pytest.raises(APIError) as exc_info:
        main.thumbnail(vid_asset["id"], _fake_request(), user=user, st=store)
    assert exc_info.value.code == "THUMBNAIL_UNAVAILABLE"
    assert exc_info.value.status == 404


def test_security_context_preserves_custom_cache_control_and_defaults_others_to_no_store():
    async def next_no_cache(_req):
        return Response(b"{}", media_type="application/json")

    async def next_thumb(_req):
        return Response(
            b"webp",
            media_type="image/webp",
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    normal_resp = _drive_coro(main.security_context(_fake_request("/api/projects"), next_no_cache))
    assert normal_resp.headers["cache-control"] == "private, no-store"

    thumb_resp = _drive_coro(main.security_context(_fake_request("/api/assets/x/thumbnail"), next_thumb))
    assert thumb_resp.headers["cache-control"] == "private, max-age=86400, immutable"
