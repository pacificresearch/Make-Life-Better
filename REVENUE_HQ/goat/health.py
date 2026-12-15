"""System health. Overall: OK | DEGRADED | FAILING. Never reports more than it can measure."""
from __future__ import annotations

import datetime as _dt
import pathlib
import shutil

from . import authz, controller, db, scheduler, timeutil

BACKUP_MAX_AGE_HOURS = 36
MIN_FREE_BYTES = 1 << 30


def check(conn, now=None) -> dict:
    now = now or timeutil.now_utc()
    problems, failing = [], []
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if integrity != "ok":
        failing.append(f"integrity_check: {integrity}")
    if fk:
        failing.append(f"foreign_key_check: {len(fk)} violations")
    env = db.environment(conn)
    if env not in db.ENVIRONMENTS:
        failing.append("database environment is not stamped")
    runs = {k: conn.execute(f"SELECT * FROM execution_runs WHERE status {cond} ORDER BY started_at DESC LIMIT 1").fetchone()
            for k, cond in (("success", "= 'succeeded'"), ("failure", "IN ('failed','partial','interrupted')"))}
    if runs["failure"] and (not runs["success"] or runs["failure"]["started_at"] > runs["success"]["started_at"]):
        problems.append(f"latest run problem: {runs['failure']['id']} {runs['failure']['status']}")
    q1 = lambda sql, *p: conn.execute(sql, p).fetchone()[0]  # noqa: E731
    iso_now = timeutil.iso(now)
    counts = {
        "pending_approvals": q1("SELECT count(*) FROM approvals WHERE status = 'pending'"),
        "overdue_tasks": q1("SELECT count(*) FROM tasks WHERE status IN ('pending','in_progress','blocked') AND due_at < ?", iso_now),
        "overdue_followups": q1("SELECT count(*) FROM followups WHERE status = 'pending' AND due_at < ?", iso_now),
        "needs_verification_actions": q1("SELECT count(*) FROM external_actions WHERE state = 'NEEDS_VERIFICATION'"),
        "open_alerts": q1("SELECT count(*) FROM alerts WHERE status = 'open'"),
    }
    if counts["needs_verification_actions"]:
        problems.append(f"{counts['needs_verification_actions']} external action(s) need manual verification")
    sev = {r["severity"]: r["n"] for r in conn.execute(
        "SELECT severity, count(*) n FROM audit_findings WHERE status = 'open' GROUP BY severity")}
    if sev.get("critical"):
        problems.append(f"{sev['critical']} critical audit finding(s) open")
    dbfile = pathlib.Path(conn.execute("PRAGMA database_list").fetchone()["file"] or db.DEFAULT_DB)
    du = shutil.disk_usage(dbfile.parent if dbfile.parent.exists() else db.ROOT)
    if du.free < MIN_FREE_BYTES:
        problems.append(f"low disk: {du.free // (1 << 20)} MiB free")
    b = conn.execute("SELECT * FROM backups ORDER BY created_at DESC LIMIT 1").fetchone()
    backup = None
    if not b:
        problems.append("no backup recorded")
    else:
        age = (now - timeutil.parse_when(b["created_at"])).total_seconds() / 3600
        backup = {"path": b["path"], "age_hours": round(age, 1), "verified": b["verify_ok"] == 1,
                  "verified_at": b["verified_at"], "offsite_ref": b["offsite_ref"]}
        if age > BACKUP_MAX_AGE_HOURS:
            problems.append(f"latest backup is {age:.0f}h old")
        if b["verify_ok"] != 1:
            problems.append("latest backup not verified")
        if not b["offsite_ref"]:
            problems.append("latest backup not recorded as copied off this machine")
    soon = timeutil.iso(now + _dt.timedelta(days=7))
    expiring = [{"key": p["key"] or p["id"], "expires_at": p["expires_at"]} for p in authz.list_permissions(conn)
                if p["expires_at"] and p["expires_at"] <= soon]
    creds = [dict(r) for r in conn.execute("SELECT name, expires_at, status, last_checked_at FROM credential_status")]
    for c in creds:
        if c["expires_at"] and c["expires_at"] <= soon:
            problems.append(f"credential {c['name']} expires {timeutil.la_str(c['expires_at'])}")
    sched = scheduler.schedule_status(conn, now)
    if sched["missed"]:
        problems.append(f"{len(sched['missed'])} missed scheduled window(s)")
    if not any(j["status"] in ("SCHEDULED", "VERIFIED_SCHEDULED_EXECUTION") for j in sched["jobs"]):
        problems.append("no window is registered as externally scheduled (nothing runs unattended)")
    lock = controller.lock_status(conn)
    overall = "FAILING" if failing else ("DEGRADED" if problems else "OK")
    return {
        "overall": overall, "checked_at": iso_now, "environment": env, "schema_version": db.schema_version(conn),
        "integrity_check": integrity, "foreign_key_violations": len(fk), "problems": failing + problems,
        "last_success": dict(runs["success"]) if runs["success"] else None,
        "last_failure": dict(runs["failure"]) if runs["failure"] else None,
        **counts, "open_findings_by_severity": sev, "disk_free_mib": du.free // (1 << 20), "backup": backup,
        "expiring_permissions": expiring, "credentials": creds,
        "jobs": [{k: j[k] for k in ("name", "status", "external_schedule_ref", "last_verified_scheduled")} for j in sched["jobs"]],
        "missed_windows": sched["missed"], "lock": lock,
        "connector_authentication": "UNKNOWN (MCP connectors are not visible to python; check from a Claude session)",
    }
