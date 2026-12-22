"""The supervisor owns the single engine process and drives it toward the wanted profile.

Everything that wants a profile (proxied requests, tray clicks, the web UI, startup)
only states its wish; one reconcile task performs every load, stop and swap, one at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Callable, Protocol

import httpx

from ..events import EngineStopped, Event, EventBus, LoadFinished, RequestFinished, StateChanged, SwapStarted, Warning_
from ..paths import atomic_write
from ..profiles import Profile
from ..metrics.strata import StrataTelemetry
from ..store.logs import LogRing, SessionLog
from .gpu import Gpu
from .health import discover_upstream_model, port_open, probe, wait_port_free
from .process import EngineProcess, EngineStartError, describe_returncode

log = logging.getLogger(__name__)


class State(str, enum.Enum):
    IDLE = "idle"
    LOADING = "loading"
    READY = "ready"
    DRAINING = "draining"
    STOPPING = "stopping"
    CRASHED = "crashed"


class LocalSwitchError(Exception):
    """An error with an HTTP status and an OpenAI-style error code."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class SessionSink(Protocol):
    async def open_session(self, profile_id: str, started_at: float, profile_json: str | None = None) -> int | None: ...
    async def set_log_file(self, session_id: int | None, log_file: str | None) -> None: ...
    async def mark_ready(self, session_id: int | None, ready_at: float) -> None: ...
    async def close_session(self, session_id: int | None, ended_at: float, reason: str, exit_code: int | None, log_file: str | None) -> None: ...


class NullSink:
    def __init__(self) -> None:
        self._n = 0

    async def open_session(self, profile_id: str, started_at: float, profile_json: str | None = None) -> int | None:
        self._n += 1
        return self._n

    async def set_log_file(self, session_id: int | None, log_file: str | None) -> None:
        return None

    async def mark_ready(self, session_id: int | None, ready_at: float) -> None:
        return None

    async def close_session(self, session_id, ended_at, reason, exit_code, log_file) -> None:
        return None


@dataclass
class Slot:
    """Bookkeeping for one loaded engine; leases count against the slot they were granted on."""

    profile: Profile
    session_id: int | None
    upstream_model: str
    inflight: int = 0
    drained: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.drained.set()


class Lease:
    def __init__(self, slot: Slot):
        self.slot = slot
        self._released = False
        slot.inflight += 1
        slot.drained.clear()

    @property
    def profile(self) -> Profile:
        return self.slot.profile

    @property
    def session_id(self) -> int | None:
        return self.slot.session_id

    @property
    def upstream_model(self) -> str:
        return self.slot.upstream_model

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self.slot.inflight -= 1
        if self.slot.inflight <= 0:
            self.slot.inflight = 0
            self.slot.drained.set()


@dataclass
class Waiter:
    profile_id: str
    fut: asyncio.Future
    since: float = field(default_factory=time.monotonic)


class LoadOutcome(enum.Enum):
    OK = 1
    FAILED = 2
    INTERRUPTED = 3


class Supervisor:
    def __init__(
        self,
        *,
        settings: Callable[[], object],
        profiles: Callable[[], dict[str, Profile]],
        bus: EventBus,
        logs_dir: Path | None,
        state_file: Path | None,
        sink: SessionSink | None = None,
        gpu: Gpu | None = None,
        ring: LogRing | None = None,
        liveness_interval: float = 5.0,
    ):
        self._settings = settings
        self._profiles = profiles
        self.bus = bus
        self.logs_dir = logs_dir
        self.state_file = state_file
        self.sink: SessionSink = sink or NullSink()
        self.gpu = gpu
        self.ring = ring or LogRing()
        self._liveness_interval = liveness_interval

        self.state = State.IDLE
        self.state_profile_id: str | None = None  # profile the state refers to (loading/ready/crashed one)
        self.state_since = time.time()
        self.state_detail = ""
        self.last_error = ""
        self.last_load_s: float | None = None

        self.desired: str | None = None
        self._manual_pending = False
        self._manual_cause = "manual"
        self._restart_pending: str | None = None
        self._restart_used = False

        self._engine: EngineProcess | None = None
        self._current: Profile | None = None
        self._slot: Slot | None = None
        self._session_id: int | None = None
        self._session_log: SessionLog | None = None
        self._session_log_path: Path | None = None
        self._telemetry: StrataTelemetry | None = None
        bus.on(self._log_request)
        self._baseline_used: int | None = None
        self._last_loaded_id: str | None = None

        self._waiters: list[Waiter] = []
        self._wake = asyncio.Event()
        self._interrupt = asyncio.Event()
        self._closing = False
        self._quit = False
        self._task: asyncio.Task | None = None
        self._liveness_task: asyncio.Task | None = None
        self._exit_watch: asyncio.Task | None = None
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(5.0), trust_env=False)

    # ================================================================ public API
    @property
    def engine(self) -> EngineProcess | None:
        return self._engine

    @property
    def current(self) -> Profile | None:
        return self._current

    @property
    def session_id(self) -> int | None:
        return self._session_id

    def start(self, startup_profile: str | None = None) -> None:
        """Start the reconcile task; optionally load a profile right away (cause 'startup')."""
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="supervisor")
        if startup_profile:
            self.desired = startup_profile
            self._manual_pending = True
            self._manual_cause = "startup"
            self._kick()

    def swap_to(self, profile_id: str, cause: str = "manual") -> None:
        if self._closing:
            raise LocalSwitchError(503, "shutting_down", "Local Switch is shutting down")
        if profile_id not in self._profiles():
            raise LocalSwitchError(404, "model_not_found", f"no profile named '{profile_id}'")
        self.desired = profile_id
        self._manual_pending = True
        self._manual_cause = cause
        self._restart_pending = None
        if self.state == State.LOADING and self.state_profile_id != profile_id:
            self._interrupt.set()
        self._kick()

    def stop(self) -> None:
        if self._closing:
            return
        self.desired = None
        self._manual_pending = True
        self._manual_cause = "manual"
        self._restart_pending = None
        self._fail_waiters(None, LocalSwitchError(503, "stopped", "the model was stopped from Local Switch"))
        if self.state == State.LOADING:
            self._interrupt.set()
        self._kick()

    async def close(self, timeout: float = 60.0) -> None:
        """Stop the engine (reason 'quit') and end the reconcile task."""
        if self._closing:
            if self._task:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(asyncio.shield(self._task), timeout)
            return
        self._closing = True
        self._quit = True
        self.desired = None
        self._manual_pending = True
        self._restart_pending = None
        self._fail_waiters(None, LocalSwitchError(503, "shutting_down", "Local Switch is shutting down"))
        self._interrupt.set()
        self._kick()
        if self._task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout)
            except (asyncio.TimeoutError, Exception):
                log.error("supervisor did not stop in time; killing the engine")
                self._task.cancel()
                with contextlib.suppress(BaseException):
                    await self._task
        if self._engine is not None:
            self._engine.kill_now()
        self._stop_liveness()
        await self._client.aclose()

    @contextlib.asynccontextmanager
    async def lease(self, profile_id: str) -> AsyncIterator[Lease]:
        """Hold the engine for one request. Waits (queued) while a swap or load happens."""
        lease = await self._acquire(profile_id)
        try:
            yield lease
        finally:
            lease.release()

    def status(self) -> dict:
        profiles = self._profiles()
        waiting: dict[str, int] = {}
        for w in self._waiters:
            if not w.fut.done():
                waiting[w.profile_id] = waiting.get(w.profile_id, 0) + 1
        cur = self._current
        pid = self.state_profile_id
        prof = profiles.get(pid) if pid else None
        return {
            "state": self.state.value,
            "profile_id": pid,
            "profile_name": (prof.name if prof else (cur.name if cur and cur.id == pid else pid)),
            "since": self.state_since,
            "detail": self.state_detail,
            "desired": self.desired,
            "inflight": self._slot.inflight if self._slot else 0,
            "waiting": waiting,
            "session_id": self._session_id,
            "upstream_model": self._slot.upstream_model if self._slot else None,
            "engine_pid": self._engine.pid if self._engine else None,
            "last_error": self.last_error,
            "last_load_s": self.last_load_s,
        }

    # ================================================================ request gate
    def _can_grant(self, profile_id: str) -> bool:
        return (
            not self._closing
            and self.state == State.READY
            and self._slot is not None
            and self._current is not None
            and self._current.id == profile_id
            and self._engine is not None
            and self._engine.returncode is None
        )

    async def _acquire(self, profile_id: str) -> Lease:
        if self._closing:
            raise LocalSwitchError(503, "shutting_down", "Local Switch is shutting down")
        if profile_id not in self._profiles():
            raise LocalSwitchError(404, "model_not_found", f"no profile named '{profile_id}'")
        if self._can_grant(profile_id):
            assert self._slot is not None
            return Lease(self._slot)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        waiter = Waiter(profile_id, fut)
        self._waiters.append(waiter)
        self._kick()
        timeout = float(getattr(self._settings(), "queue_timeout_s", 900))
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(fut)
        except BaseException as e:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                lease: Lease = fut.result()
                if isinstance(e, TimeoutError):
                    return lease  # granted at the same moment the timeout fired
                lease.release()
                raise
            if not fut.done():
                fut.cancel()
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            if isinstance(e, TimeoutError):
                raise LocalSwitchError(503, "model_load_timeout", f"timed out after {timeout:.0f}s waiting for '{profile_id}' to load") from None
            raise

    def _grant_waiters(self, profile_id: str) -> None:
        keep: list[Waiter] = []
        for w in self._waiters:
            if w.fut.done():
                continue
            if w.profile_id == profile_id and self._slot is not None:
                w.fut.set_result(Lease(self._slot))
            else:
                keep.append(w)
        self._waiters = keep

    def _fail_waiters(self, profile_id: str | None, err: Exception) -> None:
        keep: list[Waiter] = []
        for w in self._waiters:
            if w.fut.done():
                continue
            if profile_id is None or w.profile_id == profile_id:
                w.fut.set_exception(err)
                w.fut.exception()  # mark retrieved; the waiter re-raises it itself
            else:
                keep.append(w)
        self._waiters = keep

    def _oldest_waiter(self) -> str | None:
        for w in self._waiters:
            if not w.fut.done():
                return w.profile_id
        return None

    # ================================================================ reconcile loop
    def _kick(self) -> None:
        self._wake.set()

    async def _wait_wake(self) -> None:
        await self._wake.wait()
        self._wake.clear()

    async def _run(self) -> None:
        while True:
            try:
                done = await self._step()
                if done:
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("supervisor step failed")
                await asyncio.sleep(0.5)

    def _pick(self) -> tuple[bool, str | None, str]:
        if self._quit:
            return True, None, "quit"
        if self._restart_pending is not None:
            return True, self._restart_pending, "restart"
        if self._manual_pending:
            return True, self.desired, self._manual_cause
        w = self._oldest_waiter()
        if w is not None:
            return True, w, "request"
        if self.state == State.CRASHED:
            return False, None, ""
        if self.state == State.IDLE and self.desired is None:
            return False, None, ""
        if self.state == State.READY and self._current is not None and self.desired == self._current.id:
            return False, None, ""
        return True, self.desired, "manual"

    async def _step(self) -> bool:
        # An engine that died while serving is a crash.
        eng = self._engine
        if eng is not None and eng.returncode is not None and self.state == State.READY:
            await self._handle_crash()
            return False

        act, target, cause = self._pick()
        if not act:
            await self._wait_wake()
            return False

        if target is None:
            reason = "quit" if self._quit else "stop"
            self._manual_pending = False
            if self._engine is not None:
                await self._stop_engine(reason)
            if self.state != State.IDLE or self.state_profile_id is not None:
                self._set_state(State.IDLE, None, reason="stopped" if reason == "stop" else "quit")
            if reason == "stop":
                self._write_last(None)
            return self._quit

        cur = self._current.id if (self._engine is not None and self._current is not None) else None
        if cur == target and self.state == State.READY:
            if self._manual_pending and self.desired == target:
                self._manual_pending = False
            self._grant_waiters(target)
            if self._pick()[0] is False:
                await self._wait_wake()
            return False

        profile = self._profiles().get(target)
        if profile is None:
            self._fail_waiters(target, LocalSwitchError(404, "model_not_found", f"no profile named '{target}'"))
            if self._restart_pending == target:
                self._restart_pending = None
            if self._manual_pending and self.desired == target:
                self._manual_pending = False
                self.desired = cur
            return False

        if self._engine is not None:
            await self._stop_engine("swap")
            if self._quit:
                return False

        if cause == "restart":
            self._restart_pending = None
        if self._manual_pending and self.desired == target:
            self._manual_pending = False
        outcome = await self._load(profile, cause)
        if outcome is LoadOutcome.OK:
            self.desired = target
            self._grant_waiters(target)
        elif outcome is LoadOutcome.FAILED:
            self._fail_waiters(target, LocalSwitchError(503, "model_load_failed", f"'{target}' failed to load: {self.last_error}"))
        return False

    # ================================================================ load
    async def _load(self, profile: Profile, cause: str) -> LoadOutcome:
        attempts = 2 if cause == "startup" else 1
        self._interrupt.clear()
        # A command that arrived while the previous engine was stopping wins over this load.
        if self._closing or (self._manual_pending and self.desired != profile.id):
            if self.state != State.IDLE:
                self._set_state(State.IDLE, None, reason="interrupted")
            return LoadOutcome.INTERRUPTED
        for attempt in range(attempts):
            if attempt == 0:
                self.bus.publish(SwapStarted(from_id=self._last_loaded_id, to_id=profile.id, cause=cause))
            self._set_state(State.LOADING, profile.id, reason=cause, detail="retrying" if attempt else "")
            t0 = time.monotonic()
            outcome, err = await self._attempt_load(profile, cause)
            load_s = time.monotonic() - t0
            if outcome is LoadOutcome.OK:
                self.last_load_s = load_s
                self.last_error = ""
                self.bus.publish(LoadFinished(profile_id=profile.id, ok=True, load_s=load_s, cause=cause))
                return outcome
            if outcome is LoadOutcome.INTERRUPTED:
                self._set_state(State.IDLE, None, reason="interrupted")
                return outcome
            self.last_error = err
            will_retry = attempt < attempts - 1 and not self._interrupt.is_set() and not self._closing
            self.bus.publish(LoadFinished(profile_id=profile.id, ok=False, load_s=load_s, error=err, will_retry=will_retry, cause=cause))
            if not will_retry:
                self._set_state(State.CRASHED, profile.id, reason="load_failed", detail=err)
                return LoadOutcome.FAILED
            # brief pause before the retry; a new command cuts it short
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._interrupt.wait(), 2.0)
            if self._interrupt.is_set():
                self._set_state(State.IDLE, None, reason="interrupted")
                return LoadOutcome.INTERRUPTED
        return LoadOutcome.FAILED  # pragma: no cover

    async def _attempt_load(self, profile: Profile, cause: str) -> tuple[LoadOutcome, str]:
        settings = self._settings()
        if not await wait_port_free(profile.host, profile.port, timeout=5.0):
            return LoadOutcome.FAILED, f"port {profile.port} is already in use by another program"
        if self.gpu is not None and self.gpu.available:
            snap = await asyncio.to_thread(self.gpu.snapshot)
            self._baseline_used = snap.mem_used if snap else None

        started_at = time.time()
        sid = await self.sink.open_session(profile.id, started_at, profile.model_dump_json(exclude_none=True))
        path = None
        if self.logs_dir is not None:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started_at))
            path = self.logs_dir / (f"{sid:06d}-{profile.id}.log" if sid is not None else f"{stamp}-{profile.id}.log")
        fmt = getattr(settings, "log_format", "text")
        jsonl = path.with_suffix(".jsonl") if path and fmt in ("structured", "both") else None
        if fmt == "structured":
            path = jsonl
        self.ring.reset(sid)
        await self.sink.set_log_file(sid, str(path) if path else None)
        slog = SessionLog(None if fmt == "structured" else path, sid, profile.id, self.bus, self.ring,
                          jsonl_path=jsonl, provider=profile.provider)
        slog.note(f"localswitch: starting profile '{profile.id}' ({cause}): {' '.join(profile.argv())}")
        self._session_id, self._session_log, self._session_log_path = sid, slog, path

        try:
            eng = await EngineProcess.start(profile, slog)
        except EngineStartError as e:
            slog.note(f"localswitch: {e}")
            await self._end_session("load_failed", None)
            return LoadOutcome.FAILED, str(e)

        self._engine, self._current, self._slot = eng, profile, None
        self._start_exit_watch(eng)
        self._persist(engine={"pid": eng.pid, "create_time": eng.create_time, "profile": profile.id})

        outcome, err = await self._wait_ready(eng, profile)
        if outcome is LoadOutcome.OK:
            upstream = profile.upstream_model or await discover_upstream_model(self._client, profile) or profile.id
            eng.refresh_descendants()
            self._slot = Slot(profile=profile, session_id=sid, upstream_model=upstream)
            self._last_loaded_id = profile.id
            if cause != "restart":
                self._restart_used = False
            await self.sink.mark_ready(sid, time.time())
            slog.note(f"localswitch: ready (upstream model '{upstream}')")
            self._set_state(State.READY, profile.id, reason=cause)
            self._write_last(profile.id)
            self._start_liveness(eng, profile)
            if slog.structured and profile.provider == "strata":
                self._telemetry = StrataTelemetry(self._client, profile, slog)
                self._telemetry.start()
            return LoadOutcome.OK, ""

        # failed or interrupted: take the half-started engine down
        interrupted = outcome is LoadOutcome.INTERRUPTED
        slog.note(f"localswitch: {'load interrupted' if interrupted else 'load failed: ' + err}")
        tail = tuple(l.text for l in self.ring.tail(10))
        pids = eng.tree_pids()
        await self._note_gpu_users()
        self._set_state(State.STOPPING, profile.id, reason="interrupted" if interrupted else "load_failed")
        res = await eng.stop(float(getattr(settings, "term_timeout_s", 10)))
        reason = "stop" if interrupted else "load_failed"
        await self._end_session(reason, res.returncode)
        self.bus.publish(EngineStopped(profile_id=profile.id, reason=reason, returncode=res.returncode,
                                       detail=err, tail=tail if not interrupted else ()))
        self._clear_engine()
        await self._wait_vram(pids)
        return outcome, err

    async def _wait_ready(self, eng: EngineProcess, profile: Profile) -> tuple[LoadOutcome, str]:
        deadline = time.monotonic() + profile.load_timeout_s
        exit_wait = asyncio.ensure_future(asyncio.shield(eng.wait()))
        intr_wait = asyncio.ensure_future(self._interrupt.wait())
        try:
            while True:
                if self._interrupt.is_set() or self._closing:
                    return LoadOutcome.INTERRUPTED, "interrupted"
                if eng.returncode is not None:
                    return LoadOutcome.FAILED, f"engine exited before it was ready ({describe_returncode(eng.returncode)})"
                if await probe(self._client, profile):
                    # double-check the process is still ours and alive
                    if eng.returncode is None:
                        return LoadOutcome.OK, ""
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return LoadOutcome.FAILED, f"not ready after {profile.load_timeout_s:.0f}s"
                await asyncio.wait({exit_wait, intr_wait}, timeout=min(0.5, remaining), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (exit_wait, intr_wait):
                if not t.done():
                    t.cancel()

    # ================================================================ stop / crash
    async def _stop_engine(self, reason: str) -> None:
        eng, profile, slot = self._engine, self._current, self._slot
        if eng is None or profile is None:
            self._clear_engine()
            return
        settings = self._settings()
        self._stop_liveness()
        grace = float(getattr(settings, "drain_grace_s", 30))
        if reason == "quit":
            grace = min(grace, 10.0)
        if slot is not None and slot.inflight > 0 and eng.returncode is None:
            self._set_state(State.DRAINING, profile.id, reason=reason, detail=f"{slot.inflight} request(s) finishing")
            drained = asyncio.ensure_future(slot.drained.wait())
            exited = asyncio.ensure_future(asyncio.shield(eng.wait()))
            try:
                await asyncio.wait({drained, exited}, timeout=grace, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (drained, exited):
                    if not t.done():
                        t.cancel()
            if slot.inflight > 0 and self._session_log:
                self._session_log.note(f"localswitch: drain grace of {grace:.0f}s ended with {slot.inflight} request(s) still running")
        self._set_state(State.STOPPING, profile.id, reason=reason)
        pids = eng.tree_pids()
        await self._note_gpu_users()
        crashed = eng.returncode is not None
        if self._session_log:
            self._session_log.note(f"localswitch: stopping ({reason})")
        if self._telemetry is not None and not crashed:
            await self._telemetry.finish()   # requests that ended since the last poll
        res = await eng.stop(float(getattr(settings, "term_timeout_s", 10)))
        end_reason = "crash" if crashed else reason
        if res.leftovers:
            self.bus.publish(Warning_(message=f"processes {res.leftovers} of '{profile.id}' survived SIGKILL", profile_id=profile.id))
        await self._end_session(end_reason, res.returncode)
        tail = tuple(l.text for l in self.ring.tail(10)) if crashed else ()
        self.bus.publish(EngineStopped(profile_id=profile.id, reason=end_reason, returncode=res.returncode, tail=tail,
                                       detail="killed after timeout" if res.escalated_to_kill and not crashed else ""))
        self._clear_engine()
        await self._wait_vram(pids)

    async def _handle_crash(self) -> None:
        eng, profile = self._engine, self._current
        assert eng is not None and profile is not None
        settings = self._settings()
        self._stop_liveness()
        rc = eng.returncode
        why = describe_returncode(rc)
        if self._session_log:
            self._session_log.note(f"localswitch: engine exited unexpectedly ({why})")
        self.last_error = f"crashed ({why})"
        restart = bool(getattr(settings, "auto_restart_on_crash", True)) and not self._restart_used and not self._closing
        self._set_state(State.CRASHED, profile.id, reason="crash", detail=why)
        pids = eng.tree_pids()
        res = await eng.stop(float(getattr(settings, "term_timeout_s", 10)))
        await self._end_session("crash", rc if rc is not None else res.returncode)
        tail = tuple(l.text for l in self.ring.tail(10))
        self.bus.publish(EngineStopped(profile_id=profile.id, reason="crash", returncode=rc, detail=why, tail=tail, will_restart=restart))
        self._clear_engine()
        await self._wait_vram(pids)
        if restart:
            self._restart_used = True
            self._restart_pending = profile.id

    async def _end_session(self, reason: str, exit_code: int | None) -> None:
        sid, path = self._session_id, self._session_log_path
        if self._session_log is not None:
            self._session_log.close()
        try:
            await self.sink.close_session(sid, time.time(), reason, exit_code, str(path) if path else None)
        except Exception:
            log.exception("could not record session end")
        self._session_log = None

    def _log_request(self, ev: Event) -> None:
        """Every finished request also goes into the structured log of its session."""
        if isinstance(ev, RequestFinished) and self._session_log is not None and ev.session_id == self._session_id:
            data = ev.to_dict()
            for k in ("type", "ts", "session_id", "profile_id"):
                data.pop(k)
            self._session_log.record("request", data, ts=ev.ts)

    def _clear_engine(self) -> None:
        self._stop_liveness()
        if self._telemetry is not None:
            self._telemetry.cancel()
            self._telemetry = None
        if self._exit_watch is not None:
            self._exit_watch.cancel()
            self._exit_watch = None
        if self._engine is not None:
            self._persist(engine=None)
        self._engine = None
        self._current = None
        self._slot = None
        self._session_id = None
        self._session_log_path = None

    async def _note_gpu_users(self) -> None:
        """Record which processes hold GPU memory right before a stop, so the release wait knows."""
        if self.gpu is not None and self.gpu.available:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.gpu.pids_on_gpu)

    async def _wait_vram(self, pids: set[int]) -> None:
        if self.gpu is None or not self.gpu.available or not pids:
            return
        timeout = float(getattr(self._settings(), "vram_release_timeout_s", 20))
        ok, msg = await self.gpu.wait_released(pids, self._baseline_used, timeout)
        if not ok:
            self.bus.publish(Warning_(message=f"GPU memory not released: {msg}"))

    # ================================================================ watchers
    def _start_exit_watch(self, eng: EngineProcess) -> None:
        async def watch() -> None:
            with contextlib.suppress(Exception):
                await eng.wait()
            self._kick()

        if self._exit_watch is not None:
            self._exit_watch.cancel()
        self._exit_watch = asyncio.create_task(watch(), name=f"exit-watch-{eng.pid}")

    def _start_liveness(self, eng: EngineProcess, profile: Profile) -> None:
        self._stop_liveness()
        if self._liveness_interval <= 0:
            return

        async def loop() -> None:
            failures = 0
            warned = False
            while eng.returncode is None:
                await asyncio.sleep(self._liveness_interval)
                if eng.returncode is not None or self._engine is not eng:
                    return
                if await probe(self._client, profile, timeout=3.0):
                    failures = 0
                    warned = False
                    continue
                failures += 1
                if failures >= 3 and not warned and eng.returncode is None:
                    warned = True
                    self.bus.publish(Warning_(message=f"'{profile.id}' stopped answering health checks", profile_id=profile.id))

        self._liveness_task = asyncio.create_task(loop(), name="liveness")

    def _stop_liveness(self) -> None:
        if self._liveness_task is not None:
            self._liveness_task.cancel()
            self._liveness_task = None

    # ================================================================ helpers
    def _set_state(self, state: State, profile_id: str | None, reason: str = "", detail: str = "") -> None:
        changed = state != self.state or profile_id != self.state_profile_id or detail != self.state_detail
        self.state = state
        self.state_profile_id = profile_id
        self.state_detail = detail
        if changed:
            self.state_since = time.time()
            self.bus.publish(StateChanged(state=state.value, profile_id=profile_id, reason=reason, detail=detail))

    def _write_last(self, profile_id: str | None) -> None:
        self._persist(last_profile=profile_id)

    def _persist(self, **changes: object) -> None:
        if self.state_file is None:
            return
        data = read_state(self.state_file)
        data.update(changes)
        try:
            atomic_write(self.state_file, json.dumps(data))
        except OSError as e:
            log.warning("could not write %s: %s", self.state_file, e)


def read_state(state_file: Path) -> dict:
    try:
        data = json.loads(state_file.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_last_profile(state_file: Path) -> str | None:
    v = read_state(state_file).get("last_profile")
    return v if isinstance(v, str) else None


__all__ = ["State", "Supervisor", "LocalSwitchError", "Lease", "NullSink", "read_last_profile", "read_state", "port_open"]
