"""Runtime configuration.

Everything is overridable through ``TVAGENT_*`` environment variables so the
same image can run against a different TV without a rebuild.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from . import __version__


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TVAGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- device -----------------------------------------------------------
    device_ip: str = "192.168.31.79"
    device_port: int = 5555
    adb_bin: str = "/opt/platform-tools/adb"
    adb_server_host: str = "127.0.0.1"
    adb_server_port: int = 5037

    # --- service ----------------------------------------------------------
    version: str = __version__
    listen_port: int = 8666
    data_dir: Path = Path("/data")
    api_token: str = ""
    log_level: str = "INFO"
    # Uploaded APKs are kept after a failed install for a second look; anything
    # older than this and not referenced by a queued job is removed.
    upload_ttl_hours: float = 24.0
    max_upload_mb: int = 512
    # Optional HH:MM (device local time). When set, the TV is put to sleep once
    # per day. It cannot wake it again: standby drops Wi-Fi and adb with it.
    sleep_at: str = ""

    # --- timing -----------------------------------------------------------
    probe_interval: float = 5.0
    probe_tcp_timeout: float = 2.0
    cmd_timeout: float = 10.0
    long_timeout: float = 90.0

    # --- logcat -----------------------------------------------------------
    logcat_enabled: bool = True
    # Filter and buffer selection matter more than file size here: the TV emits
    # ~30 MB/min at full verbosity, which is 44 GB/day. ``*:W`` over
    # main,system,crash lands around 3 MB/min and keeps what is worth reading.
    logcat_filter: str = "*:W"
    logcat_buffers: str = "main,system,crash"
    logcat_rotate_mb: int = 32
    # Hard cap on the whole archive directory. Rotating by file count lets disk
    # use follow log volume; a total quota keeps it predictable instead.
    logcat_total_mb: int = 256

    # --- updates ----------------------------------------------------------
    update_check_enabled: bool = True
    update_check_hours: float = 6.0
    # Optional. Anonymous GitHub API calls are capped at 60/hour per IP, which
    # is plenty for a handful of sources but leaves no headroom for retries.
    github_token: str = ""
    # Optional HTTP/HTTPS proxy and GitHub download mirror prefix for updates.
    http_proxy: str = ""
    github_mirror: str = ""
    # Block loopback, link-local and private IP sources by default (SSRF defense).
    allow_private_sources: bool = False

    # --- repair -----------------------------------------------------------
    # tvagent does not own the adb connection; the host does. Repair therefore
    # delegates to the host's tv_connect.sh over SSH rather than re-implementing
    # the mDNS dance inside this container.
    host_addr: str = "192.168.31.19"
    host_ssh_user: str = "root"
    host_ssh_key: str = "/ssh/id_tv"
    repair_script: str = "/opt/tvctl/tv_connect.sh"
    repair_timeout: float = 90.0
    # Optional host:port for Arcadia liveness probe in /api/diagnose. Empty skips it.
    arcadia_addr: str = "127.0.0.1:5678"
    # Optional webhook URL for high-value alerts (verifier left disabled, updates, repair failure).
    webhook_url: str = ""

    @property
    def serial(self) -> str:
        return f"{self.device_ip}:{self.device_port}"

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def logcat_dir(self) -> Path:
        return self.data_dir / "logcat"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def icons_dir(self) -> Path:
        return self.data_dir / "icons"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.upload_dir,
            self.logcat_dir,
            self.media_dir,
            self.icons_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
