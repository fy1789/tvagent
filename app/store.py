"""SQLite persistence: offline job queue and event history.

Small enough that a single connection with a threading lock is simpler and
faster than pulling in an async driver. All blocking calls are pushed to a
worker thread so the event loop stays free.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,
    payload    TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    created_at REAL    NOT NULL,
    updated_at REAL    NOT NULL,
    error      TEXT,
    warning    TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS apps (
    package      TEXT PRIMARY KEY,
    label        TEXT,
    version_name TEXT,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    package            TEXT NOT NULL,
    kind               TEXT NOT NULL,
    spec               TEXT NOT NULL,
    asset_pattern      TEXT,
    version_regex      TEXT,
    include_prerelease INTEGER NOT NULL DEFAULT 0,
    auto_install       INTEGER NOT NULL DEFAULT 0,
    enabled            INTEGER NOT NULL DEFAULT 1,
    latest_version     TEXT,
    latest_url         TEXT,
    latest_asset       TEXT,
    checked_at         REAL,
    last_error         TEXT,
    created_at         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
    source_id INTEGER PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    url TEXT NOT NULL,
    state TEXT NOT NULL,
    requested INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    warning TEXT,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    created_at REAL    NOT NULL,
    data       TEXT    NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await asyncio.to_thread(self._connect)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        transfer_columns = {row["name"] for row in conn.execute("PRAGMA table_info(transfers)")}
        if "apk_version" not in transfer_columns:
            conn.execute("ALTER TABLE transfers ADD COLUMN apk_version TEXT")
        if "warning" not in transfer_columns:
            conn.execute("ALTER TABLE transfers ADD COLUMN warning TEXT")
        job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
        if "warning" not in job_columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN warning TEXT")
        if "installed_tag" not in {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}:
            with conn:
                conn.execute("BEGIN")
                conn.execute("ALTER TABLE sources ADD COLUMN installed_tag TEXT")
                conn.execute("ALTER TABLE sources ADD COLUMN tag_device_version TEXT")
                conn.execute(
                    "UPDATE sources SET (installed_tag, tag_device_version) = "
                    "(SELECT version, apk_version FROM transfers WHERE source_id=sources.id "
                    "AND state='done' AND apk_version IS NOT NULL) WHERE kind='github'"
                )
        conn.commit()
        return conn

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await asyncio.to_thread(conn.close)

    # -- jobs --------------------------------------------------------------
    async def enqueue(self, kind: str, payload: dict[str, Any]) -> int:
        return await self._write(
            "INSERT INTO jobs(kind, payload, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?)",
            (kind, json.dumps(payload, ensure_ascii=False), "pending", time.time(), time.time()),
        )

    @staticmethod
    def _job(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        return item

    async def claim_next(self) -> dict[str, Any] | None:
        def claim() -> dict[str, Any] | None:
            conn = self._require()
            with conn:
                row = conn.execute(
                    "UPDATE jobs SET status='running', attempts=attempts+1, updated_at=? "
                    "WHERE id=(SELECT id FROM jobs WHERE status='pending' ORDER BY id LIMIT 1) "
                    "RETURNING *", (time.time(),)
                ).fetchone()
                return self._job(row) if row else None

        async with self._lock:
            return await asyncio.to_thread(claim)

    async def finish(
        self,
        job_id: int,
        status: str,
        error: str | None = None,
        warning: str | None = None,
    ) -> None:
        await self._write(
            "UPDATE jobs SET status=?, error=?, warning=?, updated_at=? WHERE id=?",
            (status, error, warning, time.time(), job_id),
        )

    async def active_upload_paths(self) -> set[str]:
        """Paths still referenced by a queued or running job."""
        rows = await self._read(
            "SELECT payload FROM jobs WHERE status IN ('pending','running')"
        )
        paths: set[str] = set()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except ValueError:
                continue
            path = payload.get("path")
            if path:
                paths.add(str(path))
        return paths

    async def recover_running(self) -> None:
        await self._write(
            "UPDATE jobs SET status='pending', updated_at=? WHERE status='running'", (time.time(),)
        )

    async def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._read(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [self._job(row) for row in rows]

    async def jobs_by_ids(self, job_ids: list[int]) -> dict[int, dict[str, Any]]:
        ids = sorted({int(jid) for jid in job_ids if isinstance(jid, int)})
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = await self._read(
            f"SELECT * FROM jobs WHERE id IN ({placeholders})", tuple(ids)
        )
        return {int(row["id"]): self._job(row) for row in rows}

    # -- events ------------------------------------------------------------
    async def add_event(self, kind: str, payload: dict[str, Any]) -> None:
        await self._write(
            "INSERT INTO events(ts, kind, payload) VALUES (?,?,?)",
            (time.time(), kind, json.dumps(payload, ensure_ascii=False)),
        )

    async def recent_events(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._read("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            out.append(item)
        return out

    # -- apps --------------------------------------------------------------
    async def upsert_app(
        self, package: str, label: str | None, version_name: str | None = None
    ) -> None:
        await self._write(
            "INSERT INTO apps(package, label, version_name, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(package) DO UPDATE SET "
            "label=COALESCE(excluded.label, apps.label), "
            "version_name=COALESCE(excluded.version_name, apps.version_name), "
            "updated_at=excluded.updated_at",
            (package, label, version_name, time.time()),
        )

    async def app_labels(self) -> dict[str, str]:
        rows = await self._read("SELECT package, label FROM apps WHERE label IS NOT NULL")
        return {row["package"]: row["label"] for row in rows}

    async def forget_app(self, package: str) -> None:
        await self._write("DELETE FROM apps WHERE package=?", (package,))

    async def known_apps(self) -> list[dict[str, Any]]:
        rows = await self._read(
            "SELECT package, label, version_name, updated_at FROM apps ORDER BY label"
        )
        return [dict(row) for row in rows]

    # -- sources -----------------------------------------------------------
    async def list_sources(self) -> list[dict[str, Any]]:
        rows = await self._read("SELECT * FROM sources ORDER BY id")
        return [dict(row) for row in rows]

    async def get_source(self, source_id: int) -> dict[str, Any] | None:
        rows = await self._read("SELECT * FROM sources WHERE id=?", (source_id,))
        return dict(rows[0]) if rows else None

    async def add_source(
        self,
        package: str,
        kind: str,
        spec: str,
        asset_pattern: str = "",
        version_regex: str = "",
        include_prerelease: bool = False,
        auto_install: bool = False,
    ) -> int:
        return await self._write(
            "INSERT INTO sources(package, kind, spec, asset_pattern, version_regex, "
            "include_prerelease, auto_install, enabled, created_at) "
            "VALUES (?,?,?,?,?,?,?,1,?)",
            (
                package,
                kind,
                spec,
                asset_pattern,
                version_regex,
                int(include_prerelease),
                int(auto_install),
                time.time(),
            ),
        )

    async def update_source(self, source_id: int, fields: dict[str, Any]) -> None:
        allowed = {
            "package",
            "kind",
            "spec",
            "asset_pattern",
            "version_regex",
            "include_prerelease",
            "auto_install",
            "enabled",
        }
        pairs = {k: v for k, v in fields.items() if k in allowed}
        if not pairs:
            return
        assignments = ", ".join(f"{key}=?" for key in pairs)
        if pairs.keys() & {"kind", "spec", "package", "asset_pattern"}:
            assignments += ", installed_tag=NULL, tag_device_version=NULL"
        await self._write(
            f"UPDATE sources SET {assignments} WHERE id=?",
            (*pairs.values(), source_id),
        )

    async def delete_source(self, source_id: int) -> None:
        await self._write("DELETE FROM sources WHERE id=?", (source_id,))

    async def set_release_baseline(self, source_id: int, tag: str | None, installed: str | None) -> None:
        await self._write(
            "UPDATE sources SET installed_tag=?, tag_device_version=? WHERE id=?",
            (tag, installed, source_id),
        )

    async def transfers(self) -> dict[int, dict[str, Any]]:
        rows = await self._read("SELECT * FROM transfers")
        return {row["source_id"]: dict(row) for row in rows}

    async def start_transfer(self, source_id: int, version: str, url: str, requested: bool) -> None:
        await self._write(
            "INSERT INTO transfers(source_id, version, url, state, requested) "
            "VALUES(?,?,?,'downloading',?) ON CONFLICT(source_id) DO UPDATE SET "
            "version=excluded.version, url=excluded.url, state='downloading', "
            "requested=excluded.requested, error=NULL, warning=NULL, attempts=0, apk_version=NULL",
            (source_id, version, url, int(requested)),
        )

    async def request_transfer(self, source_id: int) -> None:
        await self._write("UPDATE transfers SET requested=1 WHERE source_id=?", (source_id,))

    async def complete_transfer(self, source_id: int, installed: str) -> None:
        def complete() -> None:
            conn = self._require()
            with conn:
                conn.execute(
                    "UPDATE transfers SET state='done', apk_version=?, error=NULL, warning=NULL "
                    "WHERE source_id=?",
                    (installed, source_id),
                )
                conn.execute(
                    "UPDATE sources SET installed_tag=(SELECT version FROM transfers WHERE source_id=?), "
                    "tag_device_version=? WHERE id=? AND kind='github'",
                    (source_id, installed, source_id),
                )

        async with self._lock:
            await asyncio.to_thread(complete)

    async def transfer_state(
        self,
        source_id: int,
        state: str,
        error: str | None = None,
        warning: str | None = None,
    ) -> None:
        await self._write(
            "UPDATE transfers SET state=?,error=?,warning=?,attempts=attempts+? WHERE source_id=?",
            (state, error, warning, int(state == "installing"), source_id),
        )

    async def forget_transfer(self, source_id: int) -> None:
        await self._write("DELETE FROM transfers WHERE source_id=?", (source_id,))

    async def record_check(
        self,
        source_id: int,
        version: str | None,
        url: str | None,
        asset: str | None,
        error: str | None,
    ) -> None:
        if error:
            # A transient failure (rate limit, network) must not erase what we
            # already discovered; keep the last good version and only stamp the
            # error alongside it.
            await self._write(
                "UPDATE sources SET checked_at=?, last_error=? WHERE id=?",
                (time.time(), error, source_id),
            )
            return
        await self._write(
            "UPDATE sources SET latest_version=?, latest_url=?, latest_asset=?, "
            "checked_at=?, last_error=NULL WHERE id=?",
            (version, url, asset, time.time(), source_id),
        )

    async def set_app_version(self, package: str, version: str | None) -> None:
        await self._write(
            "UPDATE apps SET version_name=?, updated_at=? WHERE package=?",
            (version, time.time(), package),
        )

    async def app_versions(self) -> dict[str, str]:
        rows = await self._read(
            "SELECT package, version_name FROM apps WHERE version_name IS NOT NULL"
        )
        return {row["package"]: row["version_name"] for row in rows}

    # -- kv ----------------------------------------------------------------
    async def get_kv(self, key: str) -> str | None:
        rows = await self._read("SELECT value FROM kv WHERE key=?", (key,))
        return str(rows[0]["value"]) if rows else None

    async def set_kv(self, key: str, value: str) -> None:
        await self._write(
            "INSERT INTO kv(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, time.time()),
        )

    async def delete_kv(self, key: str) -> None:
        await self._write("DELETE FROM kv WHERE key=?", (key,))

    # -- snapshots ---------------------------------------------------------
    async def add_snapshot(self, name: str, data: dict[str, Any]) -> int:
        return await self._write(
            "INSERT INTO snapshots(name, created_at, data) VALUES (?,?,?)",
            (name, time.time(), json.dumps(data, ensure_ascii=False)),
        )

    async def list_snapshots(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._read(
            "SELECT id, name, created_at, data FROM snapshots ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        out = []
        for row in rows:
            data = json.loads(row["data"])
            out.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "created_at": row["created_at"],
                    "summary": {
                        "home": data.get("home"),
                        "disabled_count": len(data.get("apps_disabled") or []),
                        "settings_count": len(data.get("settings") or {}),
                        "sources_count": len(data.get("sources") or []),
                    },
                }
            )
        return out

    async def get_snapshot(self, snapshot_id: int) -> dict[str, Any] | None:
        rows = await self._read("SELECT * FROM snapshots WHERE id=?", (snapshot_id,))
        if not rows:
            return None
        row = dict(rows[0])
        row["data"] = json.loads(row["data"])
        return row

    async def delete_snapshot(self, snapshot_id: int) -> None:
        await self._write("DELETE FROM snapshots WHERE id=?", (snapshot_id,))

    # -- maintenance -------------------------------------------------------
    async def prune_history(
        self,
        *,
        events_keep_days: float = 14.0,
        events_max_rows: int = 5000,
        jobs_keep_days: float = 30.0,
        jobs_max_rows: int = 500,
    ) -> dict[str, int]:
        """Trim old events and completed/failed jobs while keeping active jobs intact."""
        now = time.time()
        event_cutoff = now - events_keep_days * 86400
        job_cutoff = now - jobs_keep_days * 86400

        def prune() -> dict[str, int]:
            conn = self._require()
            with conn:
                c1 = conn.execute("DELETE FROM events WHERE ts < ?", (event_cutoff,))
                c2 = conn.execute(
                    "DELETE FROM events WHERE id NOT IN "
                    "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                    (events_max_rows,),
                )
                c3 = conn.execute(
                    "DELETE FROM jobs WHERE status IN ('done','failed') AND updated_at < ?",
                    (job_cutoff,),
                )
                c4 = conn.execute(
                    "DELETE FROM jobs WHERE status IN ('done','failed') AND id NOT IN "
                    "(SELECT id FROM jobs WHERE status IN ('done','failed') ORDER BY id DESC LIMIT ?)",
                    (jobs_max_rows,),
                )
                return {
                    "events_deleted": max(0, c1.rowcount) + max(0, c2.rowcount),
                    "jobs_deleted": max(0, c3.rowcount) + max(0, c4.rowcount),
                }

        async with self._lock:
            return await asyncio.to_thread(prune)

    # -- plumbing ----------------------------------------------------------
    async def _write(self, sql: str, params: tuple) -> int:
        def execute() -> int:
            conn = self._require()
            with conn:
                cur = conn.execute(sql, params)
                return int(cur.lastrowid or 0)

        async with self._lock:
            return await asyncio.to_thread(execute)

    async def _read(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        async with self._lock:
            conn = self._require()
            return await asyncio.to_thread(lambda: conn.execute(sql, params).fetchall())

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store is not open")
        return self._conn
