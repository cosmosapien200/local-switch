"""Filesystem locations, following the XDG base directory spec."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP = "localswitch"


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var, "").strip()
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / default


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    data_dir: Path
    state_dir: Path
    runtime_dir: Path

    @classmethod
    def from_env(cls) -> "Paths":
        runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        runtime_dir = Path(runtime) if runtime and os.path.isabs(runtime) else Path("/tmp") / f"{APP}-{os.getuid()}"
        return cls(
            config_dir=_xdg("XDG_CONFIG_HOME", ".config") / APP,
            data_dir=_xdg("XDG_DATA_HOME", ".local/share") / APP,
            state_dir=_xdg("XDG_STATE_HOME", ".local/state") / APP,
            runtime_dir=runtime_dir,
        )

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    @property
    def profiles_dir(self) -> Path:
        return self.config_dir / "profiles"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "localswitch.db"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def lock_file(self) -> Path:
        return self.runtime_dir / "localswitch.lock"

    def ensure(self) -> None:
        for d in (self.config_dir, self.profiles_dir, self.data_dir, self.logs_dir, self.state_dir, self.runtime_dir):
            d.mkdir(parents=True, exist_ok=True)


def atomic_write(path: Path, data: str | bytes) -> None:
    """Write a file so readers never see a half-written version."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(tmp, mode) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
