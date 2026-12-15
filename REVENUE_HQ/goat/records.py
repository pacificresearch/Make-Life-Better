"""Operational records: organizations, contacts, opportunities (+stage history), applications,
communications, tasks, follow-ups, approvals, solicitations, experiments."""
from __future__ import annotations

from . import authz, db, evidence, money, timeutil
from .db import GoatError

TERMINAL_STATUSES = ("paid_closed", "rejected", "expired", "disqualified", "withdrawn", "uneconomic", "duplicate",
                     "closed_after_followup")
OPP_STATUSES = ("active",) + TERMINAL_STATUSES
OPP_STATUS_ALIASES = {"paid_and_closed": "paid_closed", "paid": "paid_closed",
                      "closed_after_reasonable_followup": "closed_after_followup",
                      "closed_after_reasonable_follow_up": "closed_after_followup",
                      "closed_after_follow_up": "closed_after_followup", "open": "active", "in_progress": "active"}
APP_STATUSES = ("identified", "prepared", "approval_required", "authorized", "needs_human", "submitted", "confirmed",
                "screening", "interview", "offer", "accepted", "rejected", "withdrawn", "expired")
APP_STATUS_ALIASES = {"applied": "submitted", "interviewing": "interview", "interview_scheduled": "interview",
                      "under_review": "confirmed", "in_review": "confirmed", "received": "confirmed",
                      "declined": "rejected", "not_selected": "rejected", "closed": "expired",
                      "draft": "prepared", "ready": "prepared", "pending_approval": "approval_required"}
APP_SUBMITTED = ("submitted", "confirmed", "screening", "interview", "offer", "accepted")
TASK_KINDS = ("immediate", "recurring", "deadline", "event", "approval_dependent", "human_dependent")
TASK_STATUSES = ("pending", "in_progress", "blocked", "failed", "deferred", "completed", "cancelled")
# Evidence kinds that support the claim implied by each external stage.
STAGE_EVIDENCE = {
    8: ("submission_confirmation", "portal_record", "sent_message", "email_thread"),
    9: ("email_thread", "interview_invitation", "calendar_invite", "portal_record"),
    10: ("interview_invitation", "calendar_invite", "email_thread"),
    11: ("executed_agreement", "documented_acceptance"),
    12: ("executed_agreement", "documented_acceptance"),
    13: ("invoice_record", "executed_agreement"),
    14: ("invoice_record", "executed_agreement"),
    15: ("settlement_record",),
    16: ("settlement_record",),
}


class RecordError(GoatError):
    pass


class DuplicateApplication(RecordError):
    pass


def _columns(conn, table):
    return {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def upsert(conn, table, key, fields: dict, *, id_prefix, immutable=(), is_test=0):
    """Idempotent upsert by key. Returns (id, 'created'|'updated'|'unchanged', changed_field_names)."""
    cols = _columns(conn, table)
    bad = [f for f in fields if f not in cols]
    if bad:
        raise RecordError(f"unknown {table} fields: {bad}")
    now = timeutil.now_iso()
    with db.tx(conn):
        row = conn.execute(f'SELECT * FROM "{table}" WHERE key = ?', (key,)).fetchone()
        if row is None:
            rid = db.new_id(id_prefix)
            data = dict(fields, id=rid, key=key)
            if "is_test" in cols:
                data["is_test"] = is_test
            if "created_at" in cols:
                data["created_at"] = now
            if "updated_at" in cols:
                data["updated_at"] = now
            names = list(data)
            conn.execute(f'INSERT INTO "{table}"({",".join(names)}) VALUES ({",".join("?" * len(names))})',
                         [data[n] for n in names])
            return rid, "created", list(fields)
        changed = {k: v for k, v in fields.items() if row[k] != v}
        for k in changed:
            if k in immutable:
                raise RecordError(f"{table}.{k} is immutable for {key}")
        if not changed:
            return row["id"], "unchanged", []
        sets = ", ".join(f"{k} = ?" for k in changed)
        extra = ", updated_at = ?" if "updated_at" in cols else ""
        params = list(changed.values()) + ([now] if extra else []) + [row["id"]]
        conn.execute(f'UPDATE "{table}" SET {sets}{extra} WHERE id = ?', params)
        return row["id"], "updated", list(changed)


def find_id(conn, table, ref):
    if ref is None:
        return None
    row = conn.execute(f'SELECT id FROM "{table}" WHERE id = ? OR key = ?', (ref, ref)).fetchone()
    if not row:
        raise RecordError(f"{table}: no record with id/key {ref!r}")
    return row["id"]


# ----------------------------------------------------------------------------- opportunities

def normalize_opp_status(status):
    s = (status or "active").strip().lower().replace(" ", "_").replace("-", "_")
    s = OPP_STATUS_ALIASES.get(s, s)
    if s not in OPP_STATUSES:
        raise RecordError(f"unknown opportunity status {status!r}; allowed: {', '.join(OPP_STATUSES)}")
    return s


def validate_stage(stage):
    if isinstance(stage, bool):
        raise RecordError("stage must be an integer 1-16")
    try:
        st = int(stage)
    except (TypeError, ValueError):
        raise RecordError(f"stage must be an integer 1-16, got {stage!r}")
    if str(stage).strip() != str(st) or not 1 <= st <= 16:
        raise RecordError(f"stage must be an integer 1-16, got {stage!r}")
    return st


def opp_fingerprint(org_name, title):
    return db.sha256_text(f"{db.norm_text(org_name)}|{db.norm_text(title)}")


def _verified_cash_for(conn, opp_id) -> int:
    return conn.execute(
        "SELECT COALESCE(sum(l.amount_cents),0) s FROM ledger_entries l JOIN evidence e ON e.id = l.evidence_id "
        "WHERE l.opportunity_id = ? AND l.kind IN ('gross_business_revenue','employment_compensation') "
        "AND l.settlement_status = 'settled' AND l.reverses_id IS NULL AND e.kind = 'settlement_record' "
        "AND e.status IN ('structural_ok','independently_verified')", (opp_id,)).fetchone()["s"]


def _require_cash_for_paid(conn, opp_id, stage, status):
    if (stage >= 15 or status == "paid_closed") and (opp_id is None or _verified_cash_for(conn, opp_id) <= 0):
        raise RecordError("stage 15/16 and paid_closed require verified settled cash linked to this opportunity "
                          "(record the payment with a settlement_record first)")


def save_opportunity(conn, key, fields: dict, *, reason="import", evidence_id=None, execution_id=None, is_test=0):
    """Create/update an opportunity by key; stage/status changes are appended to history."""
    f = dict(fields)
    f["stage"] = validate_stage(f.get("stage", 1))
    f["status"] = normalize_opp_status(f.get("status"))
    if f["status"] == "active" and not f.get("next_action"):
        raise RecordError(f"active opportunity {key} needs a next_action")
    org_name = None
    if f.get("organization_id"):
        r = conn.execute("SELECT name FROM organizations WHERE id = ?", (f["organization_id"],)).fetchone()
        org_name = r["name"] if r else None
    f["fingerprint"] = opp_fingerprint(org_name, f.get("title"))
    with db.tx(conn):
        prev = conn.execute("SELECT id, stage, status FROM opportunities WHERE key = ?", (key,)).fetchone()
        _require_cash_for_paid(conn, prev["id"] if prev else None, f["stage"], f["status"])
        oid, action, changed = upsert(conn, "opportunities", key, f, id_prefix="OPP", is_test=is_test)
        if action == "created" or ("stage" in changed or "status" in changed):
            conn.execute(
                "INSERT INTO opportunity_stage_history(opportunity_id, from_stage, to_stage, from_status, to_status, reason, "
                "evidence_id, execution_id, changed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (oid, prev["stage"] if prev else None, f["stage"], prev["status"] if prev else None, f["status"], reason,
                 evidence_id, execution_id, timeutil.now_iso()))
    return oid, action


def update_stage(conn, ref, stage, *, status=None, reason, evidence_id=None, next_action=None, next_action_due=None,
                 execution_id=None):
    stage = validate_stage(stage)
    with db.tx(conn):
        o = conn.execute("SELECT * FROM opportunities WHERE id = ? OR key = ?", (ref, ref)).fetchone()
        if not o:
            raise RecordError(f"no opportunity {ref}")
        new_status = normalize_opp_status(status or o["status"])
        _require_cash_for_paid(conn, o["id"], stage, new_status)
        na = next_action if next_action is not None else o["next_action"]
        if new_status == "active" and not na:
            raise RecordError("active opportunity needs a next_action")
        now = timeutil.now_iso()
        conn.execute("UPDATE opportunities SET stage = ?, status = ?, next_action = ?, next_action_due = COALESCE(?, next_action_due), "
                     "last_action = ?, last_action_at = ?, updated_at = ? WHERE id = ?",
                     (stage, new_status, na, timeutil.iso(next_action_due), reason, now, now, o["id"]))
        conn.execute(
            "INSERT INTO opportunity_stage_history(opportunity_id, from_stage, to_stage, from_status, to_status, reason, "
            "evidence_id, execution_id, changed_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (o["id"], o["stage"], stage, o["status"], new_status, reason, evidence_id, execution_id, now))
    return o["id"]


def opportunity_evidence_ids(conn, opp_id):
    ids = [r["evidence_id"] for r in conn.execute(
        "SELECT evidence_id FROM opportunity_stage_history WHERE opportunity_id = ? AND evidence_id IS NOT NULL", (opp_id,))]
    ids += [r["id"] for r in conn.execute("SELECT id FROM evidence WHERE entity_type = 'opportunity' AND entity_id = ?", (opp_id,))]
    ids += [r["confirmation_evidence_id"] for r in conn.execute(
        "SELECT confirmation_evidence_id FROM applications WHERE opportunity_id = ?", (opp_id,))]
    ids += [r["evidence_id"] for r in conn.execute("SELECT evidence_id FROM communications WHERE opportunity_id = ?", (opp_id,))]
    ids += [r["evidence_id"] for r in conn.execute("SELECT evidence_id FROM ledger_entries WHERE opportunity_id = ?", (opp_id,))]
    return [i for i in ids if i]


def stage_support(conn, opp) -> str:
    """VERIFIED / UNVERIFIED for the claim implied by the opportunity's current stage; 'internal' for stages 1-7."""
    stage = opp["stage"]
    if stage < 8:
        if stage >= 2 and not (opp["source_url"] or opp["verified_on"]):
            return "UNVERIFIED"
        return "internal"
    status, _ = evidence.kinds_support(conn, opportunity_evidence_ids(conn, opp["id"]), STAGE_EVIDENCE[stage])
    if stage >= 15 and _verified_cash_for(conn, opp["id"]) <= 0:
        return "UNVERIFIED"
    return status


# ----------------------------------------------------------------------------- applications

def normalize_app_status(status):
    s = (status or "identified").strip().lower().replace(" ", "_").replace("-", "_")
    s = APP_STATUS_ALIASES.get(s, s)
    if s not in APP_STATUSES:
        raise RecordError(f"unknown application status {status!r}; allowed: {', '.join(APP_STATUSES)}")
    return s


def app_dedupe_key(employer, req_id, title):
    return f"{db.norm_text(employer)}|{db.norm_text(req_id) if req_id else db.norm_text(title)}"


def save_application(conn, key, fields: dict, *, is_test=0):
    f = dict(fields)
    f["status"] = normalize_app_status(f.get("status"))
    f["dedupe_key"] = app_dedupe_key(f.get("employer"), f.get("req_id"), f.get("title"))
    with db.tx(conn):
        other = conn.execute("SELECT key FROM applications WHERE dedupe_key = ? AND key != ?", (f["dedupe_key"], key)).fetchone()
        if other:
            raise DuplicateApplication(f"application {key} duplicates existing application {other['key']} "
                                       f"(same employer and requisition/title)")
        if f["status"] in APP_SUBMITTED and not f.get("confirmation_evidence_id"):
            raise RecordError(f"application {key} with status {f['status']} needs submission evidence")
        return upsert(conn, "applications", key, f, id_prefix="APP", is_test=is_test)[:2]


# ----------------------------------------------------------------------------- communications

def save_communication(conn, key, fields: dict, *, is_test=0):
    f = dict(fields)
    if f.get("status") in ("sent", "received") and not f.get("evidence_id"):
        raise RecordError(f"communication {key} is {f['status']} but has no evidence")
    return upsert(conn, "communications", key, f, id_prefix="COM", is_test=is_test)[:2]


def mark_communication_sent(conn, ref, evidence_id, occurred_at=None):
    if not evidence_id:
        raise RecordError("marking a communication sent requires evidence (sent message record)")
    with db.tx(conn):
        cid = find_id(conn, "communications", ref)
        conn.execute("UPDATE communications SET status = 'sent', evidence_id = ?, occurred_at = COALESCE(?, occurred_at, ?), "
                     "updated_at = ? WHERE id = ?", (evidence_id, timeutil.iso(occurred_at), timeutil.now_iso(),
                                                     timeutil.now_iso(), cid))
    return cid


# ----------------------------------------------------------------------------- tasks / follow-ups

def add_task(conn, *, action, completion_conditions, kind="immediate", status="pending", priority=50, due_at=None,
             opportunity_id=None, requires_authorization=None, expected_impact_cents=None, expected_impact_note=None,
             personal_minutes=None, payment_trigger=False, max_retries=3, recurrence=None, key=None, dedupe_key=None,
             evidence_ref=None, is_test=0):
    if kind not in TASK_KINDS:
        raise RecordError(f"unknown task kind {kind!r}; allowed: {', '.join(TASK_KINDS)}")
    if status not in TASK_STATUSES:
        raise RecordError(f"unknown task status {status!r}; allowed: {', '.join(TASK_STATUSES)}")
    if not completion_conditions:
        raise RecordError("tasks need explicit completion conditions")
    fields = dict(opportunity_id=opportunity_id, action=action, kind=kind, status=status, priority=int(priority),
                  due_at=timeutil.iso(due_at), requires_authorization=requires_authorization,
                  expected_impact_cents=expected_impact_cents, expected_impact_note=expected_impact_note,
                  personal_minutes=personal_minutes, completion_conditions=completion_conditions,
                  payment_trigger=1 if payment_trigger else 0, max_retries=int(max_retries), recurrence=recurrence,
                  dedupe_key=dedupe_key or db.sha256_text(f"{opportunity_id}|{db.norm_text(action)}"),
                  evidence_ref=evidence_ref)
    key = key or db.new_id("taskkey")
    if status == "completed":
        prev = conn.execute("SELECT completed_at FROM tasks WHERE key = ?", (key,)).fetchone()
        fields["completed_at"] = prev["completed_at"] if prev and prev["completed_at"] else timeutil.now_iso()
    with db.tx(conn):
        dup = conn.execute("SELECT key FROM tasks WHERE dedupe_key = ? AND key != ? AND status NOT IN ('completed','cancelled')",
                           (fields["dedupe_key"], key)).fetchone()
        if dup:
            raise RecordError(f"duplicate task: an open task {dup['key']} already covers this action")
        return upsert(conn, "tasks", key, fields, id_prefix="TASK", is_test=is_test)[:2]


def complete_task(conn, ref, evidence_id):
    if not evidence_id:
        raise RecordError("completing a task requires evidence")
    st = evidence.validate(conn, evidence_id)
    if st == "broken":
        raise RecordError(f"evidence {evidence_id} is broken; cannot complete task on broken evidence")
    with db.tx(conn):
        tid = find_id(conn, "tasks", ref)
        now = timeutil.now_iso()
        conn.execute("UPDATE tasks SET status = 'completed', evidence_ref = ?, completed_at = ?, updated_at = ? WHERE id = ?",
                     (evidence_id, now, now, tid))
    return tid


def fail_task(conn, ref, reason, *, execution_id=None):
    """Bounded retries: increments retry_count; past max_retries the task is FAILED (needs a human)."""
    with db.tx(conn):
        t = conn.execute("SELECT * FROM tasks WHERE id = ? OR key = ?", (ref, ref)).fetchone()
        if not t:
            raise RecordError(f"no task {ref}")
        retries = t["retry_count"] + 1
        status = "failed" if retries > t["max_retries"] else "pending"
        conn.execute("UPDATE tasks SET retry_count = ?, status = ?, failure_reason = ?, execution_id = ?, updated_at = ? "
                     "WHERE id = ?", (retries, status, reason, execution_id, timeutil.now_iso(), t["id"]))
    return status


def save_followup(conn, key, fields, *, is_test=0):
    f = dict(fields)
    if not f.get("due_at") or not f.get("action"):
        raise RecordError(f"follow-up {key} needs due_at and action")
    return upsert(conn, "followups", key, f, id_prefix="FU", is_test=is_test)[:2]


def complete_followup(conn, ref, evidence_id=None):
    with db.tx(conn):
        fid = find_id(conn, "followups", ref)
        now = timeutil.now_iso()
        conn.execute("UPDATE followups SET status = 'done', done_at = ?, evidence_id = ?, updated_at = ? WHERE id = ?",
                     (now, evidence_id, now, fid))
    return fid


# ----------------------------------------------------------------------------- approvals

def materials_hash(path):
    if not path:
        return None
    p = evidence.resolve_path(path)
    return db.sha256_file(p) if p.is_file() else None


def save_approval(conn, key, fields):
    f = dict(fields)
    status = f.get("status") or "pending"
    if status not in ("pending", "withdrawn", "expired"):
        raise RecordError(f"approval {key}: status {status!r} cannot be imported; approvals are decided only with "
                          "`goat.py approvals decide ... --principal-confirmed`")
    f["status"] = status
    f.setdefault("action_type", f"approval:{key}")
    if f.get("materials_path") and not f.get("materials_sha256"):
        f["materials_sha256"] = materials_hash(f["materials_path"])
    row = conn.execute("SELECT status FROM approvals WHERE key = ?", (key,)).fetchone()
    if row and row["status"] not in ("pending",):
        return conn.execute("SELECT id FROM approvals WHERE key = ?", (key,)).fetchone()["id"], "unchanged"
    return upsert(conn, "approvals", key, f, id_prefix="APR")[:2]


def decide_approval(conn, ref, decision, *, principal_confirmed, note=None, expires_at=None):
    """Principal decision. 'approved' creates a single-use permission bound to action, recipient, materials, exposure."""
    if decision not in ("approved", "rejected", "modified"):
        raise RecordError("decision must be approved, rejected or modified")
    a = conn.execute("SELECT * FROM approvals WHERE id = ? OR key = ?", (ref, ref)).fetchone()
    if not a:
        raise RecordError(f"no approval {ref}")
    if a["status"] != "pending":
        raise RecordError(f"approval {a['key']} is already {a['status']}")
    if principal_confirmed is not True:
        authz._refuse(conn, f"decide approval {a['key']}", "missing --principal-confirmed")
    perm_id = None
    if decision == "approved":
        current = materials_hash(a["materials_path"]) if a["materials_path"] else None
        if a["materials_path"] and current != a["materials_sha256"]:
            raise RecordError("materials changed (or are missing) since the approval was requested; re-queue the approval")
        perm_id = authz.grant(conn, effect="allow", granted_action=a["action_type"] or f"approval:{a['key']}",
                              recipient=a["recipient"], approved_materials=[a["materials_sha256"]] if a["materials_sha256"] else [],
                              max_exposure_cents=a["exposure_cents"] or 0, expires_at=expires_at or a["deadline"],
                              evidence=f"principal decision on approval {a['key']}: {note or 'approved'}",
                              source="principal", principal_confirmed=True, single_use=True, approval_id=a["id"],
                              scope={"exact_action": a["exact_action"]})
    with db.tx(conn):
        conn.execute("UPDATE approvals SET status = ?, decided_at = ?, decision_note = ?, permission_id = ?, updated_at = ? "
                     "WHERE id = ?", (decision, timeutil.now_iso(), note, perm_id, timeutil.now_iso(), a["id"]))
    return perm_id


# ----------------------------------------------------------------------------- solicitations / experiments / orgs

def save_simple(conn, table, key, fields, *, id_prefix, is_test=0):
    return upsert(conn, table, key, fields, id_prefix=id_prefix, is_test=is_test)[:2]


def experiment_signature(channel, intervention):
    return db.sha256_text(f"{db.norm_text(channel)}|{db.norm_text(intervention)}")
