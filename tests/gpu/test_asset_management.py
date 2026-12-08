"""Direct unit tests for asset rename and batch-delete management endpoints."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from app.common import APIError
from app.db import Store
from app.main import batch_delete_assets, favorite_asset
from app.storage import asset_path, sanitize_asset_filename, save_asset
from PIL import Image


def _fake_request():
    return SimpleNamespace(state=SimpleNamespace(request_id="req-asset-mgmt"))


def _png_bytes(color: str = "#336699") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def test_sanitize_asset_filename_preserves_extension_and_blocks_mismatch():
    assert sanitize_asset_filename("陆雪琪正面", "body_plate_01.png", "image/png") == "陆雪琪正面.png"
    assert sanitize_asset_filename("陆雪琪正面.png", "body_plate_01.png", "image/png") == "陆雪琪正面.png"
    assert sanitize_asset_filename("版型.v2", "body.png", "image/png") == "版型.v2.png"
    assert sanitize_asset_filename("portrait.jpg", "IMG_001.jpeg", "image/jpeg") == "portrait.jpg"
    assert sanitize_asset_filename("../../etc/passwd", "body.png", "image/png") == "passwd.png"

    with pytest.raises(ValueError, match="扩展名"):
        sanitize_asset_filename("evil.html", "body.png", "image/png")
    with pytest.raises(ValueError, match="不能为空"):
        sanitize_asset_filename("   ...  ", "body.png", "image/png")


def test_patch_asset_supports_rename_and_favorite(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'assets.db'}")
    owner = {"id": "user-1", "role": "admin"}
    project = store.create("projects", owner["id"], {"title": "P1"})
    created = save_asset(store, owner["id"], project["id"], _png_bytes(), "raw_upload.png")

    renamed = favorite_asset(created["id"], {"filename": "人物正面参考"}, _fake_request(), user=owner, st=store)
    assert renamed.status_code == 200
    assert store.get("assets", created["id"], owner["id"])["filename"] == "人物正面参考.png"

    fav = favorite_asset(created["id"], {"favorite": True}, _fake_request(), user=owner, st=store)
    assert fav.status_code == 200
    row = store.get("assets", created["id"], owner["id"])
    assert row["favorite"] is True
    assert row["filename"] == "人物正面参考.png"

    with pytest.raises(APIError) as bad_ext:
        favorite_asset(created["id"], {"filename": "script.js"}, _fake_request(), user=owner, st=store)
    assert bad_ext.value.status == 422


def test_batch_delete_assets_removes_files_and_enforces_ownership(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'batch.db'}")
    user_a = {"id": "user-a", "role": "user"}
    user_b = {"id": "user-b", "role": "user"}
    proj_a = store.create("projects", user_a["id"], {"title": "A"})
    proj_b = store.create("projects", user_b["id"], {"title": "B"})

    a1 = save_asset(store, user_a["id"], proj_a["id"], _png_bytes("#111111"), "a1.png")
    a2 = save_asset(store, user_a["id"], proj_a["id"], _png_bytes("#222222"), "a2.png")
    b1 = save_asset(store, user_b["id"], proj_b["id"], _png_bytes("#333333"), "b1.png")

    # Cross-owner batch delete must fail BEFORE deleting any owned asset!
    with pytest.raises(APIError) as denied:
        batch_delete_assets({"asset_ids": [a1["id"], b1["id"]]}, _fake_request(), user=user_a, st=store)
    assert denied.value.status == 404
    assert store.get("assets", a1["id"], user_a["id"]) is not None
    assert asset_path(a1).exists()

    # Valid batch delete removes both DB rows and disk files cleanly (and deduplicates IDs).
    resp = batch_delete_assets(
        {"asset_ids": [a1["id"], a2["id"], a1["id"]]}, _fake_request(), user=user_a, st=store
    )
    assert resp.status_code == 200
    assert store.get("assets", a1["id"], user_a["id"]) is None
    assert store.get("assets", a2["id"], user_a["id"]) is None
    assert not asset_path(a1).exists()
    assert not asset_path(a2).exists()
    assert store.get("assets", b1["id"], user_b["id"]) is not None
    assert asset_path(b1).exists()
