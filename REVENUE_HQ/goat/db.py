"""Database connection, migrations, environment guard, small shared helpers."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import uuid

from . import timeutil

ROOT = pathlib.Path(__file__).resolve().parent.parent          # .../REVENUE_HQ
DEFAULT_DB = ROOT / "database" / "revenue_hq.db"
MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent / "migrations"
ENVIRONMENTS = ("production", "test")


class GoatError(Exception):
    """Base error for controlled refusals."""


class EnvironmentGuardError(GoatError):
    pass


class MigrationError(GoatError):
    pass


def db_path(path=None) -> pathlib.Path:
    if path:
        return pathlib.Path(path)
    env = os.environ.get("GOAT_DB")
    return pathlib.Path(env) if env else DEFAULT_DB


def home_for(db_file) -> pathlib.Path:
    """Directory that owns a database's backups/, reports/out/, execution_logs/, private/ and evidence/files/.

    The production database (REVENUE_HQ/database/revenue_hq.db) maps to REVENUE_HQ. Any other database maps to
    its own location, so test and temporary databases never write into (or back up) REVENUE_HQ's private data.
    """
    p = pathlib.Path(db_file).resolve()
    if os.environ.get("GOAT_HOME"):
        return pathlib.Path(os.environ["GOAT_HOME"])
    return p.parent.parent if p.parent.name == "database" else p.parent


def connect(path=None, *, readonly: bool = False) -> sqlite3.Connection:
    p = db_path(path)
    if readonly:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, isolation_level=None, timeout=15)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextlib.contextmanager
def tx(conn: sqlite3.Connection):
    """Atomic write transaction (BEGIN IMMEDIATE). Nested use joins the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def norm_text(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, default=str)


# ---------------------------------------------------------------- migrations

def applied_migrations(conn) -> dict:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL, checksum TEXT NOT NULL)")
    return {r["version"]: r["checksum"] for r in conn.execute("SELECT version, checksum FROM schema_migrations")}


def migrate(conn) -> list[str]:
    """Apply pending migrations atomically. Idempotent; refuses if an applied file was modified."""
    applied = applied_migrations(conn)
    done = []
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = f.stem
        sql = f.read_text(encoding="utf-8")
        checksum = sha256_text(sql)
        if version in applied:
            if applied[version] != checksum:
                raise MigrationError(f"migration {version} was modified after it was applied; create a new migration instead")
            continue
        if not re.fullmatch(r"[0-9]{4}_[a-z0-9_]+", version):
            raise MigrationError(f"bad migration filename {f.name}")
        script = (f"BEGIN;\n{sql}\nINSERT INTO schema_migrations(version, applied_at, checksum) "
                  f"VALUES ('{version}', '{timeutil.now_iso()}', '{checksum}');\nCOMMIT;")
        try:
            conn.executescript(script)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        done.append(version)
    return done


def schema_version(conn) -> str | None:
    try:
        r = conn.execute("SELECT max(version) v FROM schema_migrations").fetchone()
        return r["v"]
    except sqlite3.OperationalError:
        return None


# ---------------------------------------------------------------- meta / environment

def get_meta(conn, key, default=None):
    try:
        r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return r["value"] if r else default


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, str(value), timeutil.now_iso()),
    )


def environment(conn) -> str | None:
    return get_meta(conn, "environment")


def init_db(path=None, environment_name: str = "production") -> sqlite3.Connection:
    """Open (creating if needed), migrate, and stamp the environment. Refuses to change an existing stamp."""
    if environment_name not in ENVIRONMENTS:
        raise EnvironmentGuardError(f"unknown environment {environment_name}")
    conn = connect(path)
    migrate(conn)
    current = environment(conn)
    if current is None:
        with tx(conn):
            set_meta(conn, "environment", environment_name)
            set_meta(conn, "created_at", timeutil.now_iso())
    elif current != environment_name:
        conn.close()
        raise EnvironmentGuardError(f"database is stamped environment={current}, refusing to use it as {environment_name}")
    try:
        os.chmod(db_path(path), 0o600)  # owner-only access where the filesystem supports it
    except OSError:
        pass
    return conn


def require_environment(conn, expected: str):
    env = environment(conn)
    if env != expected:
        raise EnvironmentGuardError(f"operation requires a {expected} database; this database is {env!r}")


def is_test_db(conn) -> bool:
    return environment(conn) == "test"


def table_names(conn) -> list[str]:
    return [r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def row_counts(conn) -> dict:
    return {t: conn.execute(f'SELECT count(*) c FROM "{t}"').fetchone()["c"] for t in table_names(conn)}
