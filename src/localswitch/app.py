"""Wires the parts together and runs them: one asyncio loop (server, supervisor, recorder),
plus the tray icon on the main thread when a tray is available."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
import orjson
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import __version__
from .api.downloads import DownloadLinks
from .config import Settings, load_settings, save_settings
from .events import EventBus, ProfilesChanged, SettingsChanged, ShuttingDown, StateChanged, Warning_
from .metrics.live import LiveBuffers
from .metrics.sampler import Sampler
from .notify import Notifier
from .paths import Paths
from .profiles import Profile, ProfileStore
from .store.db import Store, prune_log_files
from .store.logs import LogRing
from .supervisor.gpu import Gpu
from .supervisor.process import kill_orphan
from .supervisor.supervisor import Supervisor, read_last_profile, read_state

log = logging.getLogger("localswitch")

UI_DIR = Path(__file__).parent / "ui"


class Core:
    def __init__(self, paths: Paths, *, use_gpu: bool = True, notifications: bool = True,
                 liveness_interval: float = 5.0, sample_interval: float = 2.0, watch_interval: float = 2.0):
        self.paths = paths
        paths.ensure()
        self.settings, self.settings_error = load_settings(paths.config_file)
        self.profile_store = ProfileStore(paths.profiles_dir)
        self.profiles: dict[str, Profile] = {}
        self.profile_errors: dict[str, str] = {}
        self._profile_sig: tuple = ()
        self._mtimes: dict[str, float] = {}
        self.bus = EventBus()
        self.ring = LogRing()
        self.live = LiveBuffers()
        self.downloads = DownloadLinks()
        self.store = Store(paths.db_file)
        self.gpu = Gpu() if use_gpu else None
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=60.0, pool=10.0),
                                      limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
                                      trust_env=False)
        self.supervisor = Supervisor(
            settings=lambda: self.settings, profiles=lambda: self.profiles, bus=self.bus,
            logs_dir=paths.logs_dir, state_file=paths.state_file, sink=self.store, gpu=self.gpu, ring=self.ring,
            liveness_interval=liveness_interval)
        self.sampler = Sampler(self.supervisor, self.gpu, self.bus, interval=sample_interval)
        self._notifications_enabled = notifications
        self.notifier: Notifier | None = None
        self._watch_interval = watch_interval
        self._tasks: list[asyncio.Task] = []
        self.server: uvicorn.Server | None = None
        self.tray_available: bool | None = None
        self.tray_note = ""
        self.warnings: list[dict] = []
        self.recent: list[str] = []   # profile ids, last used first
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stopped = threading.Event()
        self.request_quit: Callable[[], None] | None = None   # set by run_app

    # ---------------------------------------------------------------- lifecycle
    @property
    def ui_url(self) -> str:
        return self.settings.base_url + "/ui/"

    def profile_name(self, pid: str) -> str:
        p = self.profiles.get(pid)
        return p.name if p else pid

    def profile_mtime(self, pid: str) -> float:
        return self._mtimes.get(pid, 0.0)

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.bus.bind_loop(self.loop)
        await self.store.open()
        self.recent = await self.store.recent_profiles()
        self.bus.on(self.store.on_event)
        self.bus.on(self.live.on_event)
        self.bus.on(self._on_event)
        self.notifier = Notifier(self.bus, lambda: self.settings, self.profile_name, self.ui_url,
                                 enabled=self._notifications_enabled)
        self.reload_profiles(publish=False)
        if self.settings_error:
            self.warn(f"settings file is invalid, using defaults: {self.settings_error}")

        orphan = read_state(self.paths.state_file).get("engine")
        msg = await kill_orphan(orphan)
        if msg:
            self.warn(msg)
        if orphan is not None:
            self._clear_engine_record()

        self.supervisor.start(self.resolve_startup())
        self.sampler.start()
        self._tasks.append(asyncio.create_task(self._watch_profiles(), name="profile-watch"))
        self._tasks.append(asyncio.create_task(self._retention_loop(), name="retention"))

    def _clear_engine_record(self) -> None:
        from .paths import atomic_write
        data = read_state(self.paths.state_file)
        data["engine"] = None
        with contextlib.suppress(OSError):
            atomic_write(self.paths.state_file, orjson.dumps(data).decode())

    def resolve_startup(self) -> str | None:
        sp = self.settings.startup_profile
        if sp == "none":
            return None
        if sp == "last":
            last = read_last_profile(self.paths.state_file)
            if last is None:
                return None
            if last not in self.profiles:
                self.warn(f"last profile '{last}' no longer exists; starting idle")
                return None
            return last
        if sp not in self.profiles:
            self.warn(f"startup profile '{sp}' does not exist; starting idle")
            return None
        return sp

    def warn(self, message: str) -> None:
        log.warning(message)
        self.warnings.append({"ts": time.time(), "message": message})
        del self.warnings[:-20]
        self.bus.publish(Warning_(message=message))

    def _on_event(self, ev) -> None:
        if isinstance(ev, StateChanged) and ev.state == "ready":
            self.live.on_ready(self.supervisor.session_id, ev.profile_id)
            self.recent = [ev.profile_id, *(p for p in self.recent if p != ev.profile_id)]
        elif isinstance(ev, Warning_) and not any(w["message"] == ev.message and abs(w["ts"] - ev.ts) < 1 for w in self.warnings):
            self.warnings.append({"ts": ev.ts, "message": ev.message})
            del self.warnings[:-20]

    async def shutdown(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        await self.supervisor.close()
        await self.sampler.stop()
        if self.notifier is not None:
            await self.notifier.drain(2.0)
        await self.store.close()
        await self.http.aclose()

    # ---------------------------------------------------------------- profiles & settings
    def reload_profiles(self, publish: bool = True) -> bool:
        sig = self.profile_store.signature()
        if publish and sig == self._profile_sig:
            return False
        self._profile_sig = sig
        profiles, errors = self.profile_store.load()
        mtimes = {}
        for pid in profiles:
            with contextlib.suppress(OSError):
                mtimes[pid] = self.profile_store.path_for(pid).stat().st_mtime
        changed = (profiles != self.profiles) or (errors != self.profile_errors)
        self.profiles, self.profile_errors, self._mtimes = profiles, errors, mtimes
        if changed and publish:
            self.bus.publish(ProfilesChanged(ids=tuple(profiles), errors=tuple(errors.items())))
        return changed

    async def _watch_profiles(self) -> None:
        while True:
            await asyncio.sleep(self._watch_interval)
            try:
                self.reload_profiles()
            except Exception:
                log.exception("profile reload failed")

    def save_settings(self, new: Settings) -> None:
        save_settings(self.paths.config_file, new)
        self.settings = new
        self.settings_error = None
        self.bus.publish(SettingsChanged())

    def set_favourite(self, pid: str, on: bool, renamed_to: str | None = None) -> None:
        """Star or unstar a profile; with renamed_to, a star moves to the profile's new id."""
        favs = list(self.settings.favourites)
        if renamed_to is not None:
            new = [renamed_to if f == pid else f for f in favs]
        elif on:
            new = favs if pid in favs else [*favs, pid]
        else:
            new = [f for f in favs if f != pid]
        if new != favs:
            self.save_settings(self.settings.model_copy(update={"favourites": new}))

    async def _retention_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                await self.run_retention()
            except Exception:
                log.exception("retention failed")
            await asyncio.sleep(3600)

    async def run_retention(self) -> dict:
        r = self.settings.retention
        result = await self.store.apply_retention(r.requests_days, r.samples_raw_days)
        protect = set()
        if self.supervisor._session_log_path is not None:
            protect.add(str(self.supervisor._session_log_path))
        deleted = await asyncio.to_thread(prune_log_files, self.paths.logs_dir, r.log_sessions, protect)
        await self.store.forget_log_files(deleted)
        result["log_files_deleted"] = len(deleted)
        return result

    # ---------------------------------------------------------------- server
    def build_app(self) -> FastAPI:
        from .api.downloads import router as downloads_router
        from .api.mcp import router as mcp_router
        from .api.routes import router as ui_router
        from .proxy.routes import router as proxy_router

        app = FastAPI(title="Local Switch", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
        app.state.core = self
        app.include_router(ui_router)
        app.include_router(mcp_router)
        app.include_router(downloads_router)
        app.include_router(proxy_router)
        if UI_DIR.is_dir():
            app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")
        return LocalOnly(app, self)  # type: ignore[return-value]

    def bind_socket(self) -> socket.socket:
        host, port = self.settings.listen_host, self.settings.listen_port
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError as e:
            sock.close()
            raise SystemExit(f"localswitch: cannot listen on {host}:{port}: {e.strerror}. "
                             f"Is another Local Switch (or Ollama) running? Change listen_port in {self.paths.config_file}.")
        sock.listen(128)
        sock.setblocking(False)
        return sock

    async def serve(self, sock: socket.socket) -> None:
        config = uvicorn.Config(self.build_app(), log_level="warning", access_log=False, lifespan="off",
                                timeout_graceful_shutdown=3, timeout_keep_alive=30)
        self.server = uvicorn.Server(config)
        # Local Switch handles signals itself (clean engine shutdown); keep uvicorn's hands off them.
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self.server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        await self.server.serve(sockets=[sock])


class LocalOnly:
    """Blocks DNS-rebinding (unknown Host) and cross-site browser requests (foreign Origin)."""

    LOOPBACK = {"127.0.0.1", "localhost", "::1"}

    def __init__(self, app, core: Core):
        self.app = app
        self.core = core

    def _host_ok(self, host: str) -> bool:
        listen = self.core.settings.listen_host
        if listen in ("0.0.0.0", "::", ""):
            return True
        name = urlsplit(f"//{host}").hostname or ""
        return name in self.LOOPBACK or name == listen

    def _origin_ok(self, origin: str) -> bool:
        allowed = self.core.settings.allowed_origins
        if "*" in allowed or origin in allowed:
            return True
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return self._host_ok(parts.netloc) and port == self.core.settings.listen_port

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            host = headers.get("host", "")
            origin = headers.get("origin")
            reason = None
            if host and not self._host_ok(host):
                reason = f"host '{host}' is not allowed"
            elif origin is not None and not self._origin_ok(origin):
                reason = f"origin '{origin}' is not allowed (add it to allowed_origins in config.yaml)"
            if reason:
                body = orjson.dumps({"error": {"message": reason, "type": "forbidden", "code": "forbidden"}})
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


# ==================================================================== process entry
class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            return False
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return True


def setup_logging(paths: Paths, verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    with contextlib.suppress(OSError):
        from logging.handlers import RotatingFileHandler
        paths.data_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(paths.data_dir / "localswitch.log", maxBytes=2_000_000, backupCount=2))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers, force=True)
    for noisy in ("httpx", "httpcore", "uvicorn.access", "PIL", "desktop_notifier"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def run_app(paths: Paths | None = None, *, tray: bool = True, verbose: bool = False, open_ui: bool = False) -> int:
    paths = paths or Paths.from_env()
    paths.ensure()
    setup_logging(paths, verbose)
    lock = InstanceLock(paths.lock_file)
    if not lock.acquire():
        settings, _ = load_settings(paths.config_file)
        print(f"Local Switch is already running; opening {settings.base_url}/ui/", file=sys.stderr)
        with contextlib.suppress(Exception):
            webbrowser.open(settings.base_url + "/ui/")
        return 0

    core_box: dict = {}
    ready = threading.Event()
    failed: list[BaseException] = []
    loop = asyncio.new_event_loop()
    stop_requested = asyncio.Event()

    def request_stop() -> None:
        loop.call_soon_threadsafe(stop_requested.set)

    async def main() -> None:
        core = Core(paths)
        core_box["core"] = core
        core.request_quit = request_stop
        sock = core.bind_socket()
        await core.start()
        server_task = asyncio.create_task(core.serve(sock), name="http")
        log.info("Local Switch %s listening on %s:%s (UI %s)", __version__, core.settings.listen_host, core.settings.listen_port, core.ui_url)
        ready.set()
        stop_wait = asyncio.create_task(stop_requested.wait())
        await asyncio.wait({server_task, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        log.info("shutting down")
        core.bus.publish(ShuttingDown())
        await asyncio.sleep(0.3)   # let the UI's event streams deliver it before the server goes
        await core.shutdown()
        if core.server is not None:
            core.server.should_exit = True
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(server_task, 5)
        stop_wait.cancel()

    def loop_thread() -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(main())
        except BaseException as e:  # includes SystemExit from bind_socket
            failed.append(e)
            log.error("%s", e)
        finally:
            ready.set()
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            core = core_box.get("core")
            if core is not None:
                core.stopped.set()

    worker = threading.Thread(target=loop_thread, name="localswitch-loop")
    worker.start()
    ready.wait()
    if failed:
        worker.join()
        e = failed[0]
        print(str(e), file=sys.stderr)
        return 1

    core: Core = core_box["core"]
    if open_ui:
        with contextlib.suppress(Exception):
            webbrowser.open(core.ui_url)
    tray_obj = None
    if tray:
        from .tray import Tray
        tray_obj = Tray(core, request_stop)
        ok, note = tray_obj.available()
        core.tray_available, core.tray_note = ok, note
        if not ok:
            loop.call_soon_threadsafe(core.warn, f"no system tray: {note}. Use the web UI at {core.ui_url}")
            tray_obj = None
    else:
        core.tray_available, core.tray_note = False, "disabled"

    if tray_obj is not None:
        # GTK main loop on this thread; it ends when the loop thread finishes.
        threading.Thread(target=lambda: (worker.join(), tray_obj.stop()), daemon=True).start()
        tray_obj.run()  # blocks
    else:
        def on_signal(signum, frame):
            request_stop()
        signal.signal(signal.SIGINT, on_signal)
        signal.signal(signal.SIGTERM, on_signal)
        while worker.is_alive():
            worker.join(0.5)
    worker.join()
    return 1 if failed else 0
