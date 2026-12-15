"""`python3 goat.py <command>` - see OPERATIONS.md for the full command reference."""
from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys
import unittest

from . import (analytics, audit, authz, backup, controller, dashboard, db, evidence, findings, health, importer, ledger,
               money, priority, records, reports, scheduler, targets, timeutil)
from .money import fmt

EXIT_OK, EXIT_ERR, EXIT_UNVERIFIED, EXIT_LOCKED = 0, 1, 2, 3


def out(obj):
    print(json.dumps(obj, indent=2, default=str) if isinstance(obj, (dict, list)) else obj)


def open_db(args):
    path = db.db_path(args.db)
    if not path.exists():
        print("FINANCIAL RESULT: UNVERIFIED")
        print(f"database not found: {path}")
        print("Restore the latest backup:  python3 goat.py restore <zip>   (Drive folder 'REVENUE_HQ backup (private)')")
        print("or create a new production database:  python3 goat.py migrate")
        raise SystemExit(EXIT_UNVERIFIED)
    conn = db.connect(path)
    if db.environment(conn) is None:
        print("FINANCIAL RESULT: UNVERIFIED")
        print(f"{path} is not a stamped GOAT database; run: python3 goat.py migrate")
        raise SystemExit(EXIT_UNVERIFIED)
    db.migrate(conn)  # idempotent; applies migrations shipped with newer code
    return conn


def _attest(s):
    return {a.strip(): True for a in (s or "").split(",") if a.strip()}


def _cents(v, cur="USD"):
    return money.to_minor(v, cur) if v not in (None, "") else None


def _payload_hash(args, required=True):
    if getattr(args, "materials", None):
        return db.sha256_file(evidence.resolve_path(args.materials))
    if getattr(args, "payload_hash", None):
        return args.payload_hash
    if not required:
        return None
    raise db.GoatError("give --materials FILE or --payload-hash SHA256")


# ------------------------------------------------------------------ handlers

def cmd_migrate(a):
    conn = db.init_db(db.db_path(a.db), a.environment)
    n = scheduler.seed_jobs(conn)
    out({"database": str(db.db_path(a.db)), "environment": db.environment(conn), "schema_version": db.schema_version(conn),
         "scheduled_jobs_seeded": n})


def cmd_status(a):
    conn = open_db(a)
    r = reports.build(conn)
    out(r if a.json else reports.render_text(r))


def cmd_next(a):
    conn = open_db(a)
    q = priority.build_queue(conn, limit=1)
    out(priority.explain(q[0]) if q else "No actionable item is recorded. Add opportunities/tasks (goat.py import-json FILE).")


def cmd_queue(a):
    conn = open_db(a)
    q = priority.build_queue(conn, limit=a.limit)
    if a.explain:
        out("\n\n".join(priority.explain(i) for i in q) or "Queue is empty.")
        return
    for i, x in enumerate(q, 1):
        due = f"  due {timeutil.la_str(x['due'])}" if x.get("due") else ""
        print(f"{i:>3}. [{x['type']:<11} tier {x['tier']} score {x['score']:>6}] {x.get('key') or x['id']}: "
              f"{x.get('action') or x['title']}{due}")
    if not q:
        print("Queue is empty.")


def cmd_overdue(a):
    conn = open_db(a)
    controller.detect(conn, ("deadlines", "followups"))
    rows = controller.open_alerts(conn, reports.OVERDUE_KINDS)
    for r in rows:
        print(f"[{r['severity']}] {r['message']}")
    if not rows:
        print("Nothing overdue.")


def cmd_opportunities(a):
    conn = open_db(a)
    if a.opp_cmd == "update-stage":
        oid = records.update_stage(conn, a.ref, a.stage, status=a.status, reason=a.reason, evidence_id=a.evidence_id,
                                   next_action=a.next_action, next_action_due=a.next_action_due)
        o = conn.execute("SELECT * FROM opportunities WHERE id = ?", (oid,)).fetchone()
        out({"opportunity": o["key"], "stage": o["stage"], "status": o["status"], "evidence": records.stage_support(conn, o)})
        return
    q = "SELECT * FROM opportunities WHERE is_test = 0" + ("" if a.all else " AND status = 'active'") + " ORDER BY stage DESC, deadline"
    rows = conn.execute(q).fetchall()
    for o in rows:
        print(f"{o['key']}  stage {o['stage']:>2} {o['status']:<10} [{records.stage_support(conn, o)}] {o['title']}"
              f"\n      next: {o['next_action'] or '-'} (due {timeutil.la_str(o['next_action_due'])})"
              f"  value {fmt(o['gross_value_low_cents'], unknown='?')}..{fmt(o['gross_value_high_cents'], unknown='?')} {o['value_basis']}")
    if not rows:
        print("No opportunities recorded.")


def cmd_approvals(a):
    conn = open_db(a)
    if a.apr_cmd == "decide":
        pid = records.decide_approval(conn, a.ref, a.decision, principal_confirmed=a.principal_confirmed, note=a.note,
                                      expires_at=a.expires)
        out({"approval": a.ref, "decision": a.decision, "single_use_permission": pid})
        return
    rows = conn.execute("SELECT * FROM approvals WHERE status = ? ORDER BY deadline IS NULL, deadline", (a.status,)).fetchall()
    for r in rows:
        print(f"{r['key']}: {r['title']}\n  action: {r['exact_action']}\n  recipient: {r['recipient'] or '-'}  exposure: "
              f"{r['exposure'] or '$0'}  deadline: {timeutil.la_str(r['deadline'])}\n  materials: {r['materials_path'] or '-'}")
    if not rows:
        print(f"No {a.status} approvals.")


def cmd_followups(a):
    conn = open_db(a)
    if a.fu_cmd == "done":
        records.complete_followup(conn, a.ref, a.evidence_id)
        print(f"follow-up {a.ref} done")
        return
    rows = conn.execute("SELECT f.*, o.key ok FROM followups f LEFT JOIN opportunities o ON o.id = f.opportunity_id "
                        "WHERE f.status = 'pending' ORDER BY f.due_at").fetchall()
    for r in rows:
        print(f"{timeutil.la_str(r['due_at'])}  {r['key']}: {r['action']} ({r['channel'] or '-'}; {r['ok'] or '-'})")
    if not rows:
        print("No pending follow-ups.")


def cmd_deadlines(a):
    conn = open_db(a)
    r = reports.build(conn)
    for d in r["deadlines"]:
        print(f"{timeutil.la_str(d['due'])}  [{d['type']}] {d['what']}")
    if not r["deadlines"]:
        print("No deadlines in the next 14 days.")


def cmd_revenue(a):
    conn = open_db(a)
    s = ledger.summary(conn)
    print("\n".join(reports.headline(s, db.environment(conn))))
    for k in ("collected_verified_cents", "collected_today_cents", "collected_week_cents", "collected_month_cents",
              "revenue_verified_cents", "compensation_verified_cents", "settled_but_unverified_cents", "pending_inflows_cents",
              "expenses_cents", "net_cash_cents", "business_net_profit_cents", "receivables_cents", "customer_deposits_cents",
              "refunds_reimbursements_cents", "internal_transfers_cents", "loan_proceeds_cents", "confirmed_future_payments_cents",
              "verified_savings_cents"):
        print(f"  {k[:-6]:<32} {fmt(s[k])}")
    print(f"  {'recurring_mrr (executed agreements)':<32} {fmt(s['recurring']['mrr_cents'])}")
    if s["non_usd_entries"]:
        print(f"  non-USD entries (not converted, not in totals): {s['non_usd_entries']}")


def cmd_expenses(a):
    conn = open_db(a)
    rows = conn.execute("SELECT * FROM expenses WHERE is_test = 0 ORDER BY incurred_at").fetchall()
    for r in rows:
        print(f"{timeutil.la_str(r['incurred_at'])}  {fmt(r['amount_cents'], r['currency'])}  {r['vendor'] or '-'}  {r['category'] or '-'}")
    print(f"total (settled + pending, USD): {fmt(ledger.expenses_total(conn))}")


def cmd_receivables(a):
    conn = open_db(a)
    rows = ledger.receivables(conn)
    for r in rows:
        print(f"{r['invoice_number']}  {r['counterparty']}  outstanding {fmt(r['outstanding_cents'])} of {fmt(r['amount_cents'])}"
              f"  due {timeutil.la_str(r['due_at'])}")
    print(f"total receivables (NOT cash): {fmt(sum(r['outstanding_cents'] for r in rows))}")


def cmd_targets(a):
    conn = open_db(a)
    if a.tgt_cmd == "seed":
        out(targets.seed(conn))
        return
    if a.tgt_cmd == "review":
        targets.review(conn, a.key, principal_cause=a.cause, corrective_action=a.action, revised_forecast=a.forecast)
        print(f"review recorded for {a.key}")
        return
    rows = targets.progress(conn)
    for t in rows:
        print(f"{t['key']:<7} {t['status']:<7} {fmt(t['actual_cents']):>14} / {fmt(t['target_cents']):<14} "
              f"due {timeutil.la_str(t['due_at'])}  ({t['basis']})")
    if not rows:
        print("Targets not seeded: python3 goat.py targets seed")


def cmd_experiments(a):
    conn = open_db(a)
    r = analytics.experiment_review(conn)
    for e in r["experiments"]:
        print(f"{e['key']}  [{e['status']}] {e['channel']}: {e['hypothesis']}")
    for f in r["flagged"]:
        print(f"FLAGGED: {f['experiment']} repeats an approach that failed {f['prior_failures']} times")
    if not r["experiments"]:
        print("No experiments recorded.")
    print("\nChannels:")
    for c in analytics.by_channel(conn):
        print(f"  {c['channel']}: {c['opportunities']} opps, submitted {c['submitted']}, response "
              f"{c['response_rate']['value'] or c['response_rate']['flag']}, collected {fmt(c['collected_cents'])}")


def cmd_audit(a):
    conn = open_db(a)
    if a.audit_cmd == "run":
        out(audit.run_audit(conn))
        return
    if a.audit_cmd == "resolve":
        findings.resolve_finding(conn, a.id, a.status, a.note, a.evidence_id)
        print(f"finding {a.id} -> {a.status}")
        return
    rows = findings.list_findings(conn, a.status)
    for f in rows:
        print(f"[{f['severity']}] {f['id']} {f['category']}{' (BYPASS ATTEMPT)' if f['bypass_attempt'] else ''}: "
              f"{f['description']}\n    required: {f['required_action']}  (seen {f['occurrences']}x, status {f['status']})")
    if not rows:
        print(f"No {a.status} findings.")


def cmd_reconcile(a):
    conn = open_db(a)
    issues = ledger.reconcile(conn)
    for i in issues:
        print(f"[{i['severity']}] {i['category']}: {i['description']}")
    print(f"{len(issues)} reconciliation issue(s); each is recorded as an audit finding." if issues else "Ledger reconciles: no issues.")


def _session_state(conn):
    q = priority.build_queue(conn, limit=10)
    s = ledger.summary(conn)
    return {"collected_verified_cents": s["collected_verified_cents"], "receivables_cents": s["receivables_cents"],
            "top_queue": [{"type": x["type"], "key": x.get("key"), "action": x.get("action"), "tier": x["tier"]} for x in q],
            "pending_approvals": conn.execute("SELECT count(*) c FROM approvals WHERE status = 'pending'").fetchone()["c"],
            "needs_verification": [r["idempotency_key"] for r in conn.execute(
                "SELECT idempotency_key FROM external_actions WHERE state = 'NEEDS_VERIFICATION'")],
            "open_findings": conn.execute("SELECT count(*) c FROM audit_findings WHERE status = 'open'").fetchone()["c"]}


def cmd_checkpoint(a):
    conn = open_db(a)
    state = _session_state(conn)
    if a.state_file:
        state["extra"] = json.loads(pathlib.Path(a.state_file).read_text(encoding="utf-8"))
    controller.save_checkpoint(conn, None, state, note=a.note, kind="session")
    print(f"session checkpoint saved ({timeutil.la_str(timeutil.now_utc())}): {a.note or ''}")


def cmd_resume(a):
    conn = open_db(a)
    res = scheduler.resume(conn)
    if res:
        out({"resumed_run": res["resumed_from"], "new_execution": res["execution_id"], "skipped_completed": res["skipped_completed"],
             "ran": res["steps"], "status": res["status"], "failed": res["failed"]})
    else:
        print("No interrupted run to resume.")
    cp = controller.latest_checkpoint(conn, kind="session")
    if cp:
        print(f"\nLatest session checkpoint {timeutil.la_str(cp['created_at'])}: {cp['note'] or ''}")
        out(cp["state"])
    nv = conn.execute("SELECT * FROM external_actions WHERE state = 'NEEDS_VERIFICATION'").fetchall()
    for x in nv:
        print(f"NEEDS VERIFICATION: {x['idempotency_key']} {x['action_type']} -> {x['recipient'] or '-'} "
              "(resolve: goat.py action resolve KEY --outcome CONFIRMED|FAILED --note ...)")
    q = priority.build_queue(conn, limit=5)
    print("\nNext actions:")
    for x in q:
        print(f"  [{x['type']} t{x['tier']}] {x.get('key') or x['id']}: {x.get('action') or x['title']}")
    if not q:
        print("  queue empty")


def cmd_schedule_status(a):
    conn = open_db(a)
    s = scheduler.schedule_status(conn)
    for j in s["jobs"]:
        lh = j["last_heartbeat"]
        print(f"{j['name']:<10} {j['status']:<29} {j['cron']:<40} ref={j['external_schedule_ref'] or '-'}  last="
              f"{(lh['trigger'] + ' ' + lh['status'] + ' ' + timeutil.la_str(lh['finished_at'])) if lh else 'never'}")
    if not s["jobs"]:
        print("No jobs seeded (python3 goat.py migrate).")
    for m in s["missed"]:
        print(f"MISSED: {m['job']} due {m['due_local']}")


def cmd_schedule_register(a):
    conn = open_db(a)
    scheduler.register_schedule(conn, a.job, a.ref, a.since)
    print(f"{a.job} registered as externally scheduled (ref {a.ref}); status: "
          f"{conn.execute('SELECT status FROM scheduled_jobs WHERE name = ?', (a.job,)).fetchone()['status']}")


def cmd_schedule_disable(a):
    conn = open_db(a)
    scheduler.disable(conn, a.job)
    print(f"{a.job} disabled")


def cmd_test(a):
    root = pathlib.Path(__file__).resolve().parent.parent
    suite = unittest.defaultTestLoader.discover(str(root / "tests"), top_level_dir=str(root))
    res = unittest.TextTestRunner(verbosity=2 if a.verbose else 1).run(suite)
    print(f"tests run: {res.testsRun}, failures: {len(res.failures)}, errors: {len(res.errors)}, skipped: {len(res.skipped)}")
    raise SystemExit(EXIT_OK if res.wasSuccessful() else EXIT_ERR)


def cmd_health(a):
    conn = open_db(a)
    h = health.check(conn)
    if a.json:
        out(h)
    else:
        print(f"HEALTH: {h['overall']}  (environment {h['environment']}, schema {h['schema_version']}, integrity {h['integrity_check']})")
        for p in h["problems"]:
            print(f"  - {p}")
        b = h["backup"]
        print(f"  backup: {'none' if not b else str(b['age_hours']) + 'h old, verified=' + str(b['verified']) + ', offsite=' + str(b['offsite_ref'] or 'NO')}")
        print(f"  last success: {(h['last_success'] or {}).get('finished_at', 'never')}  last failure: "
              f"{(h['last_failure'] or {}).get('finished_at', 'never')}")
        print(f"  pending approvals {h['pending_approvals']}, overdue tasks {h['overdue_tasks']}, overdue follow-ups "
              f"{h['overdue_followups']}, needs-verification {h['needs_verification_actions']}, open findings {h['open_findings_by_severity']}")
        print(f"  disk free {h['disk_free_mib']} MiB; jobs: {', '.join(j['name'] + '=' + j['status'] for j in h['jobs']) or 'none'}")
        print(f"  {h['connector_authentication']}")
    raise SystemExit(2 if h["overall"] == "FAILING" else (1 if a.strict and h["overall"] != "OK" else 0))


def cmd_backup(a):
    conn = open_db(a)
    made = backup.create_backup(db.db_path(a.db), a.out, conn=conn, include_private=not a.no_private)
    ok, rep = backup.verify_backup(made["path"], conn=conn)
    out({"path": str(made["path"]), "zip_sha256": made["zip_sha256"], "files": made["files"], "verified": ok,
         "errors": rep["errors"], "next": "copy this zip to the private Drive folder, then: goat.py backup-record-offsite ZIP --ref <drive file id>"})
    raise SystemExit(EXIT_OK if ok else EXIT_ERR)


def cmd_verify_backup(a):
    conn = db.connect(db.db_path(a.db)) if db.db_path(a.db).exists() else None
    ok, rep = backup.verify_backup(a.zip, conn=conn)
    out(rep)
    raise SystemExit(EXIT_OK if ok else EXIT_ERR)


def cmd_restore(a):
    res = backup.restore(a.zip, target_db=a.target_db or db.db_path(a.db), root=a.root, force_environment=a.force_environment,
                         offsite_ref=a.offsite_ref)
    out(res)


def cmd_backup_offsite(a):
    conn = open_db(a)
    backup.record_offsite(conn, a.zip, a.ref)
    print(f"offsite copy recorded: {a.ref}")


def cmd_dashboard(a):
    path = db.db_path(a.db)
    dashboard.serve(path, a.host, a.port, a.allow_remote)


def cmd_report(a):
    conn = open_db(a)
    r = reports.build(conn)
    if a.html:
        pathlib.Path(a.html).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(a.html).write_text(reports.render_html(r), encoding="utf-8")
        print(f"wrote {a.html}")
    if a.json_out:
        pathlib.Path(a.json_out).write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
        print(f"wrote {a.json_out}")
    if not a.html and not a.json_out:
        print(reports.render_text(r))


def cmd_run_window(a):
    conn = open_db(a)
    try:
        res = scheduler.run_window(conn, a.window, trigger=a.trigger)
    except controller.LockHeld as e:
        print(f"BLOCKED: {e}")
        raise SystemExit(EXIT_LOCKED)
    out({"execution_id": res["execution_id"], "status": res["status"], "windows": res["windows"], "steps": res["steps"],
         "failed": res["failed"], "results": res["results"]})
    raise SystemExit(EXIT_OK if res["status"] in ("succeeded", "nothing_due") else EXIT_ERR)


def cmd_import(a):
    conn = open_db(a)
    res = importer.import_file(conn, a.file, dry_run=a.dry_run)
    out(res)


def cmd_permissions(a):
    conn = open_db(a)
    if a.perm_cmd == "seed-principal":
        out(authz.seed_principal(conn, principal_confirmed=a.principal_confirmed, path=a.file))
    elif a.perm_cmd == "revoke":
        authz.revoke(conn, a.id, a.reason, source="principal", principal_confirmed=a.principal_confirmed)
        print(f"revoked {a.id}")
    elif a.perm_cmd == "check":  # a pure decision: records nothing; exit 1 when not allowed
        res = authz.authorize(conn, a.action, a.recipient, _payload_hash(a, required=False), _cents(a.exposure) or 0,
                              attestations=_attest(a.attest))
        out(res)
        if not res["allowed"]:
            raise SystemExit(EXIT_ERR)
    else:
        for p in authz.list_permissions(conn, include_inactive=a.all):
            state = "REVOKED" if p["revoked_at"] else ("USED" if p["used_at"] else "active")
            print(f"{p['effect'].upper():<5} {p['granted_action']:<40} {p['key'] or p['id']}  max {fmt(p['max_exposure_cents'])}"
                  f"  expires {timeutil.la_str(p['expires_at']) if p['expires_at'] else 'never'}  [{state}]")


def cmd_record_evidence(a):
    conn = open_db(a)
    eid = evidence.record_evidence(conn, kind=a.kind, source=a.source, uri=a.uri, path=a.path, sha256=a.sha256,
                                   description=a.description, captured_at=a.captured_at, claim=a.claim,
                                   entity_type=a.entity_type, entity_id=a.entity_id, key=a.key)
    r = conn.execute("SELECT id, kind, status, validation_note, sha256 FROM evidence WHERE id = ?", (eid,)).fetchone()
    out(dict(r))


def cmd_evidence(a):
    conn = open_db(a)
    if a.ev_cmd == "validate":
        out(evidence.validate_all(conn))
    elif a.ev_cmd == "verify":
        evidence.mark_independently_verified(conn, a.id, a.by, a.note)
        print(f"{a.id} independently verified by {a.by}")
    else:
        for r in conn.execute("SELECT * FROM evidence ORDER BY created_at DESC LIMIT ?", (a.limit,)):
            print(f"{r['id']} {r['kind']:<24} {r['status']:<22} {r['uri'] or r['path']}")


def cmd_record_communication(a):
    conn = open_db(a)
    f = {"opportunity_id": records.find_id(conn, "opportunities", a.opportunity), "direction": a.direction, "channel": a.channel,
         "counterparty": a.counterparty, "subject": a.subject, "status": a.status, "occurred_at": timeutil.iso(a.occurred_at),
         "evidence_id": a.evidence_id}
    cid, action = records.save_communication(conn, a.key, f)
    print(f"communication {a.key} {action}")


def cmd_record_ledger(a):
    conn = open_db(a)
    lid = ledger.record_entry(conn, kind=a.kind, amount=a.amount, currency=a.currency, occurred_at=a.occurred_at,
                              settlement_status=a.status, counterparty=a.counterparty, description=a.description,
                              evidence_id=a.evidence_id, external_ref=a.external_ref, basis=a.basis, recurring=a.recurring,
                              agreement_id=a.agreement, opportunity_id=records.find_id(conn, "opportunities", a.opportunity),
                              key=a.key)
    print(f"ledger entry {lid} recorded ({a.kind} {a.amount} {a.currency}, {a.status})")


def cmd_ledger(a):
    conn = open_db(a)
    if a.led_cmd == "settle":
        ledger.settle(conn, a.id, evidence_id=a.evidence_id, settled_at=a.settled_at)
    elif a.led_cmd == "fail":
        ledger.fail(conn, a.id)
    elif a.led_cmd == "reverse":
        print(f"reversal {ledger.reverse(conn, a.id, a.reason, a.evidence_id)} posted")
        return
    elif a.led_cmd == "attach-evidence":
        ledger.attach_evidence(conn, a.id, a.evidence_id)
    else:
        for r in conn.execute("SELECT * FROM ledger_entries WHERE is_test = 0 ORDER BY occurred_at"):
            print(f"{r['id']} {timeutil.la_str(r['occurred_at'])} {r['kind']:<24} {fmt(r['amount_cents'], r['currency']):>14} "
                  f"{r['settlement_status']:<9} {r['counterparty'] or '-'} ev={r['evidence_id'] or '-'}")
        return
    print(f"{a.led_cmd}: {a.id}")


def cmd_invoice(a):
    conn = open_db(a)
    iid = ledger.issue_invoice(conn, invoice_number=a.number, counterparty=a.counterparty, amount=a.amount, currency=a.currency,
                               issued_at=a.issued_at, due_at=a.due, evidence_id=a.evidence_id,
                               opportunity_id=records.find_id(conn, "opportunities", a.opportunity),
                               agreement_id=records.find_id(conn, "agreements", a.agreement))
    print(f"invoice {a.number} issued ({iid}); it is a RECEIVABLE, not cash")


def cmd_payment(a):
    conn = open_db(a)
    if a.pay_cmd == "settle":
        ledger.settle_payment(conn, a.id, evidence_id=a.evidence_id, settled_at=a.settled_at)
        print(f"payment {a.id} settled")
        return
    pid = ledger.record_payment(conn, amount=a.amount, currency=a.currency, received_at=a.received_at, settlement_status=a.status,
                                kind=a.kind, invoice_id=a.invoice, external_ref=a.external_ref, payer=a.payer, method=a.method,
                                evidence_id=a.evidence_id, opportunity_id=records.find_id(conn, "opportunities", a.opportunity))
    print(f"payment {pid} recorded ({a.status})")


def cmd_expense(a):
    conn = open_db(a)
    eid = ledger.record_expense(conn, amount=a.amount, currency=a.currency, incurred_at=a.incurred_at, vendor=a.vendor,
                                category=a.category, evidence_id=a.evidence_id, recurring=a.recurring,
                                acquisition_cost=a.acquisition_cost, external_ref=a.external_ref,
                                opportunity_id=records.find_id(conn, "opportunities", a.opportunity))
    print(f"expense {eid} recorded")


def cmd_agreement(a):
    conn = open_db(a)
    aid = ledger.record_agreement(conn, key=a.key, counterparty=a.counterparty, kind=a.kind, status=a.status,
                                  executed_at=a.executed_at, value=a.value, ceiling=a.ceiling, recurrence=a.recurrence,
                                  recurrence_amount=a.recurrence_amount, start_date=a.start_date, end_date=a.end_date,
                                  evidence_id=a.evidence_id, opportunity_id=records.find_id(conn, "opportunities", a.opportunity))
    print(f"agreement {a.key} saved ({aid}); contract values and ceilings are never cash")


def cmd_task(a):
    conn = open_db(a)
    if a.task_cmd == "add":
        tid, action = records.add_task(conn, action=a.action, completion_conditions=a.completion, kind=a.kind, priority=a.priority,
                                       due_at=a.due, opportunity_id=records.find_id(conn, "opportunities", a.opportunity),
                                       requires_authorization=a.requires_authorization, personal_minutes=a.minutes,
                                       expected_impact_cents=_cents(a.impact), payment_trigger=a.payment_trigger,
                                       max_retries=a.max_retries, key=a.key)
        print(f"task {tid} {action}")
    elif a.task_cmd == "complete":
        records.complete_task(conn, a.ref, a.evidence_id)
        print(f"task {a.ref} completed")
    elif a.task_cmd == "fail":
        print(f"task {a.ref} -> {records.fail_task(conn, a.ref, a.reason)}")
    else:
        for t in conn.execute("SELECT * FROM tasks WHERE status NOT IN ('completed','cancelled') ORDER BY due_at IS NULL, due_at"):
            print(f"{t['key']}  [{t['kind']}/{t['status']}] p{t['priority']} {t['action']}  due {timeutil.la_str(t['due_at'])}"
                  f"  retries {t['retry_count']}/{t['max_retries']}")


def cmd_action(a):
    conn = open_db(a)
    if a.act_cmd == "begin":
        res = controller.begin_external(conn, a.action, a.recipient, _payload_hash(a), a.key, _cents(a.exposure) or 0,
                                        attestations=_attest(a.attest))
        out(res)
        if res["state"] == "IN_FLIGHT":
            print("AUTHORIZED: transmit now, then run `goat.py action confirm` (or `not-sent` / `unknown`).")
        else:
            print("DO NOT TRANSMIT.")
            raise SystemExit(EXIT_ERR)
    elif a.act_cmd == "confirm":
        if not a.evidence_id:
            raise db.GoatError("confirm requires --evidence-id (record the sent message/submission first)")
        out(controller.complete_external(conn, a.key, ok=True, evidence_id=a.evidence_id))
    elif a.act_cmd == "not-sent":
        out(controller.complete_external(conn, a.key, ok=False, not_sent=True, note=a.reason))
    elif a.act_cmd == "unknown":
        out(controller.complete_external(conn, a.key, ok=False, note=a.reason))
    elif a.act_cmd == "resolve":
        controller.resolve_needs_verification(conn, a.key, a.outcome, note=a.note, evidence_id=a.evidence_id)
        print(f"{a.key} resolved as {a.outcome}")
    else:
        for x in conn.execute("SELECT * FROM external_actions ORDER BY created_at DESC LIMIT 50"):
            print(f"{x['idempotency_key']}  {x['state']:<18} {x['action_type']} -> {x['recipient'] or '-'}"
                  f"{'  (' + x['denial_reason'] + ')' if x['denial_reason'] else ''}")


def cmd_credential(a):
    conn = open_db(a)
    with db.tx(conn):
        conn.execute("INSERT INTO credential_status(name, description, expires_at, last_checked_at, status, note, updated_at) "
                     "VALUES (?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET description = COALESCE(excluded.description, description), "
                     "expires_at = COALESCE(excluded.expires_at, expires_at), last_checked_at = excluded.last_checked_at, "
                     "status = excluded.status, note = COALESCE(excluded.note, note), updated_at = excluded.updated_at",
                     (a.name, a.description, timeutil.iso(a.expires), timeutil.now_iso(), a.status, a.note, timeutil.now_iso()))
    print(f"credential metadata for {a.name} saved (no secret values are ever stored)")


def cmd_own_account(a):
    conn = open_db(a)
    cur = json.loads(db.get_meta(conn, "own_accounts", "[]"))
    if a.name not in cur:
        cur.append(a.name)
    with db.tx(conn):
        db.set_meta(conn, "own_accounts", json.dumps(cur))
    print(f"own-account registry: {len(cur)} name(s); revenue from these is flagged as a possible internal transfer")


# ------------------------------------------------------------------ parser

def build_parser():
    p = argparse.ArgumentParser(prog="goat.py", description="GOAT REVENUE_HQ engine (stdlib only)")
    p.add_argument("--db", help="database path (default: $GOAT_DB or database/revenue_hq.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_, aliases=()):
        sp = sub.add_parser(name, help=help_, aliases=list(aliases))
        sp.set_defaults(fn=fn)
        return sp

    sp = add("migrate", cmd_migrate, "create/upgrade the database (idempotent)")
    sp.add_argument("--environment", choices=db.ENVIRONMENTS, default="production")
    sp = add("status", cmd_status, "full status report")
    sp.add_argument("--json", action="store_true")
    add("next", cmd_next, "highest-priority action with explanation")
    sp = add("queue", cmd_queue, "ranked action queue")
    sp.add_argument("--limit", type=int, default=25)
    sp.add_argument("--explain", action="store_true")
    add("overdue", cmd_overdue, "overdue tasks, follow-ups, next actions, deadlines")
    sp = add("opportunities", cmd_opportunities, "list opportunities / update-stage", aliases=("opportunity",))
    sp.add_argument("--all", action="store_true")
    osub = sp.add_subparsers(dest="opp_cmd")
    u = osub.add_parser("update-stage")
    u.add_argument("ref")
    u.add_argument("stage", type=int)
    u.add_argument("--reason", required=True)
    u.add_argument("--status")
    u.add_argument("--evidence-id")
    u.add_argument("--next-action")
    u.add_argument("--next-action-due")
    sp = add("approvals", cmd_approvals, "approval queue / decide")
    sp.add_argument("--status", default="pending")
    asub = sp.add_subparsers(dest="apr_cmd")
    asub.add_parser("list")
    d = asub.add_parser("decide")
    d.add_argument("ref")
    d.add_argument("--decision", required=True, choices=("approved", "rejected", "modified"))
    d.add_argument("--principal-confirmed", action="store_true")
    d.add_argument("--note")
    d.add_argument("--expires")
    sp = add("followups", cmd_followups, "pending follow-ups / done")
    fsub = sp.add_subparsers(dest="fu_cmd")
    fsub.add_parser("list")
    d = fsub.add_parser("done")
    d.add_argument("ref")
    d.add_argument("--evidence-id")
    add("deadlines", cmd_deadlines, "deadlines in the next 14 days")
    add("revenue", cmd_revenue, "verified collected cash and other ledger categories")
    add("expenses", cmd_expenses, "expenses")
    add("receivables", cmd_receivables, "open invoices (not cash)")
    sp = add("targets", cmd_targets, "Article 3 targets: progress / seed / review")
    tsub = sp.add_subparsers(dest="tgt_cmd")
    tsub.add_parser("list")
    tsub.add_parser("seed")
    r = tsub.add_parser("review")
    r.add_argument("key")
    r.add_argument("--cause", required=True)
    r.add_argument("--action", required=True)
    r.add_argument("--forecast", required=True)
    add("experiments", cmd_experiments, "experiments + channel analytics")
    sp = add("audit", cmd_audit, "audit findings / run / resolve")
    sp.add_argument("--status", default="open", choices=("open", "corrected", "accepted", "dismissed", "all"))
    ausub = sp.add_subparsers(dest="audit_cmd")
    ausub.add_parser("list")
    ausub.add_parser("run")
    r = ausub.add_parser("resolve")
    r.add_argument("id")
    r.add_argument("--status", required=True, choices=findings.RESOLUTIONS)
    r.add_argument("--note", required=True)
    r.add_argument("--evidence-id")
    add("reconcile", cmd_reconcile, "reconcile ledger; mismatches become audit findings")
    sp = add("checkpoint", cmd_checkpoint, "save a session checkpoint")
    sp.add_argument("--note")
    sp.add_argument("--state-file")
    add("resume", cmd_resume, "resume interrupted run + show last checkpoint and next actions")
    add("schedule-status", cmd_schedule_status, "scheduled windows and derived status")
    sp = add("schedule-register", cmd_schedule_register, "record the external schedule id that invokes a window")
    sp.add_argument("job")
    sp.add_argument("--ref", required=True)
    sp.add_argument("--since")
    sp = add("schedule-disable", cmd_schedule_disable, "disable a window job")
    sp.add_argument("job")
    sp = add("test", cmd_test, "run the test suite (temporary test databases only)")
    sp.add_argument("--verbose", "-v", action="store_true")
    sp = add("health", cmd_health, "system health")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--strict", action="store_true", help="exit 1 when DEGRADED")
    sp = add("backup", cmd_backup, "backup + verify")
    sp.add_argument("--out")
    sp.add_argument("--no-private", action="store_true")
    sp = add("verify-backup", cmd_verify_backup, "verify a backup zip")
    sp.add_argument("zip")
    sp = add("restore", cmd_restore, "verify then restore a backup (current db kept as .pre_restore)")
    sp.add_argument("zip")
    sp.add_argument("--target-db")
    sp.add_argument("--root", help="where private/ and evidence/files/ are restored (default REVENUE_HQ)")
    sp.add_argument("--offsite-ref", help="e.g. the Drive file id the zip was downloaded from")
    sp.add_argument("--force-environment", action="store_true")
    sp = add("backup-record-offsite", cmd_backup_offsite, "record that a backup zip was copied off this machine")
    sp.add_argument("zip")
    sp.add_argument("--ref", required=True)
    sp = add("dashboard", cmd_dashboard, "local read-only dashboard")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--allow-remote", action="store_true")
    sp = add("report", cmd_report, "status report (text, --html, --json)")
    sp.add_argument("--html")
    sp.add_argument("--json", dest="json_out")
    sp = add("run-window", cmd_run_window, "run a cadence window (06 08 10 12 14 16 18 22 or auto)")
    sp.add_argument("window")
    sp.add_argument("--trigger", default="manual", choices=("manual", "scheduled", "session"))
    sp = add("import-json", cmd_import, "idempotent JSON import (no permissions)")
    sp.add_argument("file")
    sp.add_argument("--dry-run", action="store_true")
    sp = add("permissions", cmd_permissions, "list / seed-principal / revoke / check")
    sp.add_argument("--all", action="store_true")
    psub = sp.add_subparsers(dest="perm_cmd")
    psub.add_parser("list")
    s = psub.add_parser("seed-principal")
    s.add_argument("--principal-confirmed", action="store_true")
    s.add_argument("--file")
    s = psub.add_parser("revoke")
    s.add_argument("id")
    s.add_argument("--reason", required=True)
    s.add_argument("--principal-confirmed", action="store_true")
    s = psub.add_parser("check")
    s.add_argument("--action", required=True)
    s.add_argument("--recipient")
    s.add_argument("--payload-hash")
    s.add_argument("--materials")
    s.add_argument("--exposure")
    s.add_argument("--attest", help="comma-separated condition ids the caller attests to")
    sp = add("record-evidence", cmd_record_evidence, "record evidence (file path or authoritative URI)")
    sp.add_argument("--kind", required=True)
    sp.add_argument("--source", required=True)
    sp.add_argument("--uri")
    sp.add_argument("--path")
    sp.add_argument("--sha256")
    sp.add_argument("--claim")
    sp.add_argument("--description")
    sp.add_argument("--captured-at")
    sp.add_argument("--entity-type")
    sp.add_argument("--entity-id")
    sp.add_argument("--key")
    sp = add("evidence", cmd_evidence, "list / validate / verify (independent)")
    sp.add_argument("--limit", type=int, default=50)
    esub = sp.add_subparsers(dest="ev_cmd")
    esub.add_parser("list")
    esub.add_parser("validate")
    v = esub.add_parser("verify")
    v.add_argument("id")
    v.add_argument("--by", required=True)
    v.add_argument("--note", required=True)
    sp = add("record-communication", cmd_record_communication, "record a communication (sent/received need evidence)")
    sp.add_argument("--key", required=True)
    sp.add_argument("--direction", required=True, choices=("inbound", "outbound"))
    sp.add_argument("--status", required=True, choices=("draft", "approval_required", "authorized", "sent", "received", "failed", "cancelled"))
    sp.add_argument("--channel", default="email")
    sp.add_argument("--counterparty")
    sp.add_argument("--subject")
    sp.add_argument("--opportunity")
    sp.add_argument("--evidence-id")
    sp.add_argument("--occurred-at")
    sp = add("record-ledger", cmd_record_ledger, "record a ledger entry")
    sp.add_argument("--kind", required=True, choices=ledger.KINDS)
    sp.add_argument("--amount", required=True, help="decimal string, e.g. 125.00")
    sp.add_argument("--currency", default="USD")
    sp.add_argument("--occurred-at")
    sp.add_argument("--status", default="pending", choices=("pending", "settled", "failed"))
    sp.add_argument("--counterparty")
    sp.add_argument("--description")
    sp.add_argument("--external-ref")
    sp.add_argument("--evidence-id")
    sp.add_argument("--basis", default="OBSERVED", choices=ledger.BASES)
    sp.add_argument("--recurring", action="store_true")
    sp.add_argument("--agreement")
    sp.add_argument("--opportunity")
    sp.add_argument("--key")
    sp = add("ledger", cmd_ledger, "list / settle / fail / reverse / attach-evidence")
    lsub = sp.add_subparsers(dest="led_cmd")
    lsub.add_parser("list")
    for name in ("settle", "fail", "reverse", "attach-evidence"):
        s = lsub.add_parser(name)
        s.add_argument("id")
        s.add_argument("--evidence-id", required=name == "attach-evidence")
        s.add_argument("--settled-at")
        s.add_argument("--reason", required=name == "reverse")
    sp = add("invoice", cmd_invoice, "issue an invoice (receivable, not cash)")
    sp.add_argument("--number", required=True)
    sp.add_argument("--counterparty", required=True)
    sp.add_argument("--amount", required=True)
    sp.add_argument("--currency", default="USD")
    sp.add_argument("--issued-at")
    sp.add_argument("--due")
    sp.add_argument("--evidence-id")
    sp.add_argument("--opportunity")
    sp.add_argument("--agreement")
    sp = add("payment", cmd_payment, "record / settle a payment")
    pysub = sp.add_subparsers(dest="pay_cmd", required=True)
    s = pysub.add_parser("record")
    s.add_argument("--amount", required=True)
    s.add_argument("--currency", default="USD")
    s.add_argument("--received-at")
    s.add_argument("--status", default="pending", choices=("pending", "settled", "failed"))
    s.add_argument("--kind", default="gross_business_revenue",
                   choices=("gross_business_revenue", "employment_compensation", "customer_deposit", "refund_reimbursement"))
    s.add_argument("--invoice")
    s.add_argument("--external-ref")
    s.add_argument("--payer")
    s.add_argument("--method")
    s.add_argument("--evidence-id")
    s.add_argument("--opportunity")
    s = pysub.add_parser("settle")
    s.add_argument("id")
    s.add_argument("--evidence-id", required=True)
    s.add_argument("--settled-at")
    sp = add("expense", cmd_expense, "record an expense")
    sp.add_argument("--amount", required=True)
    sp.add_argument("--currency", default="USD")
    sp.add_argument("--incurred-at")
    sp.add_argument("--vendor")
    sp.add_argument("--category")
    sp.add_argument("--evidence-id")
    sp.add_argument("--recurring", action="store_true")
    sp.add_argument("--acquisition-cost", action="store_true")
    sp.add_argument("--external-ref")
    sp.add_argument("--opportunity")
    sp = add("agreement", cmd_agreement, "record an agreement (executed requires evidence)")
    sp.add_argument("--key", required=True)
    sp.add_argument("--counterparty", required=True)
    sp.add_argument("--kind", required=True, choices=("employment_offer", "contract", "purchase_order", "teaming", "nda",
                                                      "subcontract", "consulting", "other"))
    sp.add_argument("--status", default="draft", choices=("draft", "sent", "executed", "terminated", "expired"))
    sp.add_argument("--executed-at")
    sp.add_argument("--value")
    sp.add_argument("--ceiling")
    sp.add_argument("--recurrence", default="none", choices=("none", "monthly", "quarterly", "annual"))
    sp.add_argument("--recurrence-amount")
    sp.add_argument("--start-date")
    sp.add_argument("--end-date")
    sp.add_argument("--evidence-id")
    sp.add_argument("--opportunity")
    sp = add("task", cmd_task, "list / add / complete / fail")
    tksub = sp.add_subparsers(dest="task_cmd")
    tksub.add_parser("list")
    s = tksub.add_parser("add")
    s.add_argument("--action", required=True)
    s.add_argument("--completion", required=True, help="explicit completion conditions")
    s.add_argument("--kind", default="immediate", choices=records.TASK_KINDS)
    s.add_argument("--priority", type=int, default=50)
    s.add_argument("--due")
    s.add_argument("--opportunity")
    s.add_argument("--requires-authorization")
    s.add_argument("--minutes", type=int)
    s.add_argument("--impact")
    s.add_argument("--payment-trigger", action="store_true")
    s.add_argument("--max-retries", type=int, default=3)
    s.add_argument("--key")
    s = tksub.add_parser("complete")
    s.add_argument("ref")
    s.add_argument("--evidence-id", required=True)
    s = tksub.add_parser("fail")
    s.add_argument("ref")
    s.add_argument("--reason", required=True)
    sp = add("action", cmd_action, "external-action gateway for session-performed actions")
    acsub = sp.add_subparsers(dest="act_cmd")
    acsub.add_parser("list")
    s = acsub.add_parser("begin")
    s.add_argument("--key", required=True, help="idempotency key")
    s.add_argument("--action", required=True)
    s.add_argument("--recipient")
    s.add_argument("--payload-hash")
    s.add_argument("--materials")
    s.add_argument("--exposure")
    s.add_argument("--attest")
    s = acsub.add_parser("confirm")
    s.add_argument("key")
    s.add_argument("--evidence-id")
    for name in ("not-sent", "unknown"):
        s = acsub.add_parser(name)
        s.add_argument("key")
        s.add_argument("--reason", required=True)
    s = acsub.add_parser("resolve")
    s.add_argument("key")
    s.add_argument("--outcome", required=True, choices=("CONFIRMED", "FAILED"))
    s.add_argument("--note", required=True)
    s.add_argument("--evidence-id")
    sp = add("credential", cmd_credential, "record credential METADATA (expiry/status; never secrets)")
    sp.add_argument("name")
    sp.add_argument("--expires")
    sp.add_argument("--status", default="UNKNOWN", choices=("OK", "EXPIRING", "EXPIRED", "FAILED", "UNKNOWN"))
    sp.add_argument("--note")
    sp.add_argument("--description")
    sp = add("own-account", cmd_own_account, "register a principal-owned account name (transfer detection)")
    sp.add_argument("name")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.fn(args)
    except controller.LockHeld as e:
        print(f"BLOCKED: {e}", file=sys.stderr)
        return EXIT_LOCKED
    except importer.ImportFailed as e:
        print(f"IMPORT REJECTED: {e}", file=sys.stderr)
        return EXIT_ERR
    except (db.GoatError, money.MoneyError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_ERR
    except sqlite3.IntegrityError as e:
        print(f"REFUSED by database constraint: {e}", file=sys.stderr)
        return EXIT_ERR
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else EXIT_ERR
    return EXIT_OK
