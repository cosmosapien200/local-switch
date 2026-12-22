"""SQLite store. All access goes through one dedicated thread, so no locking is needed."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..events import Event, RequestFinished, ResourceSample
from .logs import LOG_SUFFIXES

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id TEXT NOT NULL,
  started_at REAL NOT NULL,
  ready_at REAL,
  ended_at REAL,
  end_reason TEXT,
  exit_code INTEGER,
  log_file TEXT);
CREATE TABLE IF NOT EXISTS requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER,
  ts REAL NOT NULL,
  profile_id TEXT NOT NULL,
  endpoint TEXT,
  status INTEGER,
  tokens_in INTEGER,
  tokens_out INTEGER,
  tokens_estimated INTEGER DEFAULT 0,
  prefill_tps REAL,
  gen_tps REAL,
  ttft_ms REAL,
  duration_ms REAL,
  error TEXT);
CREATE TABLE IF NOT EXISTS samples(
  ts REAL NOT NULL,
  session_id INTEGER,
  profile_id TEXT,
  cpu_pct REAL,
  rss_bytes INTEGER,
  gpu_util_pct REAL,
  vram_bytes INTEGER);
CREATE TABLE IF NOT EXISTS samples_minute(
  ts_minute INTEGER NOT NULL,
  session_id INTEGER,
  profile_id TEXT,
  cpu_pct REAL,
  rss_bytes INTEGER,
  gpu_util_pct REAL,
  vram_bytes INTEGER,
  PRIMARY KEY(ts_minute, session_id));
CREATE INDEX IF NOT EXISTS requests_profile_ts ON requests(profile_id, ts);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS sessions_profile ON sessions(profile_id, started_at);
"""


class Store:
    def __init__(self, path: Path):
        self.path = path
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self._conn: sqlite3.Connection | None = None
        self._pending_requests: list[RequestFinished] = []
        self._pending_samples: list[ResourceSample] = []
        self._flusher: asyncio.Task | None = None

    # ---- plumbing ---------------------------------------------------------
    async def _run(self, fn: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    def _db(self) -> sqlite3.Connection:
        assert self._conn is not None, "store not opened"
        return self._conn

    async def open(self) -> None:
        await self._run(self._open)
        self._flusher = asyncio.create_task(self._flush_loop(), name="store-flush")

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        if "profile_json" not in {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}:
            conn.execute("ALTER TABLE sessions ADD COLUMN profile_json TEXT")   # the profile as it was when the session started
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
        # sessions left open by an app crash or power loss
        conn.execute("UPDATE sessions SET ended_at = COALESCE(ready_at, started_at), end_reason = 'crash' WHERE ended_at IS NULL")
        self._conn = conn

    async def close(self) -> None:
        if self._flusher is not None:
            self._flusher.cancel()
            try:
                await self._flusher
            except asyncio.CancelledError:
                pass
            self._flusher = None
        if self._conn is not None:
            await self.flush()
            await self._run(self._close)
        self._pool.shutdown(wait=True)

    def _close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ---- sessions (SessionSink) --------------------------------------------
    async def open_session(self, profile_id: str, started_at: float, profile_json: str | None = None) -> int | None:
        def q() -> int:
            cur = self._db().execute("INSERT INTO sessions(profile_id, started_at, profile_json) VALUES(?, ?, ?)",
                                     (profile_id, started_at, profile_json))
            return int(cur.lastrowid)
        return await self._run(q)

    async def set_log_file(self, session_id: int | None, log_file: str | None) -> None:
        if session_id is None:
            return
        await self._run(lambda: self._db().execute("UPDATE sessions SET log_file=? WHERE id=?", (log_file, session_id)))

    async def mark_ready(self, session_id: int | None, ready_at: float) -> None:
        if session_id is None:
            return
        await self._run(lambda: self._db().execute("UPDATE sessions SET ready_at=? WHERE id=?", (ready_at, session_id)))

    async def close_session(self, session_id, ended_at, reason, exit_code, log_file) -> None:
        if session_id is None:
            return
        await self._run(lambda: self._db().execute(
            "UPDATE sessions SET ended_at=?, end_reason=?, exit_code=?, log_file=? WHERE id=?",
            (ended_at, reason, exit_code, log_file, session_id)))

    # ---- batched writes ------------------------------------------------------
    def on_event(self, ev: Event) -> None:
        if isinstance(ev, RequestFinished):
            self._pending_requests.append(ev)
        elif isinstance(ev, ResourceSample) and ev.session_id is not None:
            self._pending_samples.append(ev)

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            try:
                await self.flush()
            except Exception:
                log.exception("store flush failed")

    async def flush(self) -> None:
        reqs, self._pending_requests = self._pending_requests, []
        samples, self._pending_samples = self._pending_samples, []
        if not reqs and not samples:
            return

        def q() -> None:
            db = self._db()
            db.execute("BEGIN")
            try:
                db.executemany(
                    "INSERT INTO requests(session_id, ts, profile_id, endpoint, status, tokens_in, tokens_out, tokens_estimated,"
                    " prefill_tps, gen_tps, ttft_ms, duration_ms, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(r.session_id, r.ts, r.profile_id, r.endpoint, r.status, r.tokens_in, r.tokens_out, int(r.tokens_estimated),
                      r.prefill_tps, r.gen_tps, r.ttft_ms, r.duration_ms, r.error or None) for r in reqs])
                db.executemany(
                    "INSERT INTO samples(ts, session_id, profile_id, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes) VALUES(?,?,?,?,?,?,?)",
                    [(s.ts, s.session_id, s.profile_id, s.cpu_pct, s.rss_bytes, s.gpu_util_pct, s.vram_bytes) for s in samples])
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

        await self._run(q)

    # ---- queries ---------------------------------------------------------------
    async def profile_stats(self, days: float = 30) -> list[dict]:
        since = time.time() - days * 86400

        def q() -> list[dict]:
            db = self._db()
            out: dict[str, dict] = {}
            for r in db.execute(
                "SELECT profile_id, COUNT(*) AS sessions,"
                " SUM(CASE WHEN end_reason='crash' THEN 1 ELSE 0 END) AS crashes,"
                " SUM(CASE WHEN end_reason='load_failed' THEN 1 ELSE 0 END) AS load_failures,"
                " AVG(CASE WHEN ready_at IS NOT NULL THEN ready_at - started_at END) AS avg_load_s,"
                " SUM(COALESCE(ended_at, strftime('%s','now')) - COALESCE(ready_at, started_at)) AS uptime_s,"
                " MAX(started_at) AS last_started"
                " FROM sessions WHERE started_at >= ? GROUP BY profile_id", (since,)):
                out[r["profile_id"]] = dict(r)
            for r in db.execute(
                "SELECT s.profile_id, s.ready_at - s.started_at AS last_load_s FROM sessions s"
                " JOIN (SELECT profile_id, MAX(started_at) AS m FROM sessions WHERE ready_at IS NOT NULL GROUP BY profile_id) t"
                " ON s.profile_id = t.profile_id AND s.started_at = t.m"):
                out.setdefault(r["profile_id"], {"profile_id": r["profile_id"]})["last_load_s"] = r["last_load_s"]
            for r in db.execute(
                "SELECT profile_id, COUNT(*) AS requests,"
                " SUM(CASE WHEN status >= 400 OR status = 0 THEN 1 ELSE 0 END) AS failed_requests,"
                " SUM(COALESCE(tokens_in,0)) AS tokens_in, SUM(COALESCE(tokens_out,0)) AS tokens_out,"
                " AVG(CASE WHEN status=200 THEN prefill_tps END) AS avg_prefill_tps,"
                " AVG(CASE WHEN status=200 THEN gen_tps END) AS avg_gen_tps,"
                " AVG(CASE WHEN status=200 THEN ttft_ms END) AS avg_ttft_ms,"
                " MAX(ts) AS last_used"
                " FROM requests WHERE ts >= ? GROUP BY profile_id", (since,)):
                out.setdefault(r["profile_id"], {"profile_id": r["profile_id"]}).update(dict(r))
            return sorted(out.values(), key=lambda d: d.get("last_used") or d.get("last_started") or 0, reverse=True)

        return await self._run(q)

    async def tokens_per_day(self, days: int = 30) -> list[dict]:
        since = time.time() - days * 86400

        def q() -> list[dict]:
            return [dict(r) for r in self._db().execute(
                "SELECT date(ts, 'unixepoch', 'localtime') AS day, profile_id,"
                " SUM(COALESCE(tokens_in,0)) AS tokens_in, SUM(COALESCE(tokens_out,0)) AS tokens_out, COUNT(*) AS requests"
                " FROM requests WHERE ts >= ? GROUP BY day, profile_id ORDER BY day", (since,))]

        return await self._run(q)

    async def sessions(self, profile_id: str | None = None, limit: int = 50, before: float | None = None) -> list[dict]:
        def q() -> list[dict]:
            sql = ("SELECT s.*, (SELECT COUNT(*) FROM requests r WHERE r.session_id = s.id) AS requests,"
                   " (SELECT SUM(COALESCE(tokens_in,0)) FROM requests r WHERE r.session_id = s.id) AS tokens_in,"
                   " (SELECT SUM(COALESCE(tokens_out,0)) FROM requests r WHERE r.session_id = s.id) AS tokens_out"
                   " FROM sessions s WHERE 1=1")
            args: list[Any] = []
            if profile_id:
                sql += " AND s.profile_id = ?"
                args.append(profile_id)
            if before is not None:
                sql += " AND s.started_at < ?"
                args.append(before)
            sql += " ORDER BY s.started_at DESC LIMIT ?"
            args.append(max(1, min(limit, 1000)))
            return [dict(r) for r in self._db().execute(sql, args)]

        return await self._run(q)

    async def sessions_between(self, since: float | None = None, until: float | None = None) -> list[dict]:
        """Every session started in the given time span, with its request and token totals."""
        def q() -> list[dict]:
            return [dict(r) for r in self._db().execute(
                "SELECT s.*, COALESCE(r.requests, 0) AS requests, COALESCE(r.tokens_in, 0) AS tokens_in,"
                " COALESCE(r.tokens_out, 0) AS tokens_out FROM sessions s LEFT JOIN"
                " (SELECT session_id, COUNT(*) AS requests, SUM(COALESCE(tokens_in,0)) AS tokens_in,"
                "  SUM(COALESCE(tokens_out,0)) AS tokens_out FROM requests GROUP BY session_id) r ON r.session_id = s.id"
                " WHERE (? IS NULL OR s.started_at >= ?) AND (? IS NULL OR s.started_at <= ?)", (since, since, until, until))]

        return await self._run(q)

    async def recent_profiles(self, limit: int = 50) -> list[str]:
        """Profile ids that became ready, last used first."""
        def q() -> list[str]:
            return [r["profile_id"] for r in self._db().execute(
                "SELECT profile_id FROM sessions WHERE ready_at IS NOT NULL GROUP BY profile_id ORDER BY MAX(ready_at) DESC LIMIT ?", (limit,))]

        return await self._run(q)

    async def session(self, session_id: int) -> dict | None:
        def q() -> dict | None:
            r = self._db().execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            return dict(r) if r else None

        return await self._run(q)

    async def recent_requests(self, limit: int = 50, profile_id: str | None = None) -> list[dict]:
        def q() -> list[dict]:
            if profile_id:
                rows = self._db().execute("SELECT * FROM requests WHERE profile_id=? ORDER BY ts DESC LIMIT ?", (profile_id, limit))
            else:
                rows = self._db().execute("SELECT * FROM requests ORDER BY ts DESC LIMIT ?", (limit,))
            return [dict(r) for r in rows]

        return await self._run(q)

    async def session_samples(self, session_id: int) -> list[dict]:
        def q() -> list[dict]:
            raw = [dict(r) for r in self._db().execute(
                "SELECT ts, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes FROM samples WHERE session_id=? ORDER BY ts", (session_id,))]
            minute = [dict(r) | {"ts": r["ts_minute"]} for r in self._db().execute(
                "SELECT ts_minute, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes FROM samples_minute WHERE session_id=? ORDER BY ts_minute",
                (session_id,))]
            for m in minute:
                m.pop("ts_minute", None)
            return sorted(minute + raw, key=lambda d: d["ts"])

        return await self._run(q)

    # ---- retention -----------------------------------------------------------------
    async def apply_retention(self, requests_days: int, samples_raw_days: int, keep_minutes_days: int = 365) -> dict:
        now = time.time()

        def q() -> dict:
            db = self._db()
            db.execute("BEGIN")
            try:
                r1 = db.execute("DELETE FROM requests WHERE ts < ?", (now - requests_days * 86400,)).rowcount
                cutoff = int((now - samples_raw_days * 86400) // 60 * 60)
                db.execute(
                    "INSERT OR REPLACE INTO samples_minute(ts_minute, session_id, profile_id, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes)"
                    " SELECT CAST(ts / 60 AS INTEGER) * 60 AS m, session_id, MAX(profile_id), AVG(cpu_pct), CAST(AVG(rss_bytes) AS INTEGER),"
                    " AVG(gpu_util_pct), CAST(AVG(vram_bytes) AS INTEGER) FROM samples WHERE ts < ? GROUP BY m, session_id", (cutoff,))
                r2 = db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,)).rowcount
                r3 = db.execute("DELETE FROM samples_minute WHERE ts_minute < ?", (now - keep_minutes_days * 86400,)).rowcount
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return {"requests_deleted": r1, "samples_rolled_up": r2, "minute_rows_deleted": r3}

        return await self._run(q)

    async def forget_log_files(self, paths: list[str]) -> None:
        if not paths:
            return
        await self._run(lambda: self._db().executemany("UPDATE sessions SET log_file=NULL WHERE log_file=?", [(p,) for p in paths]))


def prune_log_files(logs_dir: Path, keep: int, protect: set[str]) -> list[str]:
    """Delete the logs (text and structured) of all but the newest `keep` sessions. Returns deleted paths."""
    if not logs_dir.is_dir():
        return []
    sessions: dict[str, list[Path]] = {}
    newest: dict[str, float] = {}
    for p in logs_dir.iterdir():
        if p.suffix not in LOG_SUFFIXES.values() or not p.is_file():
            continue
        sessions.setdefault(p.stem, []).append(p)
        newest[p.stem] = max(newest.get(p.stem, 0.0), p.stat().st_mtime)
    protected = {Path(p).stem for p in protect}
    deleted = []
    for stem in sorted(sessions, key=lambda k: newest[k], reverse=True)[keep:]:
        if stem in protected:
            continue
        for p in sessions[stem]:
            try:
                p.unlink()
                deleted.append(str(p))
            except OSError:
                pass
    return deleted
