"""Server-verified object manifests become private, idempotent gallery assets."""

import json
import math
import time

from PIL import Image

from app.config import settings
from app.storage import prewarm_thumbnail, validate_audio_magic

from .artifacts import ArtifactError, LocalArtifactStore


def verify_output(job, item):
    if not isinstance(item, dict) or (item.get("storage") or {}).get("provider") not in {"local", "mock"}:
        raise ArtifactError("unsupported output manifest storage")
    store = LocalArtifactStore(settings.data_dir / "assets" / "artifacts")
    verified, path = store.verify_manifest(item, job["owner_id"], job["execution_id"])
    # The scheduler saves only the verified descriptor. Carry across numeric probe
    # results, never arbitrary worker fields (in particular cloud/storage identity).
    meta = item.get("metadata")
    if verified["mime"].startswith("audio/") and isinstance(meta, dict):
        verified["metadata"] = {
            key: value for key, value in meta.items()
            if key in {"duration_seconds", "sample_rate", "channels"}
            and type(value) in (int, float) and 0 <= value < math.inf
        }
    return verified, path


def output_storage_metadata(metadata: dict, cloud: dict | None, *, mock: bool) -> dict:
    # Executor metadata must never supply a file or account for server-side Drive access.
    result = {
        key: value for key, value in metadata.items()
        if not key.startswith("drive_") and key not in {
            "cloud_record", "local_evicted_at", "eviction_protected", "source_job_eviction_ready",
        }
    }
    result.update(storage_provider="local", local_state="local_only")
    if cloud is not None:
        result["cloud_record"] = cloud
        if not mock and cloud.get("provider") == "drive":
            result.update(
                storage_provider="drive",
                drive_file_id=cloud["id"],
                drive_account_id=cloud.get("account_id"),
                # Upload audit only. Reads resolve the credential owner from current account records.
                drive_credential_owner_id=cloud.get("credential_owner_id"),
                drive_binding_version=1,
                drive_verified=True,
                drive_uploaded_at=cloud.get("uploaded_at") or time.time(),
                local_state="cached",
                local_evicted_at=None,
                eviction_protected=False,
            )
    return result


def commit_output(db, job, item, metadata, storage=None):
    verified, path = verify_output(job, item)
    with path.open("rb") as source:
        header = source.read(16)
    mime = verified["mime"]
    width = height = None
    if mime == 'application/json':
        read_diagnostic_report(job,item)
    if mime.startswith("image/"):
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            if Image.MIME.get(image.format) != mime:
                raise ArtifactError("artifact mime mismatch")
            width, height = image.size
    elif mime == "video/mp4" and header[4:8] != b"ftyp":
        raise ArtifactError("invalid mp4 artifact header")
    elif mime == "video/webm" and not header.startswith(b"\x1a\x45\xdf\xa3"):
        raise ArtifactError("invalid webm artifact header")
    elif mime.startswith("audio/"):
        if not validate_audio_magic(mime, header):
            raise ArtifactError(f"invalid {mime} artifact header")
        metadata = {**metadata, **verified.get("metadata", {})}
    aid = verified['artifact_id']
    existing = db.get('assets', aid, job['owner_id'])
    if existing:
        if existing.get('execution_id') != job['execution_id'] or existing.get('sha256') != verified['sha256']:
            raise ArtifactError('asset identity conflict')
        if storage is not None and not (existing.get('cloud_record') or {}).get('verified'):
            raise ArtifactError('existing asset lacks verified cloud persistence')
        return existing
    cloud = None
    if storage is not None:
        put_file = getattr(storage, 'put_file', None)
        if put_file is None:
            raise ArtifactError('configured storage does not support streamed files')
        cloud = put_file(f"outputs/{job['id']}/{job['execution_id']}/{verified['filename']}", path, mime)
        if (cloud.get('verified') is not True or cloud.get('sha256') != verified['sha256']
                or cloud.get('size') != verified['size_bytes']):
            raise ArtifactError('cloud file failed verified manifest checks')
    mock = job.get("provider", "mock") == "mock"
    metadata = output_storage_metadata(metadata, cloud, mock=mock)
    with db.dispatch_lock() as acquired:
        if not acquired:
            raise ArtifactError("asset commit busy; retry")
        existing = db.get("assets", aid, job["owner_id"])
        if existing:
            if (
                existing.get("execution_id") != job["execution_id"]
                or existing.get("sha256") != verified["sha256"]
            ):
                raise ArtifactError("asset identity conflict")
            return existing
        row = {
            **metadata,
            "filename": verified["filename"],
            "mime": mime,
            "size": verified["size_bytes"],
            "sha256": verified["sha256"],
            "storage_key": f"artifacts/{aid}.data",
            "object_key": aid,
            "upload_state": "verified",
            "verified_at": time.time(),
            "source_job_id": job["id"],
            "execution_id": job["execution_id"],
            "width": width,
            "height": height,
            "favorite": False,
            "mock": mock,
        }
        created = db.create("assets", job["owner_id"], row, project_id=job.get("project_id"), record_id=aid)
    if mime.startswith("image/"):
        prewarm_thumbnail(created)
    return created


def read_diagnostic_report(job,item):
    verified,path=verify_output(job,item)
    if verified['mime']!='application/json' or verified['size_bytes']>1024*1024:
        raise ArtifactError('diagnostic report must be JSON <=1MiB')
    if not ((job.get('snapshot') or {}).get('system_smoke') or job.get('prep') or (job.get('snapshot') or {}).get('prep')):
        raise ArtifactError('JSON output only allowed for diagnostic or prep jobs')
    with path.open(encoding='utf-8') as report:
        value=json.load(report)
    if not isinstance(value,dict):
        raise ArtifactError('diagnostic report must be an object')
    return value
