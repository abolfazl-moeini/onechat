"""SQLite WAL store (Plan 02 §7): sessions, turns, native sessions, usage, cooldowns.

One connection + threading.Lock; every public method is one transaction. Errors persisted
through append_turn are redacted (never store secret-shaped text).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import CostClass, SpendSummary
from .redact import make_secret_redactor

logger = logging.getLogger("onechat.store")

ROUTER_SCHEMA_VERSION = 7


class LeaseLost(Exception):
    """Raised when a session mutation loses ownership to another worker."""


def _secure_sqlite(path: Path | str) -> None:
    """Best-effort 0700 directory / 0600 SQLite files so conversations stay private."""
    if str(path) == ":memory:":
        return
    base = Path(path).expanduser()
    with contextlib.suppress(OSError):
        base.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(base.parent, 0o700)
    for candidate in (base, Path(f"{base}-wal"), Path(f"{base}-shm")):
        if candidate.exists():
            with contextlib.suppress(OSError):
                os.chmod(candidate, 0o600)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_versions(component TEXT PRIMARY KEY, version INT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, title TEXT, workdir TEXT, created_at REAL,
    pinned_executor TEXT, tier INT, summary TEXT, summary_upto INT DEFAULT 0,
    lock_owner TEXT, lock_until REAL);
CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY, session_id TEXT REFERENCES sessions(id),
    idx INT, role TEXT, text TEXT, executor_id TEXT, stop TEXT, created_at REAL,
    subagent_role TEXT, UNIQUE(session_id, idx));
CREATE TABLE IF NOT EXISTS native_sessions(session_id TEXT, executor_id TEXT, native_id TEXT,
    last_turn_idx INT, PRIMARY KEY(session_id, executor_id));
CREATE TABLE IF NOT EXISTS usage(id INTEGER PRIMARY KEY, ts REAL, executor_id TEXT, session_id TEXT,
    run_id TEXT, input_tokens INT, output_tokens INT, cost_usd REAL, stop TEXT);
CREATE TABLE IF NOT EXISTS cooldowns(executor_id TEXT PRIMARY KEY, until_ts REAL, strikes INT,
    reason TEXT, updated_ts REAL);
CREATE TABLE IF NOT EXISTS executor_overrides(executor_id TEXT PRIMARY KEY, status TEXT NOT NULL,
    enabled_override INT, priority_override INT, latency_s REAL, checked_at REAL NOT NULL,
    detail TEXT);
CREATE INDEX IF NOT EXISTS idx_usage_exec_ts ON usage(executor_id, ts);
CREATE INDEX IF NOT EXISTS idx_usage_run_ts ON usage(run_id, ts);
"""


class Store:
    """All router persistence. Methods never raise for missing rows; they return None/[]."""

    def __init__(
        self,
        path: Path | str,
        api_key_envs: list[str] | None = None,
        secret_values: list[str] | None = None,
    ) -> None:
        self._redact = make_secret_redactor(
            list(api_key_envs or []), extra_values=secret_values or ()
        )
        _secure_sqlite(path)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.execute("PRAGMA busy_timeout=5000")  # BEFORE WAL (T09)
            mode = self._conn.execute("PRAGMA journal_mode=WAL").fetchone()
            if mode and str(mode[0]).lower() != "wal":
                logger.warning("SQLite WAL unavailable; using %s", mode[0])
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA secure_delete=ON")
            self._conn.executescript(_SCHEMA)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._migrate()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        _secure_sqlite(path)

    def _migrate(self) -> None:
        """Bump the recorded router schema version forward (T09: v1 -> v2, v3 subagent_role)."""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(turns)").fetchall()}
        for name, sql_type in (
            ("subagent_role", "TEXT"),
            ("executor_kind", "TEXT"),
            ("capability", "TEXT"),
            ("truncated", "INT DEFAULT 0"),
        ):
            if name not in cols:
                self._conn.execute(f"ALTER TABLE turns ADD COLUMN {name} {sql_type}")
        ccols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(cooldowns)").fetchall()
        }
        if "updated_ts" not in ccols:
            self._conn.execute("ALTER TABLE cooldowns ADD COLUMN updated_ts REAL")
        usage_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(usage)")}
        for name, sql_type in (
            ("cache_read_tokens", "INT"),
            ("cache_write_tokens", "INT"),
            ("session_cost_usd", "REAL"),
            ("native_id", "TEXT"),
            ("cost_class", "TEXT"),
            ("cost_status", "TEXT"),
            ("provider_record_id", "TEXT"),
            ("served_model", "TEXT"),
        ):
            if name not in usage_cols:
                self._conn.execute(f"ALTER TABLE usage ADD COLUMN {name} {sql_type}")
        self._conn.execute(
            "INSERT INTO schema_versions(component, version) VALUES('router', ?) "
            "ON CONFLICT(component) DO UPDATE SET version=excluded.version "
            "WHERE excluded.version > schema_versions.version",
            (ROUTER_SCHEMA_VERSION,),
        )

    def _query(self, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _query_row(self, sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute(sql, params).fetchone()
        return dict(r) if r else None

    def _exec(self, sql: str, params: tuple | list = ()) -> None:
        with self._lock, self._conn:
            self._conn.execute(sql, params)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- sessions ------------------------------------------------------------
    def create_session(self, sid: str, title: str, workdir: str) -> None:
        self._exec(
            "INSERT INTO sessions(id, title, workdir, created_at) VALUES(?,?,?,?)",
            (sid, self._redact(title), workdir, time.time()),
        )

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self._query_row("SELECT * FROM sessions WHERE id=?", (sid,))

    def list_sessions(self) -> list[dict[str, Any]]:
        return self._query("SELECT * FROM sessions ORDER BY created_at DESC")

    def latest_session_for_workdir(self, workdir: str | Path) -> dict[str, Any] | None:
        """Find the most recent session created for a normalized workdir."""
        target_path = str(Path(workdir).expanduser().resolve())
        direct = self._query_row(
            "SELECT * FROM sessions WHERE workdir=? ORDER BY created_at DESC LIMIT 1",
            (target_path,),
        )
        if direct is not None:
            return direct
        rows = self._query("SELECT * FROM sessions ORDER BY created_at DESC")
        for row in rows:
            row_wd = row.get("workdir")
            if not row_wd:
                continue
            try:
                if str(Path(row_wd).expanduser().resolve()) == target_path:
                    return row
            except Exception:
                if str(row_wd) == target_path:
                    return row
        return None

    def pin(self, sid: str, executor_id: str | None, tier: int | None) -> None:
        self._exec(
            "UPDATE sessions SET pinned_executor=?, tier=? WHERE id=?", (executor_id, tier, sid)
        )

    def set_lease(self, sid: str, owner: str | None, until: float | None) -> None:
        self._exec("UPDATE sessions SET lock_owner=?, lock_until=? WHERE id=?", (owner, until, sid))

    def acquire_lease(self, sid: str, owner: str, until_ts: float, now_ts: float) -> bool:
        """Single-row CAS (T09): free, expired, or already-ours -> claimed; else False."""
        with self._lock, self._conn:
            c = self._conn.execute(
                "UPDATE sessions SET lock_owner=?, lock_until=? WHERE id=? "
                "AND (lock_owner IS NULL OR lock_until <= ? OR lock_owner = ?)",
                (owner, until_ts, sid, now_ts, owner),
            )
            return c.rowcount == 1

    def renew_lease(
        self, sid: str, owner: str, until_ts: float, now_ts: float | None = None
    ) -> bool:
        """Renew only an unbroken, unexpired lease: never re-claim a free/expired/foreign lease."""
        now = time.time() if now_ts is None else now_ts
        with self._lock, self._conn:
            c = self._conn.execute(
                "UPDATE sessions SET lock_until=? WHERE id=? AND lock_owner=? AND lock_until > ?",
                (until_ts, sid, owner, now),
            )
            return c.rowcount == 1

    def release_lease(self, sid: str, owner: str) -> None:
        """Owner-checked release: another owner's lease is never touched (T09)."""
        sql = "UPDATE sessions SET lock_owner=NULL, lock_until=NULL WHERE id=? AND lock_owner=?"
        self._exec(sql, (sid, owner))

    def set_summary(self, sid: str, summary: str, upto: int, owner: str | None = None) -> None:
        clean = self._redact(summary)
        if owner is None:
            self._exec(
                "UPDATE sessions SET summary=?, summary_upto=? WHERE id=?", (clean, upto, sid)
            )
            return
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET summary=?, summary_upto=? WHERE id=? AND lock_owner=?",
                (clean, upto, sid, owner),
            )
        if cur.rowcount != 1:
            raise LeaseLost(f"lease lost for session {sid}")

    # -- turns ---------------------------------------------------------------
    def append_turn(
        self,
        sid: str,
        idx: int,
        role: str,
        text: str,
        executor_id: str,
        stop: str,
        subagent_role: str | None = None,
        owner: str | None = None,
        *,
        executor_kind: str | None = None,
        capability: str | None = None,
        truncated: bool = False,
    ) -> None:
        clean = self._redact(text)
        trunc_i = int(bool(truncated))
        if owner is None:
            self._exec(
                "INSERT INTO turns(session_id, idx, role, text, executor_id, stop, created_at, "
                "subagent_role, executor_kind, capability, truncated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    idx,
                    role,
                    clean,
                    executor_id,
                    stop,
                    time.time(),
                    subagent_role,
                    executor_kind,
                    capability,
                    trunc_i,
                ),
            )
            return
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO turns(session_id, idx, role, text, executor_id, stop, created_at, "
                "subagent_role, executor_kind, capability, truncated) "
                "SELECT ?,?,?,?,?,?,?,?,?,?,? "
                "WHERE EXISTS(SELECT 1 FROM sessions WHERE id=? AND lock_owner=?)",
                (
                    sid,
                    idx,
                    role,
                    clean,
                    executor_id,
                    stop,
                    time.time(),
                    subagent_role,
                    executor_kind,
                    capability,
                    trunc_i,
                    sid,
                    owner,
                ),
            )
        if cur.rowcount != 1:
            raise LeaseLost(f"lease lost for session {sid}")

    def turns(self, sid: str, since_idx: int = 0) -> list[dict[str, Any]]:
        return self._query(
            "SELECT * FROM turns WHERE session_id=? AND idx>=? ORDER BY idx", (sid, since_idx)
        )

    def next_turn_idx(self, sid: str) -> int:
        """MAX(idx)+1 across all stored turns — gap/order tolerant (T09)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(idx) + 1, 0) FROM turns WHERE session_id=?", (sid,)
            ).fetchone()
        return int(row[0])

    # -- native sessions -----------------------------------------------------
    def set_native(
        self,
        sid: str,
        executor_id: str,
        native_id: str,
        last_turn_idx: int,
        owner: str | None = None,
    ) -> None:
        clean_nid = self._redact(native_id) if native_id else native_id
        if owner is None:
            self._exec(
                "INSERT INTO native_sessions(session_id, executor_id, native_id, last_turn_idx) "
                "VALUES(?,?,?,?) ON CONFLICT(session_id, executor_id) "
                "DO UPDATE SET native_id=excluded.native_id, last_turn_idx=excluded.last_turn_idx",
                (sid, executor_id, clean_nid, last_turn_idx),
            )
            return
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO native_sessions(session_id, executor_id, native_id, last_turn_idx) "
                "SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM sessions WHERE id=? AND lock_owner=?) "
                "ON CONFLICT(session_id, executor_id) "
                "DO UPDATE SET native_id=excluded.native_id, last_turn_idx=excluded.last_turn_idx",
                (sid, executor_id, clean_nid, last_turn_idx, sid, owner),
            )
        if cur.rowcount != 1:
            raise LeaseLost(f"lease lost for session {sid}")

    def get_native(self, sid: str, executor_id: str) -> dict[str, Any] | None:
        return self._query_row(
            "SELECT * FROM native_sessions WHERE session_id=? AND executor_id=?",
            (sid, executor_id),
        )

    # -- usage ---------------------------------------------------------------
    def record_usage(
        self,
        ts: float,
        executor_id: str,
        session_id: str,
        run_id: str | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        stop: str,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        session_cost_usd: float | None = None,
        native_id: str | None = None,
        cost_class: str | None = None,
        cost_status: str | None = None,
        provider_record_id: str | None = None,
        served_model: str | None = None,
    ) -> None:
        clean_nid = self._redact(native_id) if native_id else native_id
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._dup_usage(executor_id, clean_nid, provider_record_id, None):
                    self._conn.commit()
                    return
                self._conn.execute(
                    "INSERT INTO usage(ts, executor_id, session_id, run_id, input_tokens, "
                    "output_tokens, cost_usd, stop, cache_read_tokens, cache_write_tokens, "
                    "session_cost_usd, native_id, cost_class, cost_status, provider_record_id, "
                    "served_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ts,
                        executor_id,
                        session_id,
                        self._redact(run_id) if run_id else None,
                        input_tokens,
                        output_tokens,
                        cost_usd,
                        stop,
                        cache_read_tokens,
                        cache_write_tokens,
                        session_cost_usd,
                        clean_nid,
                        cost_class,
                        cost_status,
                        provider_record_id,
                        served_model,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def previous_session_cost(
        self, session_id: str, executor_id: str, native_id: str
    ) -> float | None:
        row = self._query_row(
            "SELECT session_cost_usd FROM usage WHERE session_id=? AND executor_id=? "
            "AND native_id=? AND session_cost_usd IS NOT NULL ORDER BY id DESC LIMIT 1",
            (session_id, executor_id, native_id),
        )
        return float(row["session_cost_usd"]) if row else None

    def reserve_usage(
        self,
        ts: float,
        executor_id: str,
        session_id: str,
        run_id: str | None,
        rpm: int | None = None,
        rpd: int | None = None,
    ) -> int | None:
        """Atomically reserve an in-flight request slot; None when a limit is full."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if rpm is not None:
                    count = self._conn.execute(
                        "SELECT COUNT(*) FROM usage WHERE executor_id=? AND ts>=?",
                        (executor_id, ts - 60),
                    ).fetchone()[0]
                    if int(count) >= rpm:
                        self._conn.rollback()
                        return None
                if rpd is not None:
                    count = self._conn.execute(
                        "SELECT COUNT(*) FROM usage WHERE executor_id=? AND ts>=?",
                        (executor_id, ts - 86400),
                    ).fetchone()[0]
                    if int(count) >= rpd:
                        self._conn.rollback()
                        return None
                cur = self._conn.execute(
                    "INSERT INTO usage(ts, executor_id, session_id, run_id, input_tokens, "
                    "output_tokens, cost_usd, stop) VALUES(?,?,?,?,0,0,0,'reserved')",
                    (ts, executor_id, session_id, self._redact(run_id) if run_id else None),
                )
                self._conn.commit()
                return int(cur.lastrowid)
            except Exception:
                self._conn.rollback()
                raise

    def finalize_usage(
        self,
        usage_id: int,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float | None,
        stop: str,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        session_cost_usd: float | None = None,
        native_id: str | None = None,
        cost_class: str | None = None,
        cost_status: str | None = None,
        provider_record_id: str | None = None,
        served_model: str | None = None,
    ) -> None:
        clean_nid = self._redact(native_id) if native_id else native_id
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                erow = self._conn.execute(
                    "SELECT executor_id FROM usage WHERE id=?", (usage_id,)
                ).fetchone()
                if self._dup_usage(
                    erow["executor_id"] if erow else None, clean_nid, provider_record_id, usage_id
                ):
                    self._conn.execute(
                        "UPDATE usage SET input_tokens=0, output_tokens=0, cost_usd=0.0, "
                        "cost_status='duplicate', stop=? WHERE id=?",
                        (stop, usage_id),
                    )
                    self._conn.commit()
                    return
                self._conn.execute(
                    "UPDATE usage SET input_tokens=?, output_tokens=?, cost_usd=?, stop=?, "
                    "cache_read_tokens=?, cache_write_tokens=?, session_cost_usd=?, native_id=?, "
                    "cost_class=?, cost_status=?, provider_record_id=?, served_model=? WHERE id=?",
                    (
                        input_tokens,
                        output_tokens,
                        cost_usd,
                        stop,
                        cache_read_tokens,
                        cache_write_tokens,
                        session_cost_usd,
                        clean_nid,
                        cost_class,
                        cost_status,
                        provider_record_id,
                        served_model,
                        usage_id,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _dup_usage(
        self,
        executor_id: str | None,
        native_id: str | None,
        provider_record_id: str | None,
        usage_id: int | None,
    ) -> bool:
        if not provider_record_id:
            return False
        sql = (
            "SELECT 1 FROM usage WHERE executor_id=? AND native_id IS ? "
            "AND provider_record_id=? AND stop != 'reserved'"
        )
        params: list[Any] = [executor_id, native_id, provider_record_id]
        if usage_id is not None:
            sql += " AND id != ?"
            params.append(usage_id)
        return self._conn.execute(sql, params).fetchone() is not None

    def spend_summary(
        self,
        since_ts: float,
        run_id: str | None = None,
        cost_classes: set[CostClass] | set[str] | None = None,
    ) -> SpendSummary:
        where = ["ts >= ?", "stop != 'reserved'"]
        params: list[Any] = [since_ts]
        if run_id is not None:
            where.append("run_id = ?")
            params.append(self._redact(run_id))
        if cost_classes is not None:
            vals = [c.value if isinstance(c, CostClass) else str(c) for c in cost_classes]
            if not vals:
                return SpendSummary()
            where.append(f"cost_class IN ({','.join('?' for _ in vals)})")
            params.extend(vals)
        cond = " AND ".join(where)
        unpriced = (
            "cost_status = 'unknown' OR (cost_usd IS NULL AND "
            "(cost_status IS NULL OR cost_status != 'reported') AND "
            "(input_tokens > 0 OR output_tokens > 0))"
        )
        with self._lock:
            row = self._conn.execute(
                f"SELECT COALESCE(SUM(cost_usd),0) AS total FROM usage WHERE {cond}", params
            ).fetchone()
            urow = self._conn.execute(
                f"SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS it, "
                f"COALESCE(SUM(output_tokens),0) AS ot FROM usage WHERE {cond} AND ({unpriced})",
                params,
            ).fetchone()
        return SpendSummary(
            total_usd=float(row["total"]),
            unpriced_calls=int(urow["calls"]),
            unpriced_input_tokens=int(urow["it"]),
            unpriced_output_tokens=int(urow["ot"]),
        )

    def release_usage(self, usage_id: int) -> None:
        self._exec("DELETE FROM usage WHERE id=? AND stop='reserved'", (usage_id,))

    def usage_count(self, executor_id: str, since_ts: float) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM usage WHERE executor_id=? AND ts>=?", (executor_id, since_ts)
            ).fetchone()
        return int(row[0])

    def spend(self, since_ts: float, run_id: str | None = None) -> float:
        sql = "SELECT COALESCE(SUM(cost_usd),0) FROM usage WHERE ts>=?"
        params: list[Any] = [since_ts]
        if run_id is not None:
            sql += " AND run_id=?"
            params.append(self._redact(run_id))
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return float(row[0])

    def oldest_usage_ts(self, executor_id: str, since_ts: float) -> float | None:
        return self.nth_oldest_usage_ts(executor_id, since_ts, offset=0)

    def nth_oldest_usage_ts(
        self, executor_id: str, since_ts: float, offset: int = 0
    ) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT ts FROM usage WHERE executor_id=? AND ts>=? "
                "ORDER BY ts ASC LIMIT 1 OFFSET ?",
                (executor_id, since_ts, max(0, offset)),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def delete_session(self, sid: str, *, force: bool = False, delete_usage: bool = False) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT lock_owner, lock_until FROM sessions WHERE id=?", (sid,)
                ).fetchone()
                if (
                    row is not None
                    and row["lock_owner"]
                    and float(row["lock_until"] or 0) > time.time()
                    and not force
                ):
                    raise LeaseLost(f"session {sid} has an active lease")
                self._conn.execute("DELETE FROM turns WHERE session_id=?", (sid,))
                self._conn.execute("DELETE FROM native_sessions WHERE session_id=?", (sid,))
                if delete_usage:
                    self._conn.execute("DELETE FROM usage WHERE session_id=?", (sid,))
                self._conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def prune_sessions(self, before_ts: float, *, delete_usage: bool = True) -> int:
        """Delete idle sessions older than a cutoff; never removes an active lease."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT id FROM sessions WHERE created_at < ? "
                    "AND (lock_owner IS NULL OR lock_until IS NULL OR lock_until <= ?)",
                    (before_ts, now),
                ).fetchall()
                ids = [str(r["id"]) for r in rows]
                for sid in ids:
                    self._conn.execute("DELETE FROM turns WHERE session_id=?", (sid,))
                    self._conn.execute("DELETE FROM native_sessions WHERE session_id=?", (sid,))
                    if delete_usage:
                        self._conn.execute("DELETE FROM usage WHERE session_id=?", (sid,))
                    self._conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
                self._conn.commit()
                return len(ids)
            except Exception:
                self._conn.rollback()
                raise

    def prune_usage(self, before_ts: float) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM usage WHERE ts < ?", (before_ts,))
            return int(cur.rowcount if cur.rowcount >= 0 else 0)

    # -- cooldowns -----------------------------------------------------------
    def set_cooldown(
        self,
        executor_id: str,
        until_ts: float,
        strikes: int,
        reason: str,
        updated_ts: float | None = None,
    ) -> None:
        self._exec(
            "INSERT INTO cooldowns(executor_id, until_ts, strikes, reason, updated_ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(executor_id) DO UPDATE SET "
            "until_ts=MAX(cooldowns.until_ts, excluded.until_ts), "
            "strikes=MAX(cooldowns.strikes, excluded.strikes), "
            "reason=CASE WHEN excluded.until_ts >= cooldowns.until_ts "
            "THEN excluded.reason ELSE cooldowns.reason END, "
            "updated_ts=MAX(COALESCE(cooldowns.updated_ts, 0), excluded.updated_ts)",
            (executor_id, until_ts, strikes, reason, updated_ts or time.time()),
        )

    def set_cooldown_at_least(
        self, executor_id: str, now_ts: float, delay_s: float, reason: str
    ) -> float:
        """Extend a cooldown without changing strikes or overwriting a longer reason."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                until_ts = now_ts + max(0, delay_s)
                self._conn.execute(
                    "INSERT INTO cooldowns(executor_id, until_ts, strikes, reason, updated_ts) "
                    "VALUES(?,?,0,?,?) ON CONFLICT(executor_id) DO UPDATE SET "
                    "until_ts=MAX(cooldowns.until_ts, excluded.until_ts), "
                    "reason=CASE WHEN excluded.until_ts > cooldowns.until_ts "
                    "THEN excluded.reason ELSE cooldowns.reason END, "
                    "updated_ts=MAX(COALESCE(cooldowns.updated_ts, 0), excluded.updated_ts)",
                    (executor_id, until_ts, reason, now_ts),
                )
                row = self._conn.execute(
                    "SELECT until_ts FROM cooldowns WHERE executor_id=?", (executor_id,)
                ).fetchone()
                self._conn.commit()
                return float(row[0])
            except Exception:
                self._conn.rollback()
                raise

    def record_cooldown_failure(
        self,
        executor_id: str,
        now_ts: float,
        base_delay_s: float,
        ladder: list[int],
        reason: str,
    ) -> float:
        """Atomically increment strikes and extend (never shorten) a cooldown."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT until_ts, strikes, reason FROM cooldowns WHERE executor_id=?",
                    (executor_id,),
                ).fetchone()
                strikes = int(row["strikes"] or 0) + 1 if row else 1
                ladder_delay = ladder[min(strikes - 1, len(ladder) - 1)] if ladder else 0
                delay = max(base_delay_s, ladder_delay) if base_delay_s > 0 else ladder_delay
                until_ts = now_ts + max(delay, 0)
                existing_until = float(row["until_ts"] or 0) if row else 0.0
                if existing_until > until_ts:
                    until_ts = existing_until
                    reason = str(row["reason"] or reason) if row else reason
                self._conn.execute(
                    "INSERT INTO cooldowns(executor_id, until_ts, strikes, reason, updated_ts) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(executor_id) DO UPDATE SET "
                    "until_ts=excluded.until_ts, strikes=excluded.strikes, "
                    "reason=excluded.reason, updated_ts=excluded.updated_ts",
                    (executor_id, until_ts, strikes, reason, now_ts),
                )
                self._conn.commit()
                return until_ts
            except Exception:
                self._conn.rollback()
                raise

    def clear_cooldown_if_not_newer(self, executor_id: str, started_ts: float) -> None:
        """Clear only when the cooldown predates this successful physical attempt."""
        self._exec(
            "DELETE FROM cooldowns WHERE executor_id=? AND (updated_ts IS NULL OR updated_ts <= ?)",
            (executor_id, started_ts),
        )

    def get_cooldown(self, executor_id: str) -> dict[str, Any] | None:
        return self._query_row("SELECT * FROM cooldowns WHERE executor_id=?", (executor_id,))

    def clear_cooldown(self, executor_id: str | None = None) -> None:
        p = (executor_id,) if executor_id else ()
        self._exec("DELETE FROM cooldowns WHERE executor_id=?" if p else "DELETE FROM cooldowns", p)

    def all_cooldowns(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Active cooldowns (until_ts > now) — []-safe when now_ts is None (T09)."""
        if now_ts is None:
            return self._query("SELECT * FROM cooldowns ORDER BY executor_id")
        return self._query(
            "SELECT * FROM cooldowns WHERE until_ts > ? ORDER BY until_ts", (now_ts,)
        )

    def recent_stops(self, executor_id: str, since_ts: float) -> list[str]:
        """Stops recorded for an executor since a timestamp, oldest first (T09/T10 K1)."""
        return [
            str(r["stop"] or "")
            for r in self._query(
                "SELECT stop FROM usage WHERE executor_id=? AND ts>=? AND stop!='reserved' "
                "ORDER BY ts",
                (executor_id, since_ts),
            )
        ]

    # -- executor overrides (benchmark watchdog) ------------------------------
    def set_executor_override(
        self,
        executor_id: str,
        status: str,
        enabled_override: int | None = None,
        priority_override: int | None = None,
        latency_s: float | None = None,
        detail: str | None = None,
    ) -> None:
        sql = (
            "INSERT INTO executor_overrides("
            "executor_id, status, enabled_override, priority_override, "
            "latency_s, checked_at, detail) VALUES(?,?,?,?,?,?,?) ON CONFLICT(executor_id) "
            "DO UPDATE SET status=excluded.status, enabled_override=excluded.enabled_override, "
            "priority_override=excluded.priority_override, latency_s=excluded.latency_s, "
            "checked_at=excluded.checked_at, detail=excluded.detail"
        )
        clean = self._redact(detail) if detail else None
        vals = (
            executor_id,
            status,
            enabled_override,
            priority_override,
            latency_s,
            time.time(),
            clean,
        )
        self._exec(sql, vals)

    def get_executor_overrides(self) -> dict[str, dict[str, Any]]:
        return {str(r["executor_id"]): r for r in self._query("SELECT * FROM executor_overrides")}

    def replace_executor_overrides(
        self, records: list[dict[str, Any]], target_ids: list[str] | None = None
    ) -> None:
        """Persist one complete benchmark generation atomically."""
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM executor_overrides")
            for rec in records:
                detail = self._redact(str(rec.get("detail") or "")) or None
                self._conn.execute(
                    "INSERT INTO executor_overrides(executor_id, status, enabled_override, "
                    "priority_override, latency_s, checked_at, detail) VALUES(?,?,?,?,?,?,?)",
                    (
                        rec["executor_id"],
                        rec["status"],
                        rec.get("enabled_override"),
                        rec.get("priority_override"),
                        rec.get("latency_s"),
                        now,
                        detail,
                    ),
                )

    def clear_executor_override(self, executor_id: str) -> None:
        self._exec("DELETE FROM executor_overrides WHERE executor_id=?", (executor_id,))
