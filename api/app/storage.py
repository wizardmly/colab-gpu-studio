"""Private durable asset files; no executable uploads or user paths."""

import hashlib
import io
import json
import mimetypes
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from PIL import Image, ImageOps

from .common import APIError
from .config import settings
from .users import SUPER_ADMIN_ID, is_registered_user

THUMBNAIL_MAX_EDGE = 480
THUMBNAIL_QUALITY = 80
THUMBNAIL_WEBP_METHOD = 2
_THUMB_SEMAPHORE = threading.BoundedSemaphore(2)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

mimetypes.add_type("audio/flac", ".flac")
_AUDIO_MIME = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac"}

ALLOWED = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "video/mp4",
    "video/webm",
    *_AUDIO_MIME.values(),
}


def guess_media_mime(filename: str) -> str | None:
    # OS MIME databases disagree on WAV and FLAC, and can omit them entirely.
    suffix = Path(filename).suffix.lower()
    if not suffix:
        return None
    audio = _AUDIO_MIME.get(suffix)
    if audio:
        return audio
    mime = mimetypes.guess_type(filename)[0]
    return "audio/flac" if mime == "audio/x-flac" else mime


def validate_audio_magic(mime: str, header: bytes) -> bool:
    if mime == "audio/mpeg":
        return header.startswith(b"ID3") or (
            len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0
            and header[1] & 0x18 != 0x08  # reserved MPEG version
            and header[1] & 0x06 != 0  # reserved layer
        )
    if mime == "audio/wav":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    if mime == "audio/flac":
        return header.startswith(b"fLaC")
    return False


@dataclass(frozen=True)
class DriveBinding:
    drive_file_id: str
    drive_account_id: str | None
    credential_owner_id: str
    sha256: str
    size: int
    mime: str
    storage_key: str


def resolve_asset_drive_binding(repo, asset: dict, *, raise_disconnected: bool = False) -> DriveBinding | None:
    """Resolve a verified, owner-scoped backup without consulting current compute delegation."""
    owner = asset.get("owner_id")
    cloud = asset.get("cloud_record") or {}
    if not isinstance(owner, str) or not owner or not isinstance(cloud, dict):
        return None
    if cloud.get("verified") is not True and asset.get("drive_verified") is not True:
        return None
    file_id = asset.get("drive_file_id") or cloud.get("id")
    sha = asset.get("sha256")
    if (
        not isinstance(file_id, str) or not file_id.strip() or cloud.get("id", file_id) != file_id
        or not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha) or cloud.get("sha256") != sha
    ):
        return None
    size = asset.get("size")
    remote_size = cloud.get("size", size)
    if any(type(value) not in (int, str) for value in (size, remote_size)):
        return None
    try:
        size = int(size)
        if size <= 0 or int(remote_size) != size:
            return None
    except ValueError:
        return None

    if "drive_binding_version" in asset:
        if type(asset["drive_binding_version"]) is not int or asset["drive_binding_version"] != 1:
            return None
        account_id = asset.get("drive_account_id")
        if cloud.get("account_id", account_id) != account_id:
            return None
    else:
        # A missing account_id on a verified legacy row denotes the default slot.
        matches = set()
        for row in repo.list("files", owner, states={"verified"}):
            if (
                row.get("owner_id") != owner or row.get("kind") != "drive_file"
                or row.get("state") != "verified" or row.get("sha256") != sha
                or file_id not in (row.get("remote_id"), row.get("remote_file_id"))
            ):
                continue
            account_id = row.get("account_id")
            if account_id is not None and not isinstance(account_id, str):
                return None
            matches.add(account_id)
        if len(matches) != 1:
            return None
        account_id = matches.pop()

    credential_owner = owner
    if account_id is not None:
        if not isinstance(account_id, str) or not account_id.strip():
            return None
        account = repo.get("accounts", account_id, owner)
        if not account and owner != SUPER_ADMIN_ID:
            if not is_registered_user(repo, owner):
                return None
            credential_owner = SUPER_ADMIN_ID
            account = repo.get("accounts", account_id, credential_owner)
        if not account or account.get("removed") or account.get("disconnecting"):
            if raise_disconnected:
                raise drive_disconnected()
            return None

    return DriveBinding(
        drive_file_id=file_id,
        drive_account_id=account_id,
        credential_owner_id=credential_owner,
        sha256=sha,
        size=size,
        mime=asset.get("mime") or "application/octet-stream",
        storage_key=asset.get("storage_key") or "",
    )


def touch_asset_lru(path: Path, *, throttle_s: int | None = None) -> bool:
    if throttle_s is None:
        throttle_s = settings.local_artifact_cache_touch_throttle_s
    try:
        now = time.time()
        if now - path.stat().st_mtime < max(0, throttle_s):
            return False
        os.utime(path, (now, now))
        return True
    except OSError:
        return False


def asset_path(asset):
    root = settings.data_dir.resolve() / "assets"
    key = asset.get("storage_key")
    if not isinstance(key, str) or not key or Path(key).anchor or ".." in Path(key).parts:
        raise ValueError("非法素材路径")
    path = root / key
    if path == root or path.resolve() != path:
        raise ValueError("非法素材路径")
    return path


def thumbnail_path(asset: dict) -> Path:
    """Resolve the content-addressed WebP thumbnail path under DATA_DIR/assets/.thumbs."""
    thumbs_root = settings.data_dir.resolve() / "assets" / ".thumbs"
    raw_sha = str(asset.get("sha256") or "").lower()
    digest = (
        raw_sha
        if _SHA256_RE.fullmatch(raw_sha)
        else hashlib.sha256(str(asset.get("storage_key") or asset.get("id") or "").encode("utf-8")).hexdigest()
    )
    path = thumbs_root / digest[:2] / f"{digest}-{THUMBNAIL_MAX_EDGE}.webp"
    if path.resolve() != path:
        raise ValueError("非法缩略图路径")
    return path


def drive_disconnected() -> APIError:
    return APIError("DRIVE_ACCOUNT_DISCONNECTED", "该作品备份所在的 Google 账号已断开连接，请重新授权原账号后再查看", 409)


def missing_asset() -> APIError:
    return APIError("ASSET_FILE_MISSING", "该作品的本地文件已不存在且未开启云盘备份", 404)


@contextmanager
def open_asset_file(
    asset: dict, repo=None, *, max_bytes: int | None = None, check_drive_sha256: Callable[[str], None] | None = None,
):
    """Pin a local file or a private, verified temporary copy for a synchronous reader."""
    if asset.get("local_state") != "evicted":
        path = asset_path(asset)
        try:
            source = path.open("rb")
        except FileNotFoundError:
            if repo is None:
                raise
        else:
            with source:
                yield source
            return
    from .gpu import drive

    binding = resolve_asset_drive_binding(repo, asset, raise_disconnected=True) if repo else None
    if not binding:
        raise missing_asset()
    if check_drive_sha256 is not None:
        check_drive_sha256(binding.sha256)
    with tempfile.TemporaryFile(dir=settings.data_dir) as source:
        drive.download_verified(repo, binding, source, max_bytes=max_bytes)
        source.seek(0)
        yield source


def ensure_thumbnail(asset: dict, repo=None) -> Path:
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
            with open_asset_file(asset, repo, max_bytes=50 * 1024**2) as source, Image.open(source) as opened:
                transposed = ImageOps.exif_transpose(opened)
                transposed.thumbnail((THUMBNAIL_MAX_EDGE, THUMBNAIL_MAX_EDGE), Image.Resampling.LANCZOS)
                mode = "RGBA" if transposed.mode in ("RGBA", "LA") else "RGB"
                converted = transposed if transposed.mode == mode else transposed.convert(mode)
                converted.save(tmp, format="WEBP", quality=THUMBNAIL_QUALITY, method=THUMBNAIL_WEBP_METHOD)
            os.replace(tmp, thumb)
        finally:
            tmp.unlink(missing_ok=True)
    return thumb


def prewarm_thumbnail(asset: dict) -> None:
    if asset["mime"].startswith("image/"):
        try:
            ensure_thumbnail(asset)
        except Exception:  # Lazy generation can retry without failing the asset commit.
            pass


def save_asset(store, owner_id, project_id, content, filename, source_job_id=None, metadata=None):
    """Compatibility entry point for trusted in-memory executor outputs."""
    if not content or len(content) > settings.max_upload_bytes:
        raise ValueError("文件为空或超过大小限制")
    with io.BytesIO(content) as source:
        return save_asset_stream(store, owner_id, project_id, source, filename, source_job_id, metadata)


def _validate_upload(path: Path, mime: str, header: bytes):
    if mime.startswith("image/"):
        try:
            with Image.open(path) as im:
                if Image.MIME.get(im.format) != mime:
                    raise ValueError("图片扩展名与内容不符")
                size = im.size
                im.verify()
                return size
        except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ValueError("图片内容无效") from exc
    if mime == "video/mp4" and header[4:8] != b"ftyp":
        raise ValueError("MP4内容无效")
    if mime == "video/webm" and not header.startswith(b"\x1a\x45\xdf\xa3"):
        raise ValueError("WebM内容无效")
    if mime.startswith("audio/") and not validate_audio_magic(mime, header):
        raise ValueError("音频扩展名与内容不符")
    if mime == "application/json":  # Diagnostic JSON only from the trusted CUDA executor.
        with path.open("rb") as stream:
            json.load(stream)
    return None, None


def save_asset_stream(store, owner_id, project_id, source: BinaryIO, filename, source_job_id=None, metadata=None):
    """Copy a spooled multipart file to private storage without buffering the whole upload."""
    name = re.sub(r"[^\w.()\-\u4e00-\u9fff ]+", "_", Path(filename).name).strip(" .")[:140] or "file.bin"
    mime = guess_media_mime(name)
    if mime not in ALLOWED and not (mime == "application/json" and (metadata or {}).get("system_smoke")):
        raise ValueError("不支持的素材类型")
    key = f"{owner_id}/{project_id}/{uuid.uuid4().hex}-{name}"
    target = asset_path({"storage_key": key})
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".partial")
    size, header, digest = 0, b"", hashlib.sha256()
    limit = settings.max_upload_bytes
    try:
        with tmp.open("xb") as out:
            while chunk := source.read(min(1024 * 1024, limit - size + 1)):
                size += len(chunk)
                if size > limit:
                    raise APIError("PAYLOAD_TOO_LARGE", "文件超过大小限制", 413)
                if len(header) < 16:
                    header += chunk[:16 - len(header)]
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise ValueError("文件为空或超过大小限制")
        width, height = _validate_upload(tmp, mime, header)
        with tmp.open("rb") as saved:
            if hashlib.file_digest(saved, "sha256").digest() != digest.digest():
                raise OSError("素材落盘校验失败")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    row = {
        "filename": name,
        "mime": mime,
        "storage_key": key,
        "size": size,
        "sha256": digest.hexdigest(),
        "width": width,
        "height": height,
        "favorite": False,
        "source_job_id": source_job_id,
    }
    for k, v in (metadata or {}).items():
        if k not in row and k not in {"id", "owner_id", "project_id", "source_job_eviction_ready"}:
            row[k] = v
    row.setdefault("storage_provider", "local")
    row.setdefault("local_state", "local_only")
    try:
        created = store.create("assets", owner_id, row, project_id=project_id)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    prewarm_thumbnail(created)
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
    guessed = guess_media_mime(cleaned)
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


def delete_asset_file(asset):
    path = asset_path(asset)
    path.unlink(missing_ok=True)
    if path.parent == settings.data_dir.resolve() / "assets" / "artifacts" and re.fullmatch(
        r"[0-9a-f]{32}\.data", path.name
    ):
        for suffix in (".json", ".tmp"):
            path.with_suffix(suffix).unlink(missing_ok=True)
    try:
        thumbnail_path(asset).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
