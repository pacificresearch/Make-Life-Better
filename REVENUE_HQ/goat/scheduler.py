"""Phase 3 cadence: eight daily windows (America/Los_Angeles) of deterministic work.

Nothing here schedules itself. A window runs only when something invokes `goat.py run-window`:
a person (trigger=manual), a Claude session (trigger=session) or a Claude scheduled task (trigger=scheduled).
Job status is DERIVED from heartbeats, so configuration alone never reads as operational:
  CONFIGURED -> MANUALLY_TESTED (a successful non-scheduled heartbeat) -> SCHEDULED (an external schedule
  reference was registered) -> VERIFIED_SCHEDULED_EXECUTION (a successful heartbeat with trigger=scheduled).
  FAILED if the latest heartbeat failed; UNAVAILABLE if disabled.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import sqlite3

from . import controller, db, evidence, ledger, timeutil
from .controller import LockHeld, SimulatedCrash

WINDOWS = ("06", "08", "10", "12", "14", "16", "18", "22")
CORE = ["recover", "deadline_monitor", "followup_reminders", "opportunity_aging"]
BUNDLES = {
    "06": CORE + ["reconcile", "evidence_validation", "approval_queue", "health"],
    "08": CORE + ["approval_queue"],
    "10": CORE + ["dedupe"],
    "12": CORE + ["approval_queue"],
    "14": CORE,
    "16": CORE + ["reconcile"],
    "18": CORE + ["reconcile", "daily_metrics", "audit", "report", "health"],
    "22": CORE + ["dedupe", "audit", "daily_metrics", "report", "backup_verify", "health"],
}
STEP_ORDER = ["recover", "deadline_monitor", "followup_reminders", "opportunity_aging", "dedupe", "reconcile",
              "evidence_validation", "approval_queue", "daily_metrics", "audit", "report", "backup_verify", "health"]
PURPOSE = {
    "06": "morning sweep: recovery, deadlines, reconcile, evidence validation, approval queue, health",
    "08": "deadline + follow-up monitor, approval queue",
    "10": "deadline + follow-up monitor, dedupe",
    "12": "midday deadline + follow-up monitor, approval queue",
    "14": "deadline + follow-up monitor",
    "16": "deadline + follow-up monitor, reconcile",
    "18": "evening: reconcile, daily metrics, independent audit, report, health",
    "22": "nightly: dedupe, audit, metrics, report, backup + verification, health",
}


def job_name(w):
    return f"window-{w}"


def normalize_window(w) -> str:
    s = str(w).strip().zfill(2)
    if s not in WINDOWS:
        raise db.GoatError(f"unknown window {w!r}; windows are {', '.join(WINDOWS)} (America/Los_Angeles) or 'auto'")
    return s


def last_occurrence(hour: int, now) -> _dt.datetime:
    local = now.astimezone(timeutil.LA)
    day = local.date()
    occ = _dt.datetime(day.year, day.month, day.day, hour, tzinfo=timeutil.LA)
    if occ > local:
        d = day - _dt.timedelta(days=1)
        occ = _dt.datetime(d.year, d.month, d.day, hour, tzinfo=timeutil.LA)
    return occ.astimezone(timeutil.UTC)


def occurrences_between(hour: int, start, end):
    """Occurrences with start < t <= end (UTC datetimes)."""
    out = []
    d = start.astimezone(timeutil.LA).date()
    while True:
        occ = _dt.datetime(d.year, d.month, d.day, hour, tzinfo=timeutil.LA).astimezone(timeutil.UTC)
        if occ > end:
            break
        if occ > start:
            out.append(occ)
        d += _dt.timedelta(days=1)
    return out


def seed_jobs(conn) -> int:
    now = timeutil.now_iso()
    n = 0
    with db.tx(conn):
        for w in WINDOWS:
            name = job_name(w)
            if conn.execute("SELECT 1 FROM scheduled_jobs WHERE name = ?", (name,)).fetchone():
                continue
            conn.execute(
                "INSERT INTO scheduled_jobs(name, purpose, mechanism, cron, timezone, window_hour, command, required_runtime, "
                "required_permissions, expected_cost, log_path, stop_command, recovery, status, created_at, updated_at) "
                "VALUES (?,?,?,?, 'America/Los_Angeles', ?,?,?,?,?,?,?,?, 'CONFIGURED', ?, ?)",
                (name, PURPOSE[w],
                 "Claude scheduled task (cloud session) restores the private DB, then runs the command; no cron daemon persists here",
                 f"0 {int(w)} * * *", int(w), f"python3 goat.py run-window {w} --trigger scheduled",
                 "python3 (stdlib only) + REVENUE_HQ checkout + restored private database",
                 "local database read/write only; performs NO external actions",
                 "no direct charge; consumes Claude plan usage when run by a scheduled session (amount UNVERIFIED)",
                 f"execution_logs/{name}.log",
                 f"disable the Claude scheduled task, then: python3 goat.py schedule-disable {name}",
                 "python3 goat.py run-window auto  (catches up missed windows), then python3 goat.py health",
                 now, now))
            n += 1
    return n


def derive_status(conn, job) -> str:
    if not job["enabled"]:
        return "UNAVAILABLE"
    last = conn.execute("SELECT status FROM job_heartbeats WHERE job_name = ? ORDER BY id DESC LIMIT 1", (job["name"],)).fetchone()
    if last and last["status"] == "failed":
        return "FAILED"
    if job["external_schedule_ref"]:
        # only an occurrence due after the schedule was registered, run by the scheduler, verifies it
        if conn.execute("SELECT 1 FROM job_heartbeats WHERE job_name = ? AND trigger = 'scheduled' AND status = 'succeeded' "
                        "AND window_due_at >= ?", (job["name"], job["scheduled_since"])).fetchone():
            return "VERIFIED_SCHEDULED_EXECUTION"
        return "SCHEDULED"
    if conn.execute("SELECT 1 FROM job_heartbeats WHERE job_name = ? AND status = 'succeeded'", (job["name"],)).fetchone():
        return "MANUALLY_TESTED"
    return "CONFIGURED"


def refresh_statuses(conn):
    with db.tx(conn):
        for j in conn.execute("SELECT * FROM scheduled_jobs").fetchall():
            st = derive_status(conn, j)
            if st != j["status"]:
                conn.execute("UPDATE scheduled_jobs SET status = ?, updated_at = ? WHERE name = ?", (st, timeutil.now_iso(), j["name"]))


def register_schedule(conn, name, ref, since=None):
    """Record that an external scheduler (e.g. a Claude scheduled task id) now invokes this job."""
    if not ref:
        raise db.GoatError("--ref (the external schedule id) is required")
    with db.tx(conn):
        if not conn.execute("SELECT 1 FROM scheduled_jobs WHERE name = ?", (name,)).fetchone():
            raise db.GoatError(f"no job {name}")
        conn.execute("UPDATE scheduled_jobs SET external_schedule_ref = ?, scheduled_since = ?, enabled = 1, updated_at = ? "
                     "WHERE name = ?", (ref, timeutil.iso(since) or timeutil.now_iso(), timeutil.now_iso(), name))
    refresh_statuses(conn)


def disable(conn, name):
    with db.tx(conn):
        conn.execute("UPDATE scheduled_jobs SET enabled = 0, updated_at = ? WHERE name = ?", (timeutil.now_iso(), name))
    refresh_statuses(conn)


def missed_windows(conn, now=None, lookback_hours=48, grace_minutes=20) -> list[dict]:
    """Scheduled occurrences (since the job was registered as scheduled) with no heartbeat at all."""
    now = now or timeutil.now_utc()
    out = []
    for j in conn.execute("SELECT * FROM scheduled_jobs WHERE external_schedule_ref IS NOT NULL AND enabled = 1"):
        start = max(timeutil.parse_when(j["scheduled_since"]), now - _dt.timedelta(hours=lookback_hours))
        for occ in occurrences_between(j["window_hour"], start, now - _dt.timedelta(minutes=grace_minutes)):
            if not conn.execute("SELECT 1 FROM job_heartbeats WHERE job_name = ? AND window_due_at = ?",
                                (j["name"], timeutil.iso(occ))).fetchone():
                out.append({"job": j["name"], "due_at": timeutil.iso(occ), "due_local": timeutil.la_str(occ)})
    return out


def due_windows(conn, now) -> list[tuple[str, _dt.datetime]]:
    """Windows whose latest occurrence (within 24h) has no successful heartbeat."""
    due = []
    for w in WINDOWS:
        occ = last_occurrence(int(w), now)
        if not conn.execute("SELECT 1 FROM job_heartbeats WHERE job_name = ? AND window_due_at = ? AND status = 'succeeded'",
                            (job_name(w), timeutil.iso(occ))).fetchone():
            due.append((w, occ))
    return due


# ------------------------------------------------------------------ steps

def _detect(groups):
    def step(conn, ctx):
        alerts = controller.detect(conn, groups, ctx["now"])
        return {"alerts": len(alerts)}
    return step


def _recover(conn, ctx):
    return {"marked_needs_verification": controller.recover_in_flight(conn, now=ctx["now"]),
            "interrupted_runs": [r["id"] for r in controller.interrupted_runs(conn) if r["id"] != ctx["execution_id"]]}


def _reconcile(conn, ctx):
    return {"issues": len(ledger.reconcile(conn, ctx["now"]))}


def _evidence(conn, ctx):
    return evidence.validate_all(conn)["counts"]


def _approval_queue(conn, ctx):
    rows = conn.execute("SELECT * FROM approvals WHERE status = 'pending' ORDER BY deadline IS NULL, deadline").fetchall()
    out = pathlib.Path(ctx["report_dir"])
    out.mkdir(parents=True, exist_ok=True)
    lines = [f"# Approval queue ({timeutil.la_str(ctx['now'])})", ""]
    for a in rows:
        lines += [f"## {a['title']}  [{a['key']}]", f"- exact action: {a['exact_action']}", f"- recipient: {a['recipient'] or '-'}",
                  f"- materials: {a['materials_path'] or '-'} (sha256 {a['materials_sha256'] or 'n/a'})",
                  f"- expected benefit: {a['expected_benefit'] or '-'}", f"- exposure: {a['exposure'] or '$0'}",
                  f"- risks: {a['risks'] or '-'}", f"- deadline: {timeutil.la_str(a['deadline'])}",
                  f"- execution steps: {a['execution_steps'] or '-'}",
                  f"- decide: python3 goat.py approvals decide {a['key']} --decision approved|rejected --principal-confirmed", ""]
    if not rows:
        lines.append("No pending approvals.")
    (out / "approval_queue.md").write_text("\n".join(lines), encoding="utf-8")
    return {"pending": len(rows)}


def _metrics(conn, ctx):
    s = ledger.summary(conn, ctx["now"])
    m = {k: v for k, v in s.items() if k.endswith("_cents") and not isinstance(v, (list, dict))}
    m["active_opportunities"] = conn.execute("SELECT count(*) c FROM opportunities WHERE status = 'active' AND is_test = 0").fetchone()["c"]
    m["open_tasks"] = conn.execute("SELECT count(*) c FROM tasks WHERE status IN ('pending','in_progress','blocked')").fetchone()["c"]
    with db.tx(conn):
        conn.execute("INSERT INTO metrics_snapshots(taken_at, execution_id, metrics_json) VALUES (?,?,?)",
                     (timeutil.iso(ctx["now"]), ctx["execution_id"], db.dumps(m)))
    return {"collected_verified_cents": m["collected_verified_cents"]}


def _audit(conn, ctx):
    from . import audit
    return audit.run_audit(conn, ctx["now"])


def _report(conn, ctx):
    from . import reports
    return reports.write_reports(conn, ctx["report_dir"], ctx["now"])


def _backup(conn, ctx):
    from . import backup
    made = backup.create_backup(ctx["db_path"], ctx["backup_dir"], conn=conn, root=ctx["root"])
    ok, rep = backup.verify_backup(made["path"], conn=conn)
    if not ok:
        raise RuntimeError(f"backup verification failed: {rep['errors']}")
    return {"path": str(made["path"]), "verified": ok}


def _health(conn, ctx):
    from . import health
    h = health.check(conn, now=ctx["now"])
    return {"overall": h["overall"], "problems": h["problems"]}


REGISTRY = {
    "recover": _recover, "deadline_monitor": _detect(("deadlines",)), "followup_reminders": _detect(("followups",)),
    "opportunity_aging": _detect(("aging", "verification")), "dedupe": _detect(("dedupe",)), "reconcile": _reconcile,
    "evidence_validation": _evidence, "approval_queue": _approval_queue, "daily_metrics": _metrics, "audit": _audit,
    "report": _report, "backup_verify": _backup, "health": _health,
}


def default_dirs(root=None):
    root = pathlib.Path(root or db.ROOT)
    if not root.is_absolute():
        root = root.resolve()
    return {"root": root, "report_dir": root / "reports" / "out", "backup_dir": root / "backups",
            "log_dir": root / "execution_logs"}


def _db_file(conn):
    return conn.execute("PRAGMA database_list").fetchone()["file"]


def _log(ctx, names, record):
    d = pathlib.Path(ctx["log_dir"])
    d.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, default=str) + "\n"
    for n in names:
        with open(d / f"{n}.log", "a", encoding="utf-8") as fh:
            fh.write(line)


def _execute(conn, *, kind, trigger, windows, steps, ctx_dirs, now, resumed_from=None, crash_after=None):
    """windows: list of dicts {window, due, trigger}."""
    run_id = db.new_id("RUN")
    owner = f"{kind}:{os.getpid()}"
    controller.acquire_lock(conn, owner, run_id, now=now)
    with db.tx(conn):
        conn.execute("INSERT INTO execution_runs(id, kind, windows, trigger, started_at, status, plan_json, resumed_from) "
                     "VALUES (?,?,?,?,?, 'running', ?, ?)",
                     (run_id, kind, ",".join(w["window"] for w in windows), trigger, timeutil.iso(now),
                      db.dumps({"steps": steps, "windows": windows}), resumed_from))
    ctx = dict(ctx_dirs, now=now, execution_id=run_id, db_path=_db_file(conn))
    try:
        completed, failed, results = controller.run_steps(conn, run_id, steps, REGISTRY, ctx, crash_after=crash_after)
    except SimulatedCrash:
        raise  # a dead process leaves the run 'running' and the lock held
    except BaseException as e:
        controller.finish_run(conn, run_id, "failed", error=f"{type(e).__name__}: {e}")
        controller.release_lock(conn, run_id)
        raise
    status = "succeeded" if not failed else "partial"
    with db.tx(conn):
        for w in windows:
            bundle_failed = [s for s in failed if s in BUNDLES[w["window"]]]
            conn.execute("INSERT INTO job_heartbeats(job_name, execution_id, trigger, window_due_at, started_at, finished_at, "
                         "status, detail) VALUES (?,?,?,?,?,?,?,?)",
                         (job_name(w["window"]), run_id, w["trigger"], w["due"], timeutil.iso(now), timeutil.now_iso(),
                          "failed" if bundle_failed else "succeeded",
                          db.dumps({"failed_steps": bundle_failed}) if bundle_failed else None))
    summary = {"steps": results, "failed": failed}
    controller.finish_run(conn, run_id, status, summary=summary,
                          error=("failed steps: " + ", ".join(failed)) if failed else None,
                          log_path=str(pathlib.Path(ctx["log_dir"]) / "runs.log"))
    controller.release_lock(conn, run_id)
    refresh_statuses(conn)
    if "report" in steps and "report" not in failed:
        # The report step runs mid-run; rewrite latest.* so it also shows this run's heartbeats and backup.
        try:
            from . import reports
            reports.write_reports(conn, ctx["report_dir"], now)
        except Exception as e:  # a cosmetic refresh never turns a finished run into a failure
            controller.record_error(conn, run_id, "report_refresh", f"{type(e).__name__}: {e}")
    _log(ctx, ["runs"] + [job_name(w["window"]) for w in windows],
         {"execution_id": run_id, "kind": kind, "trigger": trigger, "windows": windows, "status": status, "failed": failed,
          "finished_at": timeutil.now_iso()})
    return {"execution_id": run_id, "status": status, "windows": windows, "steps": steps, "failed": failed, "results": results}


def run_window(conn, which, *, trigger="manual", now=None, dirs=None, crash_after=None) -> dict:
    if trigger not in ("manual", "scheduled", "session", "test"):
        raise db.GoatError("trigger must be manual, scheduled, session or test")
    now = now or timeutil.now_utc()
    seed_jobs(conn)
    if str(which) == "auto":
        due = due_windows(conn, now)
        if not due:
            return {"execution_id": None, "status": "nothing_due", "windows": [], "steps": [], "failed": [], "results": {}}
    else:
        w = normalize_window(which)
        due = [(w, last_occurrence(int(w), now))]
    latest = max(o for _, o in due)
    windows = [{"window": w, "due": timeutil.iso(o), "trigger": trigger if o == latest else "catch_up"} for w, o in due]
    steps = [s for s in STEP_ORDER if any(s in BUNDLES[w] for w, _ in due)]
    try:
        return _execute(conn, kind=f"window:{which}", trigger=trigger, windows=windows, steps=steps,
                        ctx_dirs=dirs or default_dirs(db.home_for(_db_file(conn))), now=now, crash_after=crash_after)
    except LockHeld as e:
        controller.record_error(conn, None, "LockHeld", str(e), job_name=f"run-window {which}")
        raise


def resume(conn, *, now=None, dirs=None) -> dict | None:
    """Resume the most recent interrupted run: only its unfinished steps run again."""
    now = now or timeutil.now_utc()
    controller.reap_stale_lock(conn, now)
    pending = controller.interrupted_runs(conn)
    if not pending:
        return None
    old = pending[-1]
    plan = json.loads(old["plan_json"] or "{}")
    cp = controller.latest_checkpoint(conn, execution_id=old["id"])
    done = cp["state"]["completed"] if cp else []
    remaining = [s for s in plan.get("steps", []) if s not in done]
    windows = [dict(w, trigger="catch_up") for w in plan.get("windows", [])]
    with db.tx(conn):
        conn.execute("UPDATE execution_runs SET status = 'interrupted', finished_at = COALESCE(finished_at, ?) "
                     "WHERE id = ? AND status = 'running'", (timeutil.iso(now), old["id"]))
    res = _execute(conn, kind="resume", trigger="manual", windows=windows, steps=remaining,
                   ctx_dirs=dirs or default_dirs(db.home_for(_db_file(conn))), now=now, resumed_from=old["id"])
    res["resumed_from"] = old["id"]
    res["skipped_completed"] = done
    return res


def schedule_status(conn, now=None) -> dict:
    try:
        refresh_statuses(conn)
    except sqlite3.OperationalError:  # read-only connection (dashboard): derive without persisting
        pass
    jobs = []
    for j in conn.execute("SELECT * FROM scheduled_jobs ORDER BY name").fetchall():
        last = conn.execute("SELECT * FROM job_heartbeats WHERE job_name = ? ORDER BY id DESC LIMIT 1", (j["name"],)).fetchone()
        last_sched = conn.execute("SELECT max(finished_at) m FROM job_heartbeats WHERE job_name = ? AND trigger = 'scheduled' "
                                  "AND status = 'succeeded'", (j["name"],)).fetchone()["m"]
        jobs.append({"name": j["name"], "status": derive_status(conn, j), "cron": f"{j['cron']} ({j['timezone']})", "command": j["command"],
                     "external_schedule_ref": j["external_schedule_ref"], "last_heartbeat": dict(last) if last else None,
                     "last_verified_scheduled": last_sched})
    return {"jobs": jobs, "missed": missed_windows(conn, now)}
