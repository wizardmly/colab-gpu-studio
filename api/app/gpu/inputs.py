"""Reference images: a parameter of type "image" carries an asset id; the file ships inside the job snapshot."""

from __future__ import annotations

import base64
import hashlib
import io
from collections.abc import Mapping
from contextlib import ExitStack

from PIL import Image, ImageOps

from ..common import APIError
from ..storage import asset_path, open_asset_file, touch_asset_lru

# All files travel base64-twice inside the one execute_code string; a 0.9 MB PNG made Colab answer
# "service unavailable", a 100 KB JPEG worked. So every image is re-encoded as JPEG and the total is capped.
MAX_TOTAL_BYTES = 400 * 1024
DEFAULT_MAX_EDGE = 1088


def _jpeg(source, max_edge: int) -> bytes:
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
    image.thumbnail((max_edge, max_edge), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


def resolve_input_images(own_asset, project_id: str, manifest: dict, params: dict, repo=None) -> tuple[dict, list[dict]]:
    """Swap asset ids for the file names ComfyUI will see; return (params, files to ship)."""
    resolved, files = dict(params), []
    raw_params = manifest.get("parameters")
    if isinstance(raw_params, Mapping):
        param_items = raw_params.items()
    elif isinstance(raw_params, list):
        param_items = [
            (item.get("name", item.get("parameter", item.get("id", item.get("key")))), item)
            for item in raw_params
            if isinstance(item, Mapping)
        ]
    else:
        param_items = ()
    for name, spec in param_items:
        if not name or not isinstance(spec, Mapping) or str(spec.get("type") or "").lower() != "image":
            continue
        raw = params.get(name)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if spec.get("required") is not False:
                label = str(spec.get("label") or name)
                raise APIError("VALIDATION_ERROR", f"请先选择或上传必填图片：{label}", 422)
            continue
        asset_id = raw.strip() if isinstance(raw, str) else raw
        asset = own_asset(asset_id)
        item = {"asset_id": asset_id, "filename": f"input_{name}.jpg", "max_edge": spec.get("max_edge", DEFAULT_MAX_EDGE)}
        resolved[name] = item["filename"]
        files.append(_encode_image(asset, project_id, item, repo))
    _check_size(files)
    return resolved, files


def validate_input_asset(asset, project_id):
    if not asset:
        raise APIError("INPUT_ASSET_MISSING", "参考图已删除或不可用，请重新选择参考图", 404)
    if asset.get("project_id") != project_id:
        raise APIError("ASSET_PROJECT_MISMATCH", "参考素材不属于当前项目")
    if asset.get("mime") not in ("image/png", "image/jpeg", "image/webp"):
        raise APIError("VALIDATION_ERROR", "参考图只接受 PNG/JPEG/WebP 图片")


def _encode_image(asset, project_id, item, repo=None):
    validate_input_asset(asset, project_id)
    source_hash = None

    def check_hash(sha256):
        nonlocal source_hash
        if item.get("asset_sha256", sha256) != sha256:
            raise APIError("INPUT_ASSET_CHANGED", "参考图内容已变更，请重新选择参考图", 409)
        source_hash = sha256

    with ExitStack() as stack:
        try:
            source = stack.enter_context(open_asset_file(
                asset, repo, max_bytes=32 * 1024**2, check_drive_sha256=check_hash,
            ))
        except (FileNotFoundError, APIError) as exc:
            if isinstance(exc, FileNotFoundError) or exc.code == "ASSET_FILE_MISSING":
                raise APIError("INPUT_ASSET_MISSING", "参考图文件已删除，请重新选择参考图", 404) from None
            if exc.code == "INPUT_ASSET_CHANGED":
                raise
            raise APIError(
                "INPUT_ASSET_DRIVE_UNAVAILABLE", f"无法从 Google Drive 读取参考图。{exc.message}", 409, exc.retryable
            ) from None
        if source_hash is None:
            touch_asset_lru(asset_path(asset))
            check_hash(hashlib.file_digest(source, "sha256").hexdigest())
            source.seek(0)
        content = _jpeg(source, item.get("max_edge", DEFAULT_MAX_EDGE))
    return {
        **item, "asset_sha256": source_hash, "mime": "image/jpeg", "bytes": len(content),
        "content_b64": base64.b64encode(content).decode("ascii"),
    }


def _check_size(files):
    if sum(f["bytes"] if "bytes" in f else len(base64.b64decode(f["content_b64"])) for f in files) > MAX_TOTAL_BYTES:
        raise APIError("VALIDATION_ERROR", "参考图压缩后仍超过 400KB（随启动代码发送的上限），请少选几张或换小图")


def compact_input_files(snapshot):
    """Legacy inline images without a source id must remain usable."""
    if not isinstance(snapshot, dict):
        return
    for item in snapshot.get("input_files") or ():
        if isinstance(item, dict) and item.get("asset_id") and "content_b64" in item:
            del item["content_b64"]
            item["compacted"] = True


def restore_input_files(snapshot, project_id, own_asset, repo=None):
    if not isinstance(snapshot, dict):
        return
    files = snapshot.get("input_files") or []
    restored = False
    for index, item in enumerate(files):
        if not isinstance(item, dict) or "content_b64" in item or not item.get("asset_id"):
            continue
        files[index] = _encode_image(own_asset(item["asset_id"]), project_id, item, repo)
        files[index].pop("compacted", None)
        restored = True
    if restored:
        _check_size(files)
