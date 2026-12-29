"""SQLite backend for the loome data store port (see core/store/README.md).

One database file per machine. Python standard library only. The file uses
journal_mode=DELETE so it stays a single file that git can carry and a merge
driver can open.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = 1

_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS versions (
    hash TEXT PRIMARY KEY, id TEXT NOT NULL, kind TEXT NOT NULL,
    parents TEXT NOT NULL, rev INTEGER NOT NULL, data TEXT NOT NULL,
    device TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS versions_id ON versions(id);
CREATE TABLE IF NOT EXISTS version_ctx (hash TEXT PRIMARY KEY, ctx TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, alias TEXT NOT NULL,
    head TEXT NOT NULL REFERENCES versions(hash));
CREATE INDEX IF NOT EXISTS records_alias ON records(alias);
CREATE INDEX IF NOT EXISTS records_kind ON records(kind);
CREATE TABLE IF NOT EXISTS conflicts (
    id TEXT NOT NULL, theirs TEXT NOT NULL, detected_at TEXT NOT NULL,
    PRIMARY KEY (id, theirs));
CREATE TABLE IF NOT EXISTS link_events (
    event_id TEXT PRIMARY KEY, src TEXT NOT NULL, rel TEXT NOT NULL,
    dst TEXT NOT NULL, op TEXT NOT NULL, removes TEXT NOT NULL,
    device TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS link_events_src ON link_events(src, rel);
CREATE INDEX IF NOT EXISTS link_events_dst ON link_events(dst, rel);
CREATE TABLE IF NOT EXISTS ops (op_id TEXT PRIMARY KEY, digest TEXT NOT NULL, result TEXT NOT NULL);
"""


class StoreError(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _version(row) -> dict:
    return {"hash": row["hash"], "id": row["id"], "kind": row["kind"],
            "parents": json.loads(row["parents"]), "rev": row["rev"],
            "data": json.loads(row["data"]), "device": row["device"], "at": row["at"]}


def _upgrade(conn: sqlite3.Connection) -> None:
    """Add the version_ctx table to a store made before it existed. It is a table of its own
    (not a column of versions), so an older loome on the same file keeps reading and writing."""
    conn.execute("CREATE TABLE IF NOT EXISTS version_ctx (hash TEXT PRIMARY KEY, ctx TEXT NOT NULL)")


def _event(row) -> dict:
    return {"event_id": row["event_id"], "src": row["src"], "rel": row["rel"], "dst": row["dst"],
            "op": row["op"], "removes": json.loads(row["removes"]),
            "device": row["device"], "at": row["at"]}


class Backend:
    """A handle on one database. All methods except tx() assume an open transaction."""

    def __init__(self, conn: sqlite3.Connection, readonly: bool = False):
        self.conn = conn
        self.readonly = readonly

    # -- lifecycle ---------------------------------------------------------

    @contextmanager
    def tx(self, dry_run: bool = False):
        # IMMEDIATE takes the write lock up front so concurrent writers queue
        # instead of failing halfway; a read-only handle cannot take it.
        self.conn.execute("BEGIN" if self.readonly else "BEGIN IMMEDIATE")
        try:
            yield self
        except BaseException:
            self.conn.rollback()
            raise
        else:
            if dry_run:
                self.conn.rollback()
            else:
                self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def device_id(self) -> str:
        return self.meta("device") or ""

    # -- versions and records ---------------------------------------------

    def _ctx(self, hashes: list[str]) -> dict[str, dict]:
        """The writer's branch and repo of these versions (only those written after it was recorded)."""
        try:
            rows = self.conn.execute(
                f"SELECT hash, ctx FROM version_ctx WHERE hash IN ({','.join('?' * len(hashes))})", hashes)
            return {r[0]: json.loads(r[1]) for r in rows}
        except sqlite3.OperationalError:  # a read-only store made before the table existed
            return {}

    def get_version(self, h: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM versions WHERE hash=?", (h,)).fetchone()
        return {**_version(row), **self._ctx([h]).get(h, {})} if row else None

    def versions(self, ident: str) -> list[dict]:
        out = [_version(r) for r in
               self.conn.execute("SELECT * FROM versions WHERE id=? ORDER BY rev, hash", (ident,))]
        ctx = self._ctx([v["hash"] for v in out]) if out else {}
        return [{**v, **ctx.get(v["hash"], {})} for v in out]

    def put_version(self, v: dict) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO versions VALUES (?,?,?,?,?,?,?,?)",
            (v["hash"], v["id"], v["kind"], json.dumps(v["parents"]), v["rev"],
             json.dumps(v["data"], ensure_ascii=False, sort_keys=True), v["device"], v["at"]))
        # The writer's branch and repo (outside the hash): a copy that has none takes the other's,
        # and two different ones settle on the smallest, so every store ends with the same.
        ctx = {k: v[k] for k in ("branch", "repo") if isinstance(v.get(k), str)}
        if ctx:
            mine = json.dumps(ctx, sort_keys=True)
            row = self.conn.execute("SELECT ctx FROM version_ctx WHERE hash=?", (v["hash"],)).fetchone()
            if row is None or mine < row[0]:
                self.conn.execute("INSERT OR REPLACE INTO version_ctx VALUES (?,?)", (v["hash"], mine))
        return cur.rowcount == 1

    def get_record(self, ident: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM records WHERE id=?", (ident,)).fetchone()
        return dict(row) if row else None

    def records(self, kind: str | None = None) -> list[dict]:
        if kind:
            rows = self.conn.execute("SELECT * FROM records WHERE kind=? ORDER BY id", (kind,))
        else:
            rows = self.conn.execute("SELECT * FROM records ORDER BY id")
        return [dict(r) for r in rows]

    def find_alias(self, alias: str) -> list[str]:
        rows = self.conn.execute("SELECT id FROM records WHERE alias=? COLLATE NOCASE", (alias,))
        return [r[0] for r in rows]

    def find_prefix(self, prefix: str) -> list[str]:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute("SELECT id FROM records WHERE id LIKE ? ESCAPE '\\'", (escaped + "%",))
        return [r[0] for r in rows]

    def set_head(self, ident: str, kind: str, alias: str, head: str) -> None:
        self.conn.execute(
            "INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET head=excluded.head",
            (ident, kind, alias, head))

    # -- conflicts ---------------------------------------------------------

    def add_conflict(self, ident: str, theirs: str, at: str) -> bool:
        cur = self.conn.execute("INSERT OR IGNORE INTO conflicts VALUES (?,?,?)", (ident, theirs, at))
        return cur.rowcount == 1

    def conflicts(self, ident: str | None = None) -> list[dict]:
        if ident:
            rows = self.conn.execute("SELECT * FROM conflicts WHERE id=? ORDER BY theirs", (ident,))
        else:
            rows = self.conn.execute("SELECT * FROM conflicts ORDER BY id, theirs")
        return [dict(r) for r in rows]

    def clear_conflicts(self, ident: str) -> None:
        self.conn.execute("DELETE FROM conflicts WHERE id=?", (ident,))

    # -- links -------------------------------------------------------------

    def put_link_event(self, e: dict) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO link_events VALUES (?,?,?,?,?,?,?,?)",
            (e["event_id"], e["src"], e["rel"], e["dst"], e["op"], json.dumps(e["removes"]),
             e["device"], e["at"]))
        return cur.rowcount == 1

    def link_events(self) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM link_events ORDER BY at, event_id")
        return [_event(r) for r in rows]

    # -- idempotent operations ----------------------------------------------

    def get_op(self, op_id: str) -> tuple[str, dict] | None:
        row = self.conn.execute("SELECT digest, result FROM ops WHERE op_id=?", (op_id,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def put_op(self, op_id: str, digest: str, result: dict) -> None:
        self.conn.execute("INSERT INTO ops VALUES (?,?,?)",
                          (op_id, digest, json.dumps(result, ensure_ascii=False, sort_keys=True)))


def _connect(path: str, uri: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(path, uri=uri, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _check(conn: sqlite3.Connection, path: str) -> None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            raise StoreError("busy", f"data store is busy: {path}: {exc}") from exc
        if "no such table" in msg:
            raise StoreError("storage", f"not a loome data store: {path}") from exc
        raise StoreError("storage", f"data store error on {path}: {exc}") from exc
    except sqlite3.DatabaseError as exc:
        raise StoreError("storage", f"not a loome data store: {path}") from exc
    if not row or row[0] != str(SCHEMA):
        raise StoreError("schema", f"unsupported store schema in {path}")


def init(path: Path, device_id: str) -> Backend:
    """Create the database if missing; an existing one is opened unchanged."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _connect(str(path))
    conn.execute("PRAGMA journal_mode=DELETE")
    # Decide and create inside one exclusive transaction, so concurrent or
    # interrupted inits leave either no schema or a complete one.
    conn.execute("BEGIN EXCLUSIVE")
    try:
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if not has_meta:
            if conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                raise StoreError("storage", f"{path} is a database that is not a loome data store")
            for stmt in filter(str.strip, _DDL.split(";")):
                conn.execute(stmt)
            conn.executemany("INSERT INTO meta VALUES (?,?)",
                             [("schema", str(SCHEMA)), ("device", device_id)])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    _check(conn, str(path))
    _upgrade(conn)
    return Backend(conn)


MAGIC = b"SQLite format 3\x00"


def is_store_file(path: Path) -> bool:
    """True when the file is a database this backend can open (checked by content, not name)."""
    try:
        with open(path, "rb") as fh:
            return fh.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def open_store(path: Path, readonly: bool = False) -> Backend:
    if not path.is_file():
        raise StoreError("uninitialized", f"no data store at {path}; run `loome data init`")
    if readonly:
        conn = _connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    else:
        conn = _connect(str(path))
    _check(conn, str(path))
    if not readonly:
        _upgrade(conn)
    return Backend(conn, readonly=readonly)


def open_memory(device_id: str = "import") -> Backend:
    conn = _connect(":memory:")
    conn.executescript(_DDL)
    conn.executemany("INSERT INTO meta VALUES (?,?)", [("schema", str(SCHEMA)), ("device", device_id)])
    return Backend(conn)
