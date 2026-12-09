"""Reference images: a parameter of type "image" carries an asset id; the file ships inside the job snapshot."""

from __future__ import annotations

import base64
import io
from collections.abc import Mapping

from PIL import Image

from ..common import APIError

# All files travel base64-twice inside the one execute_code string; a 0.9 MB PNG made Colab answer
# "service unavailable", a 100 KB JPEG worked. So every image is re-encoded as JPEG and the total is capped.
MAX_TOTAL_BYTES = 400 * 1024
DEFAULT_MAX_EDGE = 1088


def _jpeg(data: bytes, max_edge: int) -> bytes:
    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.thumbnail((max_edge, max_edge), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


def resolve_input_images(own_asset, project_id: str, manifest: dict, params: dict) -> tuple[dict, list[dict]]:
    """Swap asset ids for the file names ComfyUI will see; return (params, files to ship)."""
    from ..storage import asset_path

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
        if asset.get("project_id") != project_id:
            raise APIError("ASSET_PROJECT_MISMATCH", "参考素材不属于当前项目")
        if asset.get("mime") not in ("image/png", "image/jpeg", "image/webp"):
            raise APIError("VALIDATION_ERROR", f"参数 {name} 只接受 PNG/JPEG/WebP 图片")
        filename = f"input_{name}.jpg"
        resolved[name] = filename
        files.append({"filename": filename, "content": _jpeg(asset_path(asset).read_bytes(), spec.get("max_edge", DEFAULT_MAX_EDGE))})
    if sum(len(f["content"]) for f in files) > MAX_TOTAL_BYTES:
        raise APIError("VALIDATION_ERROR", "参考图压缩后仍超过 400KB（随启动代码发送的上限），请少选几张或换小图")
    for f in files:
        f["content_b64"] = base64.b64encode(f.pop("content")).decode("ascii")
    return resolved, files
