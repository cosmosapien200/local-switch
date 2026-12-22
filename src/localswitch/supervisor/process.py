"""One engine process: spawned in its own session (process group), stopped as a whole tree."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from dataclasses import dataclass, field

import psutil

from ..profiles import Profile
from ..store.logs import SessionLog

log = logging.getLogger(__name__)

_MAX_PARTIAL = 64 * 1024


class EngineStartError(Exception):
    pass


@dataclass
class StopResult:
    returncode: int | None
    exited_before_stop: bool
    escalated_to_kill: bool = False
    leftovers: list[int] = field(default_factory=list)


def describe_returncode(rc: int | None) -> str:
    if rc is None:
        return "still running"
    if rc < 0:
        try:
            return f"killed by {signal.Signals(-rc).name}"
        except ValueError:
            return f"killed by signal {-rc}"
    if rc > 128:
        try:
            return f"exit code {rc} ({signal.Signals(rc - 128).name})"
        except ValueError:
            pass
    return f"exit code {rc}"


class EngineProcess:
    def __init__(self, proc: asyncio.subprocess.Process, profile: Profile, session_log: SessionLog):
        self.proc = proc
        self.profile = profile
        self.log = session_log
        self.pid = proc.pid
        self.pgid = proc.pid  # start_new_session=True makes the child a session and group leader
        self.started_at = time.time()
        self._known: dict[int, psutil.Process] = {}
        self._pumps: list[asyncio.Task] = []
        self._stopping = False
        self.create_time: float | None = None
        try:
            leader = psutil.Process(self.pid)
            self._known[self.pid] = leader
            self.create_time = leader.create_time()
        except psutil.Error:
            pass

    # ---- lifecycle ------------------------------------------------------
    @classmethod
    async def start(cls, profile: Profile, session_log: SessionLog) -> "EngineProcess":
        argv = profile.argv()
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        if session_log.structured and profile.provider == "llama.cpp":
            # same as --log-jsonl; builds without that option ignore it and their text lines are wrapped instead
            env.setdefault("LLAMA_ARG_LOG_JSONL", "1")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                cwd=os.path.expanduser("~"),
                env=env,
            )
        except (OSError, ValueError) as e:
            raise EngineStartError(f"could not start {argv[0]}: {e}") from e
        eng = cls(proc, profile, session_log)
        assert proc.stdout is not None and proc.stderr is not None
        eng._pumps = [
            asyncio.create_task(eng._pump(proc.stdout, "O"), name=f"pump-out-{proc.pid}"),
            asyncio.create_task(eng._pump(proc.stderr, "E"), name=f"pump-err-{proc.pid}"),
        ]
        return eng

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    async def wait(self) -> int:
        return await self.proc.wait()

    async def _pump(self, stream: asyncio.StreamReader, tag: str) -> None:
        buf = b""
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i_n = buf.find(b"\n")
                    i_r = buf.find(b"\r")
                    cut = min(x for x in (i_n, i_r) if x >= 0) if (i_n >= 0 or i_r >= 0) else -1
                    if cut < 0:
                        break
                    line, buf = buf[:cut], buf[cut + 1:]
                    if line.strip():
                        self.log.write(tag, line.decode("utf-8", "replace"))
                if len(buf) > _MAX_PARTIAL:
                    self.log.write(tag, buf.decode("utf-8", "replace"))
                    buf = b""
        except (asyncio.CancelledError, Exception):
            if buf.strip():
                self.log.write(tag, buf.decode("utf-8", "replace"))
            raise
        if buf.strip():
            self.log.write(tag, buf.decode("utf-8", "replace"))

    # ---- process tree ---------------------------------------------------
    def refresh_descendants(self) -> None:
        """Remember every descendant, so ones that leave the process group can still be stopped."""
        try:
            root = self._known.get(self.pid) or psutil.Process(self.pid)
            for child in root.children(recursive=True):
                self._known.setdefault(child.pid, child)
        except psutil.Error:
            pass

    def tree_pids(self) -> set[int]:
        pids = set()
        for pid, p in list(self._known.items()):
            try:
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    pids.add(pid)
            except psutil.Error:
                pass
        return pids

    def live_processes(self) -> list[psutil.Process]:
        self.refresh_descendants()
        out = []
        for p in list(self._known.values()):
            try:
                if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                    out.append(p)
            except psutil.Error:
                pass
        return out

    def _group_alive(self) -> bool:
        try:
            os.killpg(self.pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _signal_group(self, sig: int) -> None:
        try:
            os.killpg(self.pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    # ---- stopping -------------------------------------------------------
    async def stop(self, term_timeout: float, kill_wait: float = 5.0) -> StopResult:
        """SIGTERM the whole group, SIGKILL after term_timeout, then make sure nothing is left."""
        self._stopping = True
        self.refresh_descendants()
        exited_before = self.proc.returncode is not None
        result = StopResult(returncode=self.proc.returncode, exited_before_stop=exited_before)

        self._signal_group(signal.SIGTERM)
        # Descendants that left our group (setsid/daemonize) get the same treatment.
        strays = [p for p in self.live_processes() if p.pid != self.pid and _pgid(p) != self.pgid]
        for p in strays:
            _safe(p.terminate)

        deadline = time.monotonic() + term_timeout
        while time.monotonic() < deadline:
            if self.proc.returncode is not None and not self._group_alive() and not self.live_processes():
                break
            await asyncio.sleep(0.05)
        else:
            result.escalated_to_kill = True

        if self.proc.returncode is None or self._group_alive() or self.live_processes():
            result.escalated_to_kill = True
            self._signal_group(signal.SIGKILL)
            for p in self.live_processes():
                _safe(p.kill)
            deadline = time.monotonic() + kill_wait
            while time.monotonic() < deadline:
                if self.proc.returncode is not None and not self._group_alive() and not self.live_processes():
                    break
                await asyncio.sleep(0.05)

        try:
            await asyncio.wait_for(self.proc.wait(), timeout=max(0.1, kill_wait))
        except asyncio.TimeoutError:
            log.error("engine leader %s did not exit even after SIGKILL", self.pid)
        result.returncode = self.proc.returncode
        result.leftovers = sorted(p.pid for p in self.live_processes())

        # Output pipes close once every holder is gone; don't wait forever for them.
        if self._pumps:
            done, pending = await asyncio.wait(self._pumps, timeout=2.0)
            for t in pending:
                t.cancel()
            for t in pending:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            for t in done:
                if not t.cancelled() and t.exception() is not None:
                    log.debug("log pump ended with %r", t.exception())
        return result

    def kill_now(self) -> None:
        """Last-resort synchronous kill (used when the event loop is going away)."""
        self._signal_group(signal.SIGKILL)
        for p in self.live_processes():
            _safe(p.kill)


def _pgid(p: psutil.Process) -> int | None:
    try:
        return os.getpgid(p.pid)
    except (ProcessLookupError, PermissionError):
        return None


def _safe(fn) -> None:
    try:
        fn()
    except psutil.Error:
        pass


async def kill_orphan(info: object, timeout: float = 10.0) -> str | None:
    """Stop an engine left running by a previous Local Switch that died without cleaning up.

    Only acts when the pid still belongs to the same process (same start time) and leads its own group.
    """
    if not isinstance(info, dict):
        return None
    pid, ctime = info.get("pid"), info.get("create_time")
    if not isinstance(pid, int) or not isinstance(ctime, (int, float)):
        return None
    try:
        p = psutil.Process(pid)
        if abs(p.create_time() - ctime) > 0.01 or os.getpgid(pid) != pid:
            return None
    except (psutil.Error, ProcessLookupError, PermissionError):
        return None
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.1)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return f"stopped engine left over from a previous run (pid {pid}, profile '{info.get('profile')}')"
