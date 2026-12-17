import os
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)
    database_url: str = "sqlite:///./data/studio.db"
    data_dir: Path = Path("./data")
    site_url: str = "http://localhost:8788"
    studio_admin_username: str = "admin"
    studio_password: str = ""
    encryption_key: str = ""
    session_secret: str = ""
    environment: str = "development"
    max_upload_bytes: int = 256 * 1024 * 1024
    studio_api_token: str = ""
    local_artifact_cache_max_mb: int = 0
    local_artifact_cache_target_mb: int | None = None
    local_artifact_cache_evict_interval_s: int = 60
    local_artifact_cache_min_age_s: int = 300
    local_artifact_orphan_grace_s: int = 3600
    local_artifact_cache_touch_throttle_s: int = 60
    local_drive_stream_max_concurrency: int = 8
    # Reserved for cache backfill. V1 streams Drive reads without repopulating the cache.
    local_artifact_cache_backfill_max_mb: int = 0

    public_share_drive_max_concurrency: int = 2
    public_share_drive_timeout_s: float = 3.0
    public_share_rate_limit_per_min: int = 60
    public_share_drive_ip_per_min: int = 12
    public_share_drive_token_per_min: int = 20
    public_share_drive_backfill_max_mb: int = 64
    public_share_drive_circuit_cooldown_s: int = 60
    public_share_drive_stream_max_seconds: int = 300

    @property
    def gpu_storage(self) -> str:
        # Match the scheduler's runtime switch, including offline mode.
        return os.getenv("GPU_STORAGE", "local").strip().lower()

    @model_validator(mode="after")
    def _clamp_cache_settings(self) -> "Settings":
        self.local_artifact_cache_max_mb = max(0, self.local_artifact_cache_max_mb)
        self.local_artifact_cache_evict_interval_s = max(5, self.local_artifact_cache_evict_interval_s)
        self.local_artifact_cache_min_age_s = max(0, self.local_artifact_cache_min_age_s)
        self.local_artifact_orphan_grace_s = max(0, self.local_artifact_orphan_grace_s)
        self.local_artifact_cache_touch_throttle_s = max(0, self.local_artifact_cache_touch_throttle_s)
        self.local_drive_stream_max_concurrency = max(1, self.local_drive_stream_max_concurrency)
        self.local_artifact_cache_backfill_max_mb = max(0, self.local_artifact_cache_backfill_max_mb)
        self.public_share_drive_max_concurrency = min(
            max(1, self.public_share_drive_max_concurrency), max(1, self.local_drive_stream_max_concurrency // 2)
        )
        self.public_share_drive_timeout_s = min(5.0, max(0.05, self.public_share_drive_timeout_s))
        self.public_share_rate_limit_per_min = min(1200, max(1, self.public_share_rate_limit_per_min))
        self.public_share_drive_ip_per_min = min(600, max(1, self.public_share_drive_ip_per_min))
        self.public_share_drive_token_per_min = min(600, max(1, self.public_share_drive_token_per_min))
        self.public_share_drive_backfill_max_mb = min(512, max(0, self.public_share_drive_backfill_max_mb))
        self.public_share_drive_circuit_cooldown_s = min(3600, max(1, self.public_share_drive_circuit_cooldown_s))
        self.public_share_drive_stream_max_seconds = min(1800, max(1, self.public_share_drive_stream_max_seconds))
        return self

    @property
    def effective_local_artifact_cache_target_mb(self) -> int:
        maximum = self.local_artifact_cache_max_mb
        if maximum <= 0:
            return 0
        target = self.local_artifact_cache_target_mb
        if target is None or target <= 0:
            return max(1, maximum * 4 // 5)
        return min(maximum, target)


if os.getenv("STUDIO_OFFLINE_TEST") == "1":
    from .offline import install
    install()
    settings = Settings(_env_file=None)
else:
    settings = Settings(_env_file=None) if os.getenv("ENVIRONMENT") == "offline-test" else Settings()
