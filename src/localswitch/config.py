"""Global settings: one YAML file, every field optional."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .paths import atomic_write

log = logging.getLogger(__name__)

_STARTUP_RE = re.compile(r"^(none|last|[a-z0-9]+(-[a-z0-9]+)*)$")


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ready: bool = True
    loading: bool = True
    terminated: bool = True
    crashed: bool = True
    warnings: bool = True


class RetentionSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    requests_days: int = Field(90, ge=1)
    samples_raw_days: int = Field(7, ge=1)
    log_sessions: int = Field(50, ge=1)


class McpSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # How long a log download link handed to an agent works.
    download_link_minutes: int = Field(10, ge=1, le=1440)


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    listen_host: str = "127.0.0.1"
    listen_port: int = Field(8090, ge=1, le=65535)
    startup_profile: str = "none"
    drain_grace_s: float = Field(30, ge=0)
    term_timeout_s: float = Field(10, ge=0.1)
    vram_release_timeout_s: float = Field(20, ge=0)
    queue_timeout_s: float = Field(900, ge=1)
    auto_restart_on_crash: bool = True
    inject_usage: bool = True
    # Browser origins allowed to call the API (e.g. a web chat UI on another port). "*" allows any.
    allowed_origins: list[str] = Field(default_factory=list)
    # Which engine logs to keep per session: plain text (.log), JSON lines (.jsonl), or both. Read when a model loads.
    log_format: Literal["text", "structured", "both"] = "text"
    # Profile ids starred in the UI, shown in the tray menu.
    favourites: list[str] = Field(default_factory=list)
    notifications: NotificationSettings = NotificationSettings()
    retention: RetentionSettings = RetentionSettings()
    mcp: McpSettings = McpSettings()

    @field_validator("startup_profile")
    @classmethod
    def _startup(cls, v: str) -> str:
        v = (v or "none").strip()
        if not _STARTUP_RE.fullmatch(v):
            raise ValueError("startup_profile must be a profile id, 'last' or 'none'")
        return v

    @property
    def base_url(self) -> str:
        """The URL clients use: a wildcard listen address is reached through loopback."""
        host = {"0.0.0.0": "127.0.0.1", "": "127.0.0.1", "::": "::1"}.get(self.listen_host, self.listen_host)
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.listen_port}"


def load_settings(path: Path) -> tuple[Settings, str | None]:
    """Load settings; on a broken file fall back to defaults and return the error."""
    if not path.exists():
        return Settings(), None
    try:
        raw = yaml.safe_load(path.read_text()) or {}
        if not isinstance(raw, dict):
            raise ValueError("top level must be a mapping")
        return Settings.model_validate(raw), None
    except (OSError, yaml.YAMLError, ValueError, ValidationError) as e:
        log.error("invalid settings file %s: %s", path, e)
        return Settings(), f"{path}: {e}"


def save_settings(path: Path, settings: Settings) -> None:
    atomic_write(path, yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False))
