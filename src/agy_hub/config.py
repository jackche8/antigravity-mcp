"""Explicit runtime configuration (only entrypoints read environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4319
DEFAULT_DATA_DIR_NAME = ".local/share/agy-hub"


@dataclass(frozen=True)
class HubConfig:
    """Immutable configuration injected into Daemon, MCP bridge, and CLI."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    data_dir: Path = Path.home() / DEFAULT_DATA_DIR_NAME
    global_gemini_dir: Path = Path.home() / ".gemini"
    agy_bin: str = "agy"
    default_wait_timeout_sec: float = 120.0
    max_wait_timeout_sec: float = 3600.0
    control_rpc_timeout_sec: float = 30.0
    cancel_grace_timeout_sec: float = 5.0
    models_cache_ttl_sec: float = 300.0
    hub_url_override: str | None = None

    @property
    def hub_url(self) -> str:
        if self.hub_url_override:
            return self.hub_url_override.rstrip("/")
        return f"http://{self.host}:{self.port}"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "profiles"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "tmp" / "uploads"

    @classmethod
    def from_env(
        cls,
        *,
        host: str | None = None,
        port: int | None = None,
        data_dir: Path | None = None,
        global_gemini_dir: Path | None = None,
        agy_bin: str | None = None,
        hub_url: str | None = None,
    ) -> HubConfig:
        """Build HubConfig from explicit overrides falling back to AGY_HUB_* env vars."""
        resolved_host = host or os.environ.get("AGY_HUB_HOST") or DEFAULT_HOST
        raw_port = os.environ.get("AGY_HUB_PORT")
        resolved_port = port if port is not None else (int(raw_port) if raw_port else DEFAULT_PORT)

        raw_data_dir = os.environ.get("AGY_HUB_DATA_DIR")
        resolved_data_dir = (
            data_dir
            if data_dir is not None
            else (
                Path(raw_data_dir).expanduser()
                if raw_data_dir
                else Path.home() / DEFAULT_DATA_DIR_NAME
            )
        )

        raw_gemini = os.environ.get("AGY_GEMINI_DIR")
        resolved_gemini = (
            global_gemini_dir
            if global_gemini_dir is not None
            else (Path(raw_gemini).expanduser() if raw_gemini else Path.home() / ".gemini")
        )

        resolved_agy_bin = agy_bin or os.environ.get("AGY_BIN") or "agy"
        resolved_hub_url = hub_url or os.environ.get("AGY_HUB_URL") or None

        return cls(
            host=resolved_host,
            port=resolved_port,
            data_dir=resolved_data_dir,
            global_gemini_dir=resolved_gemini,
            agy_bin=resolved_agy_bin,
            hub_url_override=resolved_hub_url,
        )
