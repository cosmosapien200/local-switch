"""Profiles: a launch command plus the endpoint it serves on. One YAML file each."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .paths import atomic_write

log = logging.getLogger(__name__)

ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
RESERVED_IDS = {"none", "last"}
SHELL_WORDS = {"exec", "env", "cd", "source", ".", "nice", "taskset", "numactl", "time", "export", "set"}


def _bash() -> str:
    default = "/bin/bash"
    return default if os.path.exists(default) else shutil.which("bash") or default   # NixOS has no /bin/bash


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    provider: Literal["llama.cpp", "strata"]
    command: str = Field(min_length=1)
    endpoint: str
    health: str | None = None
    upstream_model: str | None = None
    load_timeout_s: float = Field(600, gt=0)
    # What /api/show (Ollama-style discovery) reports for this profile.
    context: int | None = Field(None, gt=0)
    tools: bool = True
    vision: bool = False
    video: bool = False     # video_url parts are turned into frames (needs vision)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.fullmatch(v):
            raise ValueError("id must be lowercase letters, digits and single dashes (e.g. qwen-coder-128k)")
        if v in RESERVED_IDS:
            raise ValueError(f"'{v}' is reserved")
        return v

    @field_validator("name", "command")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("endpoint must be an http(s) URL such as http://127.0.0.1:8101/v1")
        try:
            parts.port
        except ValueError as e:
            raise ValueError(f"bad port in endpoint: {e}") from None
        if parts.query or parts.fragment:
            raise ValueError("endpoint must not contain a query or fragment")
        return v

    @field_validator("health")
    @classmethod
    def _health(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if v.startswith("/"):
            return v
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("health must be an http(s) URL or a path starting with '/'")
        return v

    # ---- derived values -------------------------------------------------
    @property
    def origin(self) -> str:
        p = urlsplit(self.endpoint)
        return f"{p.scheme}://{p.netloc}"

    @property
    def host(self) -> str:
        return urlsplit(self.endpoint).hostname or "127.0.0.1"

    @property
    def port(self) -> int:
        p = urlsplit(self.endpoint)
        return p.port or (443 if p.scheme == "https" else 80)

    @property
    def health_url(self) -> str:
        if self.health:
            return self.origin + self.health if self.health.startswith("/") else self.health
        if self.provider == "llama.cpp":
            return self.origin + "/health"
        return self.endpoint + "/models"

    @property
    def models_url(self) -> str:
        return self.endpoint + "/models"

    def upstream_url(self, path: str) -> str:
        """`path` is relative to the endpoint, e.g. '/chat/completions'."""
        return self.endpoint + path

    def script_path(self) -> Path | None:
        """If the command is just a path to a script, return it (expanded)."""
        try:
            tokens = shlex.split(self.command)
        except ValueError:
            return None
        if len(tokens) == 1 and ("/" in tokens[0] or tokens[0].startswith("~")):
            return Path(os.path.expandvars(os.path.expanduser(tokens[0])))
        return None

    @staticmethod
    def _has_shebang(path: Path) -> bool:
        try:
            with open(path, "rb") as f:
                return f.read(2) == b"#!"
        except OSError:
            return False

    def argv(self) -> list[str]:
        script = self.script_path()
        if script is not None:
            # The executable bit is not enough: a script without a '#!' line fails
            # with ENOEXEC when exec'd directly, so run it with bash instead.
            if os.access(script, os.X_OK) and self._has_shebang(script):
                return [str(script)]
            return [_bash(), str(script)]
        return [_bash(), "-c", self.command]

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        defaults = Profile.model_fields
        for key in ("load_timeout_s", "tools", "vision", "video"):
            if data.get(key) == defaults[key].default:
                data.pop(key)
        return yaml.dump(data, Dumper=_BlockDumper, sort_keys=False, allow_unicode=True, width=1000)


class _BlockDumper(yaml.SafeDumper):
    pass


def _str_representer(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    if "\n" in value:
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_BlockDumper.add_representer(str, _str_representer)


@dataclass
class Check:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def check_profile(p: Profile, others: dict[str, Profile], app_port: int | None = None) -> Check:
    """Checks that need more than the profile itself: uniqueness, ports, script paths.

    Profiles may share a port: only one runs at a time, and a swap waits for the
    old engine to release its port before the next one starts.
    """
    c = Check()
    if p.id in others:
        c.errors.append(f"id '{p.id}' is already used")
    if app_port is not None and p.port == app_port:
        c.errors.append(f"port {p.port} is Local Switch's own port")
    if p.host not in ("127.0.0.1", "localhost", "::1"):
        c.warnings.append(f"endpoint host {p.host} is not a loopback address")

    script = p.script_path()
    if script is not None:
        if not script.is_file():
            c.errors.append(f"script {script} does not exist")
        elif not os.access(script, os.X_OK):
            c.warnings.append(f"script {script} is not executable; it will be run with bash")
        elif not p._has_shebang(script):
            c.warnings.append(f"script {script} has no '#!' line; it will be run with bash")
    else:
        try:
            tokens = shlex.split(p.command)
        except ValueError as e:
            c.errors.append(f"command cannot be parsed: {e}")
            tokens = []
        # skip leading VAR=value assignments
        while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
            tokens.pop(0)
        if tokens:
            first = tokens[0]
            if "/" in first or first.startswith("~"):
                path = Path(os.path.expandvars(os.path.expanduser(first)))
                if not path.exists():
                    c.errors.append(f"{path} does not exist")
            elif first not in SHELL_WORDS and shutil.which(first) is None:
                c.warnings.append(f"'{first}' was not found on PATH")
    return c


class ProfileStore:
    """Loads and saves profile files in one directory."""

    def __init__(self, directory: Path):
        self.dir = directory

    def _files(self) -> list[Path]:
        if not self.dir.is_dir():
            return []
        return sorted(p for p in self.dir.iterdir() if p.suffix in (".yaml", ".yml") and p.is_file() and not p.name.startswith("."))

    def signature(self) -> tuple:
        out = []
        for p in self._files():
            try:
                st = p.stat()
                out.append((p.name, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        return tuple(out)

    def load(self) -> tuple[dict[str, Profile], dict[str, str]]:
        profiles: dict[str, Profile] = {}
        errors: dict[str, str] = {}
        for path in self._files():
            try:
                raw = yaml.safe_load(path.read_text())
                if not isinstance(raw, dict):
                    raise ValueError("file must contain a mapping")
                p = Profile.model_validate(raw)
                if path.stem != p.id:
                    raise ValueError(f"file name must be {p.id}.yaml to match the id")
                if p.id in profiles:
                    raise ValueError(f"duplicate id '{p.id}'")
                profiles[p.id] = p
            except (OSError, yaml.YAMLError, ValueError, ValidationError) as e:
                errors[path.name] = _fmt_error(e)
                log.warning("skipping profile %s: %s", path.name, errors[path.name])
        return profiles, errors

    def path_for(self, profile_id: str) -> Path:
        return self.dir / f"{profile_id}.yaml"

    def save(self, profile: Profile, original_id: str | None = None) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path_for(profile.id), profile.to_yaml())
        if original_id and original_id != profile.id:
            for suffix in (".yaml", ".yml"):
                old = self.dir / f"{original_id}{suffix}"
                if old.exists():
                    old.unlink()

    def delete(self, profile_id: str) -> bool:
        if not ID_RE.fullmatch(profile_id):
            return False
        found = False
        for suffix in (".yaml", ".yml"):
            p = self.dir / f"{profile_id}{suffix}"
            if p.exists():
                p.unlink()
                found = True
        return found


def _fmt_error(e: Exception) -> str:
    if isinstance(e, ValidationError):
        parts = []
        for err in e.errors():
            loc = ".".join(str(x) for x in err.get("loc", ())) or "profile"
            msg = err.get("msg", "invalid").removeprefix("Value error, ")
            parts.append(f"{loc}: {msg}")
        return "; ".join(parts)
    return str(e)


def format_validation_error(e: Exception) -> str:
    return _fmt_error(e)
