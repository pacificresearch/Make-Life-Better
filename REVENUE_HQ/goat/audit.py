"""Independent audit: re-derives claims from records instead of trusting stored status fields."""
from __future__ import annotations

import datetime as _dt

from . import analytics, controller, db, evidence, findings, ledger, records, scheduler, targets, timeutil


# Findings that describe a current STATE re-derived on every audit. When the audit no longer detects the state, the
# finding is closed automatically with a note (the row and its history stay). Everything else - bypass attempts,
# denied actions, key reuse, run failures, reconciliation and analytics findings - needs an explicit resolution.
AUTO_CLOSE_CATEGORIES = ("no_backup", "stale_backup", "unverified_backup", "backup_not_offsite", "broken_evidence",
                         "unsupported_stage_claim", "unverified_submission", "unsupported_completion",
                         "action_needs_verification", "action_without_evidence", "test_data_in_production",
                         "unsupported_schedule_claim", "target_missed_unreviewed")


def _close_cleared_conditions(conn, raised_ids, now) -> int:
    stamp = timeutil.iso(now)
    closed = 0
    q = ",".join("?" * len(AUTO_CLOSE_CATEGORIES))
    for r in conn.execute(f"SELECT id FROM audit_findings WHERE status = 'open' AND detected_by = 'audit' "
                          f"AND bypass_attempt = 0 AND category IN ({q})", AUTO_CLOSE_CATEGORIES).fetchall():
        if r["id"] not in raised_ids:
            findings.resolve_finding(conn, r["id"], "corrected",
                                     f"automatic: condition no longer detected by the audit at {stamp}")
            closed += 1
    return closed


def run_audit(conn, now=None) -> dict:
    now = now or timeutil.now_utc()
    new = []

    def f(category, severity, etype, eid, desc, action, **kw):
        new.append(findings.open_finding(conn, category=category, severity=severity, entity_type=etype, entity_id=eid,
                                         description=desc, required_action=action, detected_by="audit", **kw))

    # 1. Ledger / cash claims
    recon = ledger.reconcile(conn, now)
    # 2. Evidence integrity for anything that rests on it
    ev = evidence.validate_all(conn)
    for eid in ev["broken"]:
        users = []
        for table, col in (("tasks", "evidence_ref"), ("ledger_entries", "evidence_id"), ("applications", "confirmation_evidence_id"),
                           ("communications", "evidence_id"), ("agreements", "evidence_id"), ("external_actions", "evidence_id")):
            users += [f"{table}:{r['id']}" for r in conn.execute(f"SELECT id FROM {table} WHERE {col} = ?", (eid,))]
        if users:
            f("broken_evidence", "high", "evidence", eid, f"evidence {eid} is broken but supports {', '.join(users[:5])}",
              "Restore the file / correct the hash, or downgrade the dependent claims to UNVERIFIED.")
    # 3. Stage claims without supporting evidence
    for o in conn.execute("SELECT * FROM opportunities WHERE status = 'active' AND stage >= 8 AND is_test = 0").fetchall():
        if records.stage_support(conn, o) != "VERIFIED":
            f("unsupported_stage_claim", "medium", "opportunity", o["id"],
              f"{o['key']} is at stage {o['stage']} without evidence of the matching kind ({'/'.join(records.STAGE_EVIDENCE[o['stage']])})",
              "Attach evidence or move the opportunity back to the last supported stage. Reports show it as UNVERIFIED.")
    for a in conn.execute("SELECT a.id, a.key, e.kind, e.status FROM applications a LEFT JOIN evidence e ON "
                          "e.id = a.confirmation_evidence_id WHERE a.status IN ('submitted','confirmed','screening','interview',"
                          "'offer','accepted') AND a.is_test = 0"):
        if a["kind"] not in ("submission_confirmation", "portal_record") or a["status"] not in evidence.OK_STATUSES:
            f("unverified_submission", "medium", "application", a["id"],
              f"application {a['key']} claims submission but its evidence is {a['kind'] or 'missing'}/{a['status'] or '-'}",
              "Capture the submission confirmation (email or portal record).")
    # 4. Completed tasks whose evidence is not structurally valid
    for t in conn.execute("SELECT t.id, t.key, e.status FROM tasks t LEFT JOIN evidence e ON e.id = t.evidence_ref "
                          "WHERE t.status = 'completed'"):
        if t["status"] not in evidence.OK_STATUSES:
            f("unsupported_completion", "medium", "task", t["id"], f"task {t['key']} completed on {t['status'] or 'missing'} evidence",
              "Attach valid evidence or reopen the task.")
    # 5. Gateway states needing a human
    for x in conn.execute("SELECT * FROM external_actions WHERE state = 'NEEDS_VERIFICATION'"):
        f("action_needs_verification", "high", "external_action", x["id"],
          f"{x['action_type']} to {x['recipient'] or '-'} has an unknown outcome",
          "Check the real-world outcome; resolve with `goat.py action resolve`.")
    for x in conn.execute("SELECT * FROM external_actions WHERE state = 'CONFIRMED' AND evidence_id IS NULL"):
        f("action_without_evidence", "medium", "external_action", x["id"], f"{x['action_type']} confirmed without evidence",
          "Attach the sent-message / submission record.")
    # 6. Production hygiene
    if db.environment(conn) == "production":
        for table in ("ledger_entries", "opportunities", "applications", "payments", "invoices", "evidence", "tasks"):
            n = conn.execute(f"SELECT count(*) c FROM {table} WHERE is_test = 1").fetchone()["c"]
            if n:
                f("test_data_in_production", "critical", table, None, f"{n} test rows in production table {table}",
                  "Remove the test rows by restoring a clean backup; find how they bypassed the guard.")
    # 7. Scheduling claims vs heartbeats
    for j in conn.execute("SELECT * FROM scheduled_jobs").fetchall():
        if j["status"] == "VERIFIED_SCHEDULED_EXECUTION" and scheduler.derive_status(conn, j) != "VERIFIED_SCHEDULED_EXECUTION":
            f("unsupported_schedule_claim", "critical", "scheduled_job", j["name"],
              f"{j['name']} claims VERIFIED_SCHEDULED_EXECUTION without a scheduled heartbeat", "Reset the status; never claim unverified scheduling.")
    # 8. Backups
    b = conn.execute("SELECT * FROM backups ORDER BY created_at DESC LIMIT 1").fetchone()
    if not b:
        f("no_backup", "high", "backup", None, "no backup has been recorded", "Run `goat.py backup` and copy it off this machine.",
          fingerprint=db.sha256_text("no_backup"))
    else:
        age_h = (now - timeutil.parse_when(b["created_at"])).total_seconds() / 3600
        if age_h > 36:
            f("stale_backup", "high", "backup", b["id"], f"latest backup is {age_h:.0f}h old", "Run `goat.py backup`.",
              fingerprint=db.sha256_text("stale_backup"))
        if b["verify_ok"] != 1:
            f("unverified_backup", "high", "backup", b["id"], "latest backup has not passed verification",
              "Run `goat.py verify-backup <zip>`.")
        if not b["offsite_ref"]:
            f("backup_not_offsite", "medium", "backup", b["id"], "latest backup exists only on this ephemeral machine",
              "Upload it to the private Drive folder and run `goat.py backup-record-offsite`.",
              fingerprint=db.sha256_text("backup_not_offsite"))
    # 9. Missed targets need a shortfall analysis (mandate Article 3)
    for t in targets.progress(conn, now):
        if t["status"] == "MISSED" and t["reviews"] == 0:
            f("target_missed_unreviewed", "high", "financial_target", t["id"],
              f"target {t['key']} missed: {t['actual_cents'] / 100:,.2f} of {t['target_cents'] / 100:,.2f} USD",
              "Record cause, corrective action and revised forecast: `goat.py targets review`.")
    # 10. Failed runs in the last 24h
    since = timeutil.iso(now - _dt.timedelta(hours=24))
    for r in conn.execute("SELECT * FROM execution_runs WHERE status IN ('failed','partial') AND started_at >= ?", (since,)):
        f("run_failure", "medium", "execution_run", r["id"], f"run {r['id']} ended {r['status']}: {r['error'] or ''}",
          "Inspect execution_errors and fix the failing step.")
    exp = analytics.experiment_review(conn)
    controller.detect(conn, now=now)
    auto_closed = _close_cleared_conditions(conn, set(new), now)
    return {"new_or_updated_findings": len(set(new)), "reconcile_issues": len(recon), "evidence": ev["counts"],
            "flagged_experiments": len(exp["flagged"]), "auto_closed": auto_closed,
            "open_findings": conn.execute("SELECT count(*) c FROM audit_findings WHERE status = 'open'").fetchone()["c"]}
