"""Backups: sqlite backup API -> zip(database + manifest + private/ + evidence/files/), verification, restore.

Backup zips contain private and financial data: they live in backups/ (gitignored) and must only be copied
to private storage (the principal's Drive folder "REVENUE_HQ backup (private)").
"""
from __future__ import annotations

import json
import os
import pathlib
import posixpath
import shutil
import sqlite3
import tempfile
import zipfile

from . import __version__, db, timeutil
from .db import GoatError

DB_ENTRY = "database/revenue_hq.db"
PRIVATE_DIRS = ("private", "evidence/files")


class BackupError(GoatError):
    pass


def _counts(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {t: c.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}
        integrity = c.execute("PRAGMA integrity_check").fetchone()[0]
        env = c.execute("SELECT value FROM meta WHERE key = 'environment'").fetchone()
        ver = c.execute("SELECT max(version) FROM schema_migrations").fetchone()
        return counts, integrity, env[0] if env else None, ver[0] if ver else None
    finally:
        c.close()


def _safe_member(name):
    norm = posixpath.normpath(name)
    if norm.startswith("/") or norm.startswith("..") or "\\" in name or norm != name:
        return False
    return name in ("manifest.json", DB_ENTRY) or any(name.startswith(d + "/") for d in PRIVATE_DIRS)


def create_backup(db_file, out_dir=None, *, conn=None, root=None, include_private=True, now=None) -> dict:
    root = pathlib.Path(root or db.home_for(db_file))
    out_dir = pathlib.Path(out_dir or root / "backups")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or timeutil.now_utc()).strftime("%Y%m%dT%H%M%SZ")
    zpath = out_dir / f"revenue_hq_backup_{stamp}.zip"
    n = 1
    while zpath.exists():
        zpath = out_dir / f"revenue_hq_backup_{stamp}_{n}.zip"
        n += 1
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".goat_tmp") as tmp:
        copy = pathlib.Path(tmp) / "revenue_hq.db"
        src = sqlite3.connect(str(db_file))
        dst = sqlite3.connect(str(copy))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        counts, integrity, env, ver = _counts(copy)
        if integrity != "ok":
            raise BackupError(f"source database failed integrity_check: {integrity}")
        files = [{"path": DB_ENTRY, "sha256": db.sha256_file(copy), "size": copy.stat().st_size}]
        extra = []
        if include_private:
            for d in PRIVATE_DIRS:
                base = root / d
                if base.is_dir():
                    for p in sorted(base.rglob("*")):
                        if p.is_file() and not p.is_symlink():
                            rel = p.relative_to(root).as_posix()
                            extra.append((p, rel))
                            files.append({"path": rel, "sha256": db.sha256_file(p), "size": p.stat().st_size})
        manifest = {"format": "goat-revenue-hq-backup/1", "goat_version": __version__, "created_at": timeutil.now_iso(),
                    "environment": env, "schema_version": ver, "row_counts": counts, "files": files,
                    "note": "contains private data; store only in private storage"}
        tmpzip = pathlib.Path(tmp) / "out.zip"
        with zipfile.ZipFile(tmpzip, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.write(copy, DB_ENTRY)
            for p, rel in extra:
                z.write(p, rel)
            z.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True))
        shutil.move(str(tmpzip), zpath)
    os.chmod(zpath, 0o600)
    zsha = db.sha256_file(zpath)
    if conn is not None:
        try:
            shown = str(zpath.relative_to(root))
        except ValueError:
            shown = str(zpath)
        with db.tx(conn):
            conn.execute("INSERT INTO backups(id, path, zip_sha256, db_sha256, created_at) VALUES (?,?,?,?,?)",
                         (db.new_id("BK"), shown, zsha, files[0]["sha256"], timeutil.now_iso()))
    return {"path": zpath, "zip_sha256": zsha, "db_sha256": files[0]["sha256"], "row_counts": counts, "files": len(files)}


def verify_backup(zip_path, *, conn=None) -> tuple[bool, dict]:
    zip_path = pathlib.Path(zip_path)
    errors, rep = [], {"zip": str(zip_path)}
    try:
        with zipfile.ZipFile(zip_path) as z:
            bad = z.testzip()
            if bad:
                errors.append(f"corrupt member {bad}")
            names = z.namelist()
            unsafe = [n for n in names if not _safe_member(n)]
            if unsafe:
                errors.append(f"unexpected/unsafe members: {unsafe[:5]}")
            if "manifest.json" not in names or DB_ENTRY not in names:
                errors.append("missing manifest.json or database")
                raise BackupError("incomplete backup")
            manifest = json.loads(z.read("manifest.json"))
            rep["manifest_created_at"] = manifest.get("created_at")
            rep["environment"] = manifest.get("environment")
            listed = {f["path"] for f in manifest["files"]}
            for f in manifest["files"]:
                if f["path"] not in names:
                    errors.append(f"listed file missing: {f['path']}")
                    continue
                data = z.read(f["path"])
                if db.sha256_bytes(data) != f["sha256"] or len(data) != f["size"]:
                    errors.append(f"checksum/size mismatch: {f['path']}")
            for n in names:
                if n != "manifest.json" and n not in listed:
                    errors.append(f"unlisted member: {n}")
            with tempfile.TemporaryDirectory() as tmp:
                p = pathlib.Path(tmp) / "check.db"
                p.write_bytes(z.read(DB_ENTRY))
                counts, integrity, env, ver = _counts(p)
            rep.update(integrity_check=integrity, schema_version=ver, files=len(manifest["files"]))
            if integrity != "ok":
                errors.append(f"integrity_check: {integrity}")
            if counts != manifest["row_counts"]:
                diff = {t: (manifest["row_counts"].get(t), counts.get(t)) for t in set(counts) | set(manifest["row_counts"])
                        if counts.get(t) != manifest["row_counts"].get(t)}
                errors.append(f"row counts differ from manifest: {diff}")
            if env != manifest.get("environment"):
                errors.append("environment differs from manifest")
            rep["row_counts"] = counts
    except (zipfile.BadZipFile, BackupError, OSError, KeyError, ValueError, sqlite3.DatabaseError) as e:
        if not errors or str(e) != "incomplete backup":
            errors.append(f"{type(e).__name__}: {e}")
    ok = not errors
    rep["errors"] = errors
    rep["ok"] = ok
    if conn is not None and zip_path.exists():
        zsha = db.sha256_file(zip_path)
        with db.tx(conn):
            conn.execute("UPDATE backups SET verified_at = ?, verify_ok = ?, verify_note = ? WHERE zip_sha256 = ?",
                         (timeutil.now_iso(), 1 if ok else 0, "; ".join(errors)[:500] or "ok", zsha))
    return ok, rep


def restore(zip_path, *, target_db=None, root=None, force_environment=False, offsite_ref=None) -> dict:
    """Verify first; keep the current database as <db>.pre_restore; never overwrite differing private files."""
    ok, rep = verify_backup(zip_path)
    if not ok:
        raise BackupError(f"refusing to restore an unverified backup: {rep['errors']}")
    target_db = pathlib.Path(target_db or db.db_path())
    root = pathlib.Path(root or db.home_for(target_db))
    result = {"zip": str(zip_path), "target_db": str(target_db), "pre_restore": None, "files_restored": 0,
              "files_identical": 0, "file_conflicts": []}
    if target_db.exists():
        try:
            c = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True)
            cur_env = c.execute("SELECT value FROM meta WHERE key='environment'").fetchone()
            c.close()
        except sqlite3.DatabaseError:
            cur_env = None
        if cur_env and cur_env[0] != rep["environment"] and not force_environment:
            raise BackupError(f"backup environment {rep['environment']} != target environment {cur_env[0]}")
        pre = target_db.with_name(target_db.name + ".pre_restore")
        if pre.exists():
            pre = target_db.with_name(f"{target_db.name}.pre_restore.{timeutil.now_utc().strftime('%Y%m%dT%H%M%SZ')}")
        shutil.move(str(target_db), pre)
        for sfx in ("-journal", "-wal", "-shm"):
            side = target_db.with_name(target_db.name + sfx)
            if side.exists():
                shutil.move(str(side), pre.with_name(pre.name + sfx))
        result["pre_restore"] = str(pre)
    target_db.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        manifest = json.loads(z.read("manifest.json"))
        tmp = target_db.with_name(target_db.name + ".restoring")
        tmp.write_bytes(z.read(DB_ENTRY))
        os.replace(tmp, target_db)
        os.chmod(target_db, 0o600)
        for f in manifest["files"]:
            if f["path"] == DB_ENTRY:
                continue
            dest = root / f["path"]
            data = z.read(f["path"])
            if dest.exists():
                if db.sha256_file(dest) == f["sha256"]:
                    result["files_identical"] += 1
                    continue
                alt = dest.with_name(dest.name + ".restored")
                alt.write_bytes(data)
                result["file_conflicts"].append(f["path"])
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            result["files_restored"] += 1
    counts, integrity, env, ver = _counts(target_db)
    result.update(integrity_check=integrity, environment=env, schema_version=ver, row_counts_match=counts == manifest["row_counts"])
    if integrity != "ok" or counts != manifest["row_counts"]:
        raise BackupError(f"restored database failed post-restore checks: integrity={integrity}")
    # Register the zip we restored from inside the restored database (a backup cannot contain its own record).
    conn = db.connect(target_db)
    try:
        zsha = db.sha256_file(zip_path)
        with db.tx(conn):
            if not conn.execute("SELECT 1 FROM backups WHERE zip_sha256 = ?", (zsha,)).fetchone():
                conn.execute("INSERT INTO backups(id, path, zip_sha256, db_sha256, created_at, verified_at, verify_ok, verify_note, "
                             "offsite_ref, offsite_recorded_at) VALUES (?,?,?,?,?,?,1,?,?,?)",
                             (db.new_id("BK"), pathlib.Path(zip_path).name, zsha, manifest["files"][0]["sha256"],
                              manifest["created_at"], timeutil.now_iso(), "verified before restore", offsite_ref,
                              timeutil.now_iso() if offsite_ref else None))
            elif offsite_ref:
                conn.execute("UPDATE backups SET offsite_ref = COALESCE(offsite_ref, ?), offsite_recorded_at = "
                             "COALESCE(offsite_recorded_at, ?) WHERE zip_sha256 = ?", (offsite_ref, timeutil.now_iso(), zsha))
    finally:
        conn.close()
    return result


def record_offsite(conn, zip_path, ref):
    if not ref:
        raise BackupError("--ref (e.g. the Drive file id) is required")
    zsha = db.sha256_file(zip_path)
    with db.tx(conn):
        cur = conn.execute("UPDATE backups SET offsite_ref = ?, offsite_recorded_at = ? WHERE zip_sha256 = ?",
                           (ref, timeutil.now_iso(), zsha))
        if cur.rowcount == 0:
            raise BackupError("this zip is not a backup recorded in this database")
