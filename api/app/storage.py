"""Private durable asset files; no executable uploads or user paths."""

import hashlib
import io
import mimetypes
import os
import re
import threading
import uuid
from pathlib import Path

from PIL import Image, ImageOps

from .config import settings

THUMBNAIL_MAX_EDGE = 480
THUMBNAIL_QUALITY = 80
THUMBNAIL_WEBP_METHOD = 2
_THUMB_SEMAPHORE = threading.BoundedSemaphore(2)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

ALLOWED = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "video/mp4",
    "video/webm",
    "audio/wav",
    "audio/mpeg",
}


def asset_path(asset):
    root = (settings.data_dir / "assets").resolve()
    key = asset.get("storage_key", "")
    path = (root / key).resolve()
    if not key or not path.is_relative_to(root) or path == root:
        raise ValueError("非法素材路径")
    return path


def thumbnail_path(asset: dict) -> Path:
    """Resolve the content-addressed WebP thumbnail path under DATA_DIR/assets/.thumbs."""
    thumbs_root = (settings.data_dir / "assets" / ".thumbs").resolve()
    raw_sha = str(asset.get("sha256") or "").lower()
    digest = (
        raw_sha
        if _SHA256_RE.fullmatch(raw_sha)
        else hashlib.sha256(str(asset.get("storage_key") or asset.get("id") or "").encode("utf-8")).hexdigest()
    )
    path = (thumbs_root / digest[:2] / f"{digest}-{THUMBNAIL_MAX_EDGE}.webp").resolve()
    if not path.is_relative_to(thumbs_root):
        raise ValueError("非法缩略图路径")
    return path


def ensure_thumbnail(asset: dict) -> Path:
    """Return a cached 480px WebP thumbnail, generating it safely with bounded decode concurrency."""
    thumb = thumbnail_path(asset)
    if thumb.is_file() and thumb.stat().st_size > 0:
        return thumb
    with _THUMB_SEMAPHORE:
        if thumb.is_file() and thumb.stat().st_size > 0:
            return thumb
        thumb.parent.mkdir(parents=True, exist_ok=True)
        tmp = thumb.with_name(f"{thumb.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with Image.open(asset_path(asset)) as opened:
                transposed = ImageOps.exif_transpose(opened)
                transposed.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE), Image.Resampling.LANCZOS)
                mode = "RGBA" if transposed.mode in ("RGBA", "LA") else "RGB"
                converted = transposed if transposed.mode == mode else transposed.convert(mode)
                converted.save(tmp, format="WEBP", quality=THUMBNAIL_QUALITY, method=THUMBNAIL_WEBP_METHOD)
            os.replace(tmp, thumb)
        finally:
            tmp.unlink(missing_ok=True)
    return thumb


def save_asset(store, owner_id, project_id, content, filename, source_job_id=None, metadata=None):
    if not content or len(content) > settings.max_upload_bytes:
        raise ValueError("文件为空或超过大小限制")
    name = re.sub(r"[^\w.()\-\u4e00-\u9fff ]+", "_", Path(filename).name).strip(" .")[:140] or "file.bin"
    mime = mimetypes.guess_type(name)[0]
    if mime not in ALLOWED:
        if mime != "application/json" or not (metadata or {}).get("system_smoke"):
            raise ValueError("不支持的素材类型")
        __import__("json").loads(content)  # Diagnostic JSON only from the trusted CUDA executor.
    width = height = None
    if mime.startswith("image/"):
        with Image.open(io.BytesIO(content)) as im:
            im.verify()
        with Image.open(io.BytesIO(content)) as im:
            width, height = im.size
            if Image.MIME.get(im.format) != mime:
                raise ValueError("图片扩展名与内容不符")
    elif mime == "video/mp4" and content[4:8] != b"ftyp":
        raise ValueError("MP4内容无效")
    elif mime == "video/webm" and not content.startswith(b"\x1a\x45\xdf\xa3"):
        raise ValueError("WebM内容无效")
    elif mime == "audio/wav" and not (content[:4] == b"RIFF" and content[8:12] == b"WAVE"):
        raise ValueError("WAV内容无效")
    elif mime == "audio/mpeg" and not (
        content.startswith(b"ID3") or content[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    ):
        raise ValueError("MP3内容无效")
    key = f"{owner_id}/{project_id}/{uuid.uuid4().hex}-{name}"
    row = {
        "filename": name,
        "mime": mime,
        "storage_key": key,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "width": width,
        "height": height,
        "favorite": False,
        "source_job_id": source_job_id,
    }
    for k, v in (metadata or {}).items():
        if k not in row and k not in {"id", "owner_id", "project_id"}:
            row[k] = v
    target = asset_path(row)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".partial")
    tmp.write_bytes(content)
    tmp.replace(target)
    if hashlib.sha256(target.read_bytes()).hexdigest() != row["sha256"]:
        raise OSError("素材落盘校验失败")
    created = store.create("assets", owner_id, row, project_id=project_id)
    if mime.startswith("image/"):
        try:
            ensure_thumbnail(created)
        except Exception:  # noqa: BLE001 - lazy fallback still works if pre-generation fails
            pass
    return created


def sanitize_asset_filename(raw_name: str, current_filename: str, mime: str) -> str:
    """Normalize a user-provided display filename while preserving the asset's media type."""
    if not isinstance(raw_name, str):
        raise ValueError("文件名必须为字符串")
    cleaned = re.sub(r"[^\w.()\-\u4e00-\u9fff ]+", "_", Path(raw_name.strip()).name).strip(" .")[:140]
    if not cleaned:
        raise ValueError("文件名不能为空")
    orig_ext = Path(current_filename or "").suffix.lower()
    if not orig_ext:
        orig_ext = (mimetypes.guess_extension(mime) or "").lower()
        if orig_ext == ".jpe":
            orig_ext = ".jpg"
    guessed = mimetypes.guess_type(cleaned)[0]
    if guessed == mime:
        return cleaned
    if guessed is None:
        if orig_ext:
            stem = cleaned[: max(1, 140 - len(orig_ext))].rstrip(" .")
            if not stem:
                raise ValueError("文件名不能为空")
            return f"{stem}{orig_ext}"
        return cleaned
    raise ValueError("文件扩展名需与原素材类型一致")


def read_asset(asset):
    return asset_path(asset).read_bytes()


def delete_asset_file(asset):
    asset_path(asset).unlink(missing_ok=True)
    try:
        thumbnail_path(asset).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
