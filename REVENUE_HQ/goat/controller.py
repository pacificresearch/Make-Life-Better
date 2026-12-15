"""Controller: run lock, execution runs, checkpoints/resume, the external-action gateway, detection.

External-action gateway contract (`execute_external`):
  * authorization is evaluated immediately before execution, inside the transaction that marks the action IN_FLIGHT;
  * idempotency_key is UNIQUE: a CONFIRMED key is never executed again;
  * states PREPARED -> AUTHORIZED -> IN_FLIGHT -> CONFIRMED | FAILED, or DENIED, or NEEDS_VERIFICATION;
  * an action found IN_FLIGHT (crash or concurrent repeat) is NEVER retried automatically: it becomes
    NEEDS_VERIFICATION and a human must resolve it with evidence;
  * the executor raises NotSent only when it is certain nothing left the system: that is a safe, bounded retry;
    any other exception means the outcome is unknown -> NEEDS_VERIFICATION.
Enforcement covers only actions routed through this gateway (or the `goat.py action begin/confirm` CLI).
"""
from __future__ import annotations

import json
import traceback

from . import authz, db, evidence, findings, timeutil
from .db import GoatError


class LockHeld(GoatError):
    pass


class NotSent(Exception):
    """Raised by an executor when it is certain the action was NOT transmitted (safe to retry)."""


class SimulatedCrash(BaseException):
    """Tests only: emulate a process dying mid-run (no cleanup, lock left held)."""


# --------------------------------------------------------------------------- run lock

def acquire_lock(conn, owner, execution_id, now=None) -> dict:
    now = now or timeutil.now_utc()
    with db.tx(conn):
        r = conn.execute("SELECT * FROM run_lock WHERE id = 1").fetchone()
        stale_from = None
        if r["owner"] is not None:
            age = (now - timeutil.parse_when(r["heartbeat_at"])).total_seconds()
            if age < r["stale_after_seconds"]:
                raise LockHeld(f"run lock held by {r['owner']} (execution {r['execution_id']}), last heartbeat {age:.0f}s ago")
            stale_from = r["execution_id"]
            conn.execute("UPDATE execution_runs SET status = 'interrupted', finished_at = ?, error = "
                         "COALESCE(error, 'lock went stale (process died?)') WHERE id = ? AND status = 'running'",
                         (timeutil.iso(now), stale_from))
        conn.execute("UPDATE run_lock SET owner = ?, execution_id = ?, acquired_at = ?, heartbeat_at = ? WHERE id = 1",
                     (owner, execution_id, timeutil.iso(now), timeutil.iso(now)))
    return {"stale_takeover_from": stale_from}


def reap_stale_lock(conn, now=None):
    """If the lock holder stopped heartbeating, mark its run interrupted and free the lock. Fresh lock -> LockHeld."""
    now = now or timeutil.now_utc()
    with db.tx(conn):
        r = conn.execute("SELECT * FROM run_lock WHERE id = 1").fetchone()
        if r["owner"] is None:
            return None
        age = (now - timeutil.parse_when(r["heartbeat_at"])).total_seconds()
        if age < r["stale_after_seconds"]:
            raise LockHeld(f"run lock held by {r['owner']} (execution {r['execution_id']}), last heartbeat {age:.0f}s ago")
        conn.execute("UPDATE execution_runs SET status = 'interrupted', finished_at = ?, error = "
                     "COALESCE(error, 'lock went stale (process died?)') WHERE id = ? AND status = 'running'",
                     (timeutil.iso(now), r["execution_id"]))
        conn.execute("UPDATE run_lock SET owner = NULL, execution_id = NULL, acquired_at = NULL, heartbeat_at = NULL WHERE id = 1")
        return r["execution_id"]


def heartbeat_lock(conn, execution_id, now=None):
    with db.tx(conn):
        conn.execute("UPDATE run_lock SET heartbeat_at = ? WHERE id = 1 AND execution_id = ?",
                     (timeutil.iso(now) if now else timeutil.now_iso(), execution_id))


def release_lock(conn, execution_id):
    with db.tx(conn):
        conn.execute("UPDATE run_lock SET owner = NULL, execution_id = NULL, acquired_at = NULL, heartbeat_at = NULL "
                     "WHERE id = 1 AND execution_id = ?", (execution_id,))


def lock_status(conn):
    return dict(conn.execute("SELECT * FROM run_lock WHERE id = 1").fetchone())


# --------------------------------------------------------------------------- runs and checkpoints

def start_run(conn, kind, trigger, *, windows=None, plan=None, resumed_from=None, now=None) -> str:
    rid = db.new_id("RUN")
    with db.tx(conn):
        conn.execute("INSERT INTO execution_runs(id, kind, windows, trigger, started_at, status, plan_json, resumed_from) "
                     "VALUES (?,?,?,?,?, 'running', ?, ?)",
                     (rid, kind, ",".join(windows) if windows else None, trigger,
                      timeutil.iso(now) if now else timeutil.now_iso(), db.dumps(plan or []), resumed_from))
    return rid


def finish_run(conn, run_id, status, summary=None, error=None, log_path=None):
    with db.tx(conn):
        conn.execute("UPDATE execution_runs SET status = ?, finished_at = ?, summary_json = ?, error = ?, log_path = ? "
                     "WHERE id = ?", (status, timeutil.now_iso(), db.dumps(summary or {}), error, log_path, run_id))


def save_checkpoint(conn, execution_id, state, note=None, kind="run"):
    with db.tx(conn):
        conn.execute("INSERT INTO checkpoints(execution_id, kind, state_json, note, created_at) VALUES (?,?,?,?,?)",
                     (execution_id, kind, db.dumps(state), note, timeutil.now_iso()))


def latest_checkpoint(conn, execution_id=None, kind=None):
    q, p = "SELECT * FROM checkpoints WHERE 1=1", []
    if execution_id:
        q += " AND execution_id = ?"
        p.append(execution_id)
    if kind:
        q += " AND kind = ?"
        p.append(kind)
    r = conn.execute(q + " ORDER BY id DESC LIMIT 1", p).fetchone()
    return (dict(r) | {"state": json.loads(r["state_json"])}) if r else None


def record_error(conn, execution_id, error_type, message, *, job_name=None, task_id=None, tb=None):
    with db.tx(conn):
        conn.execute("INSERT INTO execution_errors(execution_id, job_name, task_id, occurred_at, error_type, message, traceback) "
                     "VALUES (?,?,?,?,?,?,?)", (execution_id, job_name, task_id, timeutil.now_iso(), error_type, message, tb))


def run_steps(conn, execution_id, steps, registry, ctx, *, completed=None, results=None, crash_after=None):
    """Run named steps in order with a checkpoint + lock heartbeat after each. Failed steps don't stop the run.
    crash_after (tests only) simulates a process death right after that step's checkpoint."""
    completed = list(completed or [])
    results = dict(results or {})
    failed = []
    for step in steps:
        if step in completed:
            continue
        try:
            results[step] = registry[step](conn, ctx)
            completed.append(step)
        except Exception as e:  # recorded, run continues; the step stays incomplete for resume
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            failed.append(step)
            results[step] = {"error": f"{type(e).__name__}: {e}"}
            record_error(conn, execution_id, type(e).__name__, str(e), job_name=step, tb=traceback.format_exc())
        save_checkpoint(conn, execution_id, {"plan": list(steps), "completed": completed, "failed": failed,
                                             "results": results})
        heartbeat_lock(conn, execution_id)
        if crash_after == step:
            raise SimulatedCrash(f"simulated crash after {step}")
    return completed, failed, results


def interrupted_runs(conn):
    """Runs that never finished: status interrupted, or running without holding the lock."""
    lock = lock_status(conn)
    rows = conn.execute("SELECT * FROM execution_runs WHERE status IN ('interrupted','running') ORDER BY started_at").fetchall()
    out = []
    for r in rows:
        if r["status"] == "running" and lock["execution_id"] == r["id"]:
            continue  # genuinely in progress (or stale - acquire_lock handles staleness)
        resumed = conn.execute("SELECT 1 FROM execution_runs WHERE resumed_from = ?", (r["id"],)).fetchone()
        if not resumed:
            out.append(r)
    return out


# --------------------------------------------------------------------------- external-action gateway

def _event(conn, action_id, frm, to, note=None):
    conn.execute("INSERT INTO external_action_events(action_id, from_state, to_state, note, at) VALUES (?,?,?,?,?)",
                 (action_id, frm, to, note, timeutil.now_iso()))


def _set_state(conn, row_id, frm, to, note=None, **cols):
    sets = ", ".join([f"{k} = ?" for k in cols] + ["state = ?", "updated_at = ?"])
    conn.execute(f"UPDATE external_actions SET {sets} WHERE id = ?", [*cols.values(), to, timeutil.now_iso(), row_id])
    _event(conn, row_id, frm, to, note)


def begin_external(conn, action_type, recipient, payload_hash, idempotency_key, exposure_cents=0, *, attestations=None,
                   task_id=None, execution_id=None, max_retries=2, now=None) -> dict:
    """Authorize and mark IN_FLIGHT. Only when the returned state is IN_FLIGHT may the caller transmit."""
    if not idempotency_key or not payload_hash:
        raise GoatError("idempotency_key and payload_hash are required")
    exposure_cents = int(exposure_cents or 0)
    with db.tx(conn):
        row = conn.execute("SELECT * FROM external_actions WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if row:
            if (row["action_type"], row["recipient"], row["payload_hash"], row["exposure_cents"]) != \
                    (action_type, recipient, payload_hash, exposure_cents):
                findings.open_finding(conn, category="idempotency_key_reuse", severity="high", entity_type="external_action",
                                      entity_id=row["id"], description=f"idempotency key {idempotency_key} reused with a different payload",
                                      required_action="Use a new key for a different action; investigate the caller.",
                                      bypass_attempt=True, detected_by="gateway")
                return {"state": "REFUSED", "action_id": row["id"], "executed": False,
                        "reason": "idempotency key reused with different action/recipient/payload/exposure"}
            st = row["state"]
            if st == "CONFIRMED":
                return {"state": "CONFIRMED", "action_id": row["id"], "executed": False, "duplicate": True,
                        "reason": "already confirmed; not executed again"}
            if st == "IN_FLIGHT":
                _set_state(conn, row["id"], st, "NEEDS_VERIFICATION",
                           "found IN_FLIGHT on a repeat request (crash or concurrent attempt); never auto-retried")
                return {"state": "NEEDS_VERIFICATION", "action_id": row["id"], "executed": False,
                        "reason": "previous attempt outcome unknown; verify manually"}
            if st == "NEEDS_VERIFICATION":
                return {"state": st, "action_id": row["id"], "executed": False, "reason": "awaiting manual verification"}
            if st == "FAILED" and row["retry_count"] > row["max_retries"]:
                return {"state": "FAILED", "action_id": row["id"], "executed": False, "exhausted": True,
                        "reason": f"retries exhausted ({row['retry_count']} failures)"}
            aid, prev = row["id"], st
        else:
            aid, prev = db.new_id("XA"), None
            conn.execute("INSERT INTO external_actions(id, idempotency_key, action_type, recipient, payload_hash, exposure_cents, "
                         "state, max_retries, execution_id, task_id, created_at, updated_at) VALUES (?,?,?,?,?,?, 'PREPARED', ?,?,?,?,?)",
                         (aid, idempotency_key, action_type, recipient, payload_hash, exposure_cents, max_retries,
                          execution_id, task_id, timeutil.now_iso(), timeutil.now_iso()))
            _event(conn, aid, None, "PREPARED")
            prev = "PREPARED"
        decision = authz.authorize(conn, action_type, recipient, payload_hash, exposure_cents, attestations=attestations, now=now)
        if not decision["allowed"]:
            _set_state(conn, aid, prev, "DENIED", decision["reason"], denial_reason=decision["reason"])
            findings.open_finding(conn, category="unauthorized_action_attempt", severity="high", entity_type="external_action",
                                  entity_id=aid, description=f"{action_type} to {recipient or '-'} denied: {decision['reason']}",
                                  required_action="Do not perform this action unless the principal grants explicit authorization.",
                                  bypass_attempt=True, detected_by="gateway",
                                  fingerprint=db.sha256_text(f"denied|{idempotency_key}"))
            return {"state": "DENIED", "action_id": aid, "executed": False, "reason": decision["reason"]}
        _set_state(conn, aid, prev, "AUTHORIZED", f"{decision['reason']}; attestations={db.dumps(attestations or {})}",
                   permission_id=decision["permission_id"], denial_reason=None)
        _set_state(conn, aid, "AUTHORIZED", "IN_FLIGHT", "transmission may begin", attempted_at=timeutil.now_iso())
        if decision["single_use"]:
            authz.mark_used(conn, decision["permission_id"])
    return {"state": "IN_FLIGHT", "action_id": aid, "executed": False, "permission_id": decision["permission_id"]}


def complete_external(conn, idempotency_key, *, ok, evidence_id=None, not_sent=False, note=None) -> dict:
    with db.tx(conn):
        row = conn.execute("SELECT * FROM external_actions WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if not row:
            raise GoatError(f"no external action {idempotency_key}")
        st = row["state"]
        if ok:
            if st not in ("IN_FLIGHT", "NEEDS_VERIFICATION"):
                raise GoatError(f"cannot confirm an action in state {st}")
            _set_state(conn, row["id"], st, "CONFIRMED", note or ("confirmed with evidence" if evidence_id else
                                                                  "confirmed WITHOUT evidence (claim UNVERIFIED)"),
                       evidence_id=evidence_id, completed_at=timeutil.now_iso())
            return {"state": "CONFIRMED", "action_id": row["id"], "executed": True}
        if not_sent:
            if st != "IN_FLIGHT":
                raise GoatError(f"cannot mark NOT SENT from state {st}")
            _set_state(conn, row["id"], st, "FAILED", note, failure_reason=note, retry_count=row["retry_count"] + 1)
            return {"state": "FAILED", "action_id": row["id"], "executed": False,
                    "retry_allowed": row["retry_count"] + 1 <= row["max_retries"]}
        if st != "IN_FLIGHT":
            raise GoatError(f"cannot mark outcome-unknown from state {st}")
        _set_state(conn, row["id"], st, "NEEDS_VERIFICATION", note, failure_reason=note)
        return {"state": "NEEDS_VERIFICATION", "action_id": row["id"], "executed": False}


def resolve_needs_verification(conn, idempotency_key, outcome, *, note, evidence_id=None):
    """Human resolution after checking the real-world outcome."""
    if outcome not in ("CONFIRMED", "FAILED"):
        raise GoatError("outcome must be CONFIRMED or FAILED")
    if outcome == "CONFIRMED" and not evidence_id:
        raise GoatError("confirming an unverified action requires evidence of what was actually sent")
    with db.tx(conn):
        row = conn.execute("SELECT * FROM external_actions WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if not row or row["state"] != "NEEDS_VERIFICATION":
            raise GoatError("action is not awaiting verification")
        if outcome == "CONFIRMED":
            _set_state(conn, row["id"], row["state"], "CONFIRMED", note, evidence_id=evidence_id, completed_at=timeutil.now_iso())
        else:
            _set_state(conn, row["id"], row["state"], "FAILED", f"verified not sent: {note}", failure_reason=note,
                       retry_count=row["retry_count"] + 1)


def execute_external(conn, action_type, recipient, payload_hash, idempotency_key, exposure_cents, executor_fn, *,
                     attestations=None, task_id=None, execution_id=None, max_retries=2, now=None) -> dict:
    began = begin_external(conn, action_type, recipient, payload_hash, idempotency_key, exposure_cents,
                           attestations=attestations, task_id=task_id, execution_id=execution_id,
                           max_retries=max_retries, now=now)
    if began["state"] != "IN_FLIGHT":
        return began
    try:
        result = executor_fn()
    except NotSent as e:
        return complete_external(conn, idempotency_key, ok=False, not_sent=True, note=f"not sent: {e}")
    except Exception as e:
        return complete_external(conn, idempotency_key, ok=False, note=f"executor error, outcome unknown: {type(e).__name__}: {e}")
    ev_id = None
    if isinstance(result, dict) and result.get("evidence"):
        ev = result["evidence"]
        ev_id = evidence.record_evidence(conn, kind=ev.get("kind", "sent_message"), source=ev.get("source", "gateway"),
                                         uri=ev.get("uri"), path=ev.get("path"), description=ev.get("description"),
                                         claim=ev.get("claim"), entity_type="external_action", entity_id=began["action_id"])
    return complete_external(conn, idempotency_key, ok=True, evidence_id=ev_id)


def recover_in_flight(conn, older_than_seconds=600, now=None) -> list[str]:
    now = now or timeutil.now_utc()
    out = []
    with db.tx(conn):
        for r in conn.execute("SELECT * FROM external_actions WHERE state = 'IN_FLIGHT'").fetchall():
            started = timeutil.parse_when(r["attempted_at"] or r["updated_at"])
            if (now - started).total_seconds() >= older_than_seconds:
                _set_state(conn, r["id"], "IN_FLIGHT", "NEEDS_VERIFICATION",
                           "recovered after interruption; outcome unknown; never auto-retried")
                out.append(r["id"])
    return out


# --------------------------------------------------------------------------- detection (alerts)

GROUP_KINDS = {
    "deadlines": ("deadline_passed", "deadline_approaching", "solicitation_deadline", "approval_deadline",
                  "permission_expiring", "credential_expiring", "payment_overdue"),
    "followups": ("followup_overdue", "task_overdue", "next_action_overdue"),
    "aging": ("opportunity_stalled", "no_next_action"),
    "dedupe": ("duplicate_opportunity",),
    "verification": ("needs_verification", "run_interrupted"),
}


def _hours(ts, now):
    return (timeutil.parse_when(ts) - now).total_seconds() / 3600


def _detect_group(conn, group, now):
    out = []

    def alert(kind, severity, etype, eid, message):
        out.append({"kind": kind, "severity": severity, "entity_type": etype, "entity_id": eid, "message": message})

    if group == "deadlines":
        for o in conn.execute("SELECT * FROM opportunities WHERE status = 'active' AND deadline IS NOT NULL AND is_test = 0"):
            h = _hours(o["deadline"], now)
            if h < 0:
                alert("deadline_passed", "high", "opportunity", o["id"], f"deadline passed: {o['key']} ({timeutil.la_str(o['deadline'])})")
            elif h <= 72:
                alert("deadline_approaching", "high" if h <= 24 else "medium", "opportunity", o["id"],
                      f"deadline in {h:.0f}h: {o['key']} ({timeutil.la_str(o['deadline'])})")
        for s in conn.execute("SELECT * FROM solicitations WHERE status = 'open' AND decision IN ('bid','undecided','monitor') "
                              "AND response_deadline IS NOT NULL AND is_test = 0"):
            h = _hours(s["response_deadline"], now)
            if h <= 72:
                alert("solicitation_deadline", "high" if h <= 24 else "medium", "solicitation", s["id"],
                      f"solicitation {s['notice_id'] or s['key']} responses due {timeutil.la_str(s['response_deadline'])}"
                      + (" (PASSED)" if h < 0 else ""))
        for a in conn.execute("SELECT * FROM approvals WHERE status = 'pending' AND deadline IS NOT NULL"):
            h = _hours(a["deadline"], now)
            if h <= 48:
                alert("approval_deadline", "high", "approval", a["id"],
                      f"approval '{a['title']}' needs a decision by {timeutil.la_str(a['deadline'])}" + (" (PASSED)" if h < 0 else ""))
        for p in authz.list_permissions(conn):
            if p["expires_at"] and _hours(p["expires_at"], now) <= 168:
                alert("permission_expiring", "medium", "permission", p["id"], f"permission {p['key'] or p['id']} expires "
                      f"{timeutil.la_str(p['expires_at'])}")
        for c in conn.execute("SELECT * FROM credential_status WHERE expires_at IS NOT NULL"):
            h = _hours(c["expires_at"], now)
            if h <= 168:
                alert("credential_expiring", "high" if h <= 72 else "medium", "credential", c["name"],
                      f"credential {c['name']} expires {timeutil.la_str(c['expires_at'])}" + (" (EXPIRED)" if h < 0 else ""))
        for o in conn.execute("SELECT * FROM opportunities WHERE status = 'active' AND stage BETWEEN 13 AND 14 "
                              "AND expected_payment_date IS NOT NULL AND is_test = 0"):
            if _hours(o["expected_payment_date"], now) < 0:
                alert("payment_overdue", "critical", "opportunity", o["id"], f"expected payment overdue: {o['key']}")
    elif group == "followups":
        for f in conn.execute("SELECT * FROM followups WHERE status = 'pending' AND is_test = 0"):
            h = _hours(f["due_at"], now)
            if h < 0:
                alert("followup_overdue", "high" if h < -72 else "medium", "followup", f["id"], f"follow-up overdue: {f['action']}")
        for t in conn.execute("SELECT * FROM tasks WHERE status IN ('pending','in_progress','blocked') AND due_at IS NOT NULL "
                              "AND is_test = 0"):
            if _hours(t["due_at"], now) < 0:
                alert("task_overdue", "high" if t["payment_trigger"] else "medium", "task", t["id"], f"task overdue: {t['action']}")
        for o in conn.execute("SELECT * FROM opportunities WHERE status = 'active' AND next_action_due IS NOT NULL AND is_test = 0"):
            if _hours(o["next_action_due"], now) < 0:
                alert("next_action_overdue", "medium", "opportunity", o["id"], f"next action overdue: {o['key']}: {o['next_action']}")
    elif group == "aging":
        stall = {r["stage"]: r["stall_days"] for r in conn.execute("SELECT stage, stall_days FROM opportunity_stages")}
        for o in conn.execute("SELECT * FROM opportunities WHERE status = 'active' AND is_test = 0"):
            if not o["next_action"] or not o["next_action_due"]:
                alert("no_next_action", "medium", "opportunity", o["id"], f"active opportunity without a dated next action: {o['key']}")
            acts = [o["last_action_at"], o["created_at"]]
            h = conn.execute("SELECT max(changed_at) m FROM opportunity_stage_history WHERE opportunity_id = ?", (o["id"],)).fetchone()
            c = conn.execute("SELECT max(occurred_at) m FROM communications WHERE opportunity_id = ?", (o["id"],)).fetchone()
            acts += [h["m"], c["m"]]
            last = max(a for a in acts if a)
            idle_days = -_hours(last, now) / 24
            if idle_days > stall[o["stage"]]:
                alert("opportunity_stalled", "medium", "opportunity", o["id"],
                      f"stalled {idle_days:.0f} days at stage {o['stage']} (limit {stall[o['stage']]}): {o['key']}")
    elif group == "dedupe":
        for r in conn.execute("SELECT fingerprint, group_concat(key, ', ') keys, count(*) n FROM opportunities "
                              "WHERE status = 'active' AND is_test = 0 GROUP BY fingerprint HAVING n > 1"):
            alert("duplicate_opportunity", "medium", "opportunity", r["fingerprint"], f"possible duplicate opportunities: {r['keys']}")
    elif group == "verification":
        for x in conn.execute("SELECT * FROM external_actions WHERE state = 'NEEDS_VERIFICATION'"):
            alert("needs_verification", "high", "external_action", x["id"],
                  f"{x['action_type']} to {x['recipient'] or '-'} has an unknown outcome; verify manually")
        for r in interrupted_runs(conn):
            alert("run_interrupted", "medium", "execution_run", r["id"], f"run {r['id']} ({r['kind']}) was interrupted; `goat.py resume`")
    return out


def detect(conn, groups=tuple(GROUP_KINDS), now=None) -> list[dict]:
    now = now or timeutil.now_utc()
    at = timeutil.iso(now)
    all_alerts = []
    with db.tx(conn):
        for g in groups:
            found = _detect_group(conn, g, now)
            seen = set()
            for a in found:
                fp = db.sha256_text(f"{a['kind']}|{a['entity_type']}|{a['entity_id']}")
                seen.add(fp)
                row = conn.execute("SELECT id FROM alerts WHERE fingerprint = ? AND status = 'open'", (fp,)).fetchone()
                if row:
                    conn.execute("UPDATE alerts SET last_seen_at = ?, message = ?, severity = ? WHERE id = ?",
                                 (at, a["message"], a["severity"], row["id"]))
                else:
                    conn.execute("INSERT INTO alerts(id, fingerprint, kind, severity, entity_type, entity_id, message, status, "
                                 "first_seen_at, last_seen_at) VALUES (?,?,?,?,?,?,?, 'open', ?, ?)",
                                 (db.new_id("AL"), fp, a["kind"], a["severity"], a["entity_type"], a["entity_id"], a["message"], at, at))
            kinds = GROUP_KINDS[g]
            for r in conn.execute(f"SELECT id, fingerprint FROM alerts WHERE status = 'open' AND kind IN ({','.join('?' * len(kinds))})",
                                  kinds).fetchall():
                if r["fingerprint"] not in seen:
                    conn.execute("UPDATE alerts SET status = 'resolved', resolved_at = ? WHERE id = ?", (at, r["id"]))
            all_alerts += found
    return all_alerts


def open_alerts(conn, kinds=None):
    q = "SELECT * FROM alerts WHERE status = 'open'"
    p = []
    if kinds:
        q += f" AND kind IN ({','.join('?' * len(kinds))})"
        p = list(kinds)
    order = " ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, first_seen_at"
    return conn.execute(q + order, p).fetchall()
