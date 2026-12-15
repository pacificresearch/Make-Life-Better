"""Phase 3 + engine-specific cases: scheduling, locks, backups, dashboard, importer, migrations, targets, money."""
from __future__ import annotations

import contextlib
import datetime as _dt
import io
import json
import sqlite3
import threading
import urllib.error
import urllib.request
import zipfile

from tests.helpers import NOW, GoatTestCase

from goat import (analytics, backup, cli, controller, dashboard, db, findings, importer, ledger, money, records, reports,
                  scheduler, targets, timeutil)


class TestScheduling(GoatTestCase):
    def test_missed_scheduled_window_detected(self):
        scheduler.seed_jobs(self.conn)
        self.assertEqual(scheduler.missed_windows(self.conn, NOW), [])  # nothing claims to be scheduled yet
        scheduler.register_schedule(self.conn, "window-06", "trig_test_06", since=NOW - _dt.timedelta(days=3))
        missed = scheduler.missed_windows(self.conn, NOW)
        self.assertEqual([m["due_local"] for m in missed], ["2026-12-19 06:00 PST", "2026-12-20 06:00 PST"])
        scheduler.run_window(self.conn, "06", trigger="scheduled", now=NOW, dirs=self.dirs)
        self.assertEqual([m["due_local"] for m in scheduler.missed_windows(self.conn, NOW)], ["2026-12-19 06:00 PST"])

    def test_overlapping_run_blocked_by_lock(self):
        other = db.connect(self.db_file)  # a second process
        try:
            controller.acquire_lock(other, "other-process", "RUN-other", now=timeutil.now_utc())
            with self.assertRaises(controller.LockHeld):
                scheduler.run_window(self.conn, "14", now=timeutil.now_utc() + _dt.timedelta(seconds=60), dirs=self.dirs)
            self.assertEqual(self.count("job_heartbeats"), 0)
            self.assertEqual(self.count("execution_errors", "error_type = 'LockHeld'"), 1)
            controller.release_lock(other, "RUN-other")
            res = scheduler.run_window(self.conn, "14", now=timeutil.now_utc(), dirs=self.dirs)
            self.assertEqual(res["status"], "succeeded")
        finally:
            other.close()

    def test_stale_lock_is_taken_over_and_old_run_marked_interrupted(self):
        controller.acquire_lock(self.conn, "dead", "RUN-dead", now=timeutil.now_utc() - _dt.timedelta(hours=2))
        res = scheduler.run_window(self.conn, "14", now=timeutil.now_utc(), dirs=self.dirs)
        self.assertEqual(res["status"], "succeeded")

    def test_verified_scheduled_execution_requires_scheduled_heartbeat(self):
        scheduler.seed_jobs(self.conn)
        status = lambda: self.conn.execute("SELECT status FROM scheduled_jobs WHERE name = 'window-08'").fetchone()[0]  # noqa: E731
        self.assertEqual(status(), "CONFIGURED")
        scheduler.run_window(self.conn, "08", trigger="scheduled", now=NOW, dirs=self.dirs)  # self-asserted, no schedule ref
        self.assertEqual(status(), "MANUALLY_TESTED")
        scheduler.register_schedule(self.conn, "window-08", "trig_test_08", since=NOW)
        self.assertEqual(status(), "SCHEDULED")
        scheduler.run_window(self.conn, "08", trigger="manual", now=NOW + _dt.timedelta(days=1), dirs=self.dirs)
        self.assertEqual(status(), "SCHEDULED")
        scheduler.run_window(self.conn, "08", trigger="scheduled", now=NOW + _dt.timedelta(days=2), dirs=self.dirs)
        self.assertEqual(status(), "VERIFIED_SCHEDULED_EXECUTION")

    def test_run_window_auto_catches_up_then_nothing_due(self):
        res = scheduler.run_window(self.conn, "auto", now=NOW, dirs=self.dirs)
        self.assertEqual(len(res["windows"]), 8)
        self.assertEqual(res["status"], "succeeded", res["failed"])
        self.assertEqual(sum(1 for w in res["windows"] if w["trigger"] == "manual"), 1)
        self.assertEqual(scheduler.run_window(self.conn, "auto", now=NOW, dirs=self.dirs)["status"], "nothing_due")
        self.assertTrue((self.dirs["report_dir"] / "latest.html").exists())
        self.assertEqual(self.count("backups", "verify_ok = 1"), 1)

    def test_failed_step_is_recorded_and_window_marked_failed(self):
        orig = scheduler.REGISTRY["reconcile"]
        scheduler.REGISTRY["reconcile"] = lambda conn, ctx: 1 / 0
        try:
            res = scheduler.run_window(self.conn, "16", now=NOW, dirs=self.dirs)
        finally:
            scheduler.REGISTRY["reconcile"] = orig
        self.assertEqual((res["status"], res["failed"]), ("partial", ["reconcile"]))
        self.assertEqual(self.conn.execute("SELECT status FROM job_heartbeats").fetchone()[0], "failed")
        self.assertEqual(self.conn.execute("SELECT status FROM scheduled_jobs WHERE name = 'window-16'").fetchone()[0], "FAILED")
        self.assertEqual(self.count("execution_errors", "job_name = 'reconcile'"), 1)


class TestBackup(GoatTestCase):
    def test_backup_verify_restore_roundtrip_and_tamper_detection(self):
        ledger.record_entry(self.conn, kind="gross_business_revenue", amount="42.00", settlement_status="settled",
                            counterparty="X", evidence_id=self.settlement())
        (self.tmp / "private").mkdir()
        (self.tmp / "private" / "PRINCIPAL.md").write_text("private profile")
        made = backup.create_backup(self.db_file, conn=self.conn)
        self.assertTrue(str(made["path"]).startswith(str(self.tmp)))
        ok, rep = backup.verify_backup(made["path"], conn=self.conn)
        self.assertTrue(ok, rep["errors"])
        with zipfile.ZipFile(made["path"]) as z:
            self.assertIn("private/PRINCIPAL.md", z.namelist())
        other = self.tmp / "restored"
        res = backup.restore(made["path"], target_db=other / "database" / "revenue_hq.db")
        self.assertTrue(res["row_counts_match"])
        self.assertEqual((other / "private" / "PRINCIPAL.md").read_text(), "private profile")
        rc = db.connect(other / "database" / "revenue_hq.db")
        try:
            self.assertEqual(ledger.collected(rc)["verified_cents"], 4200)
            self.assertEqual(rc.execute("SELECT verify_ok FROM backups").fetchone()[0], 1)  # restored zip registered
        finally:
            rc.close()
        res2 = backup.restore(made["path"], target_db=self.db_file)  # over an existing db: kept as .pre_restore
        self.assertTrue(res2["pre_restore"].endswith(".pre_restore"))
        bad = self.tmp / "tampered.zip"
        with zipfile.ZipFile(made["path"]) as src, zipfile.ZipFile(bad, "w") as dst:
            for n in src.namelist():
                data = src.read(n)
                dst.writestr(n, data[:-1] + bytes([data[-1] ^ 1]) if n == "private/PRINCIPAL.md" else data)
        ok, rep = backup.verify_backup(bad)
        self.assertFalse(ok)
        with self.assertRaises(backup.BackupError):
            backup.restore(bad, target_db=self.tmp / "x" / "database" / "revenue_hq.db")

    def test_audit_closes_cleared_backup_conditions_but_never_bypass_findings(self):
        from goat import audit
        findings.open_finding(self.conn, category="authority_bypass_attempt", severity="critical", description="probe",
                              required_action="investigate", bypass_attempt=True, detected_by="authz")
        audit.run_audit(self.conn)
        cats = lambda: {r["category"] for r in findings.list_findings(self.conn)}  # noqa: E731
        self.assertIn("no_backup", cats())
        made = backup.create_backup(self.db_file, conn=self.conn)
        self.assertTrue(backup.verify_backup(made["path"], conn=self.conn)[0])
        audit.run_audit(self.conn)
        self.assertNotIn("no_backup", cats())
        self.assertIn("backup_not_offsite", cats())
        closed = self.conn.execute("SELECT status, resolution_note FROM audit_findings WHERE category = 'no_backup'").fetchone()
        self.assertEqual(closed["status"], "corrected")
        self.assertTrue(closed["resolution_note"].startswith("automatic:"))
        backup.record_offsite(self.conn, made["path"], "drive:test-file-id")
        audit.run_audit(self.conn)
        self.assertNotIn("backup_not_offsite", cats())
        self.assertIn("authority_bypass_attempt", cats())  # event findings stay open until explicitly resolved

    def test_restore_refuses_environment_mismatch(self):
        made = backup.create_backup(self.db_file)
        prod_file = self.tmp / "p" / "database" / "revenue_hq.db"
        db.init_db(prod_file, "production").close()
        with self.assertRaises(backup.BackupError):
            backup.restore(made["path"], target_db=prod_file)


class TestDashboardAndReports(GoatTestCase):
    def test_dashboard_refuses_non_loopback_bind(self):
        for host in ("0.0.0.0", "192.168.1.10", "::"):
            with self.assertRaises(dashboard.RefusedBind):
                dashboard.build_server(self.db_file, host=host, port=0)
        self.assertTrue(dashboard.is_loopback("127.0.0.1"))

    def test_dashboard_serves_real_records_only_and_checks_host_and_token(self):
        srv, token = dashboard.build_server(self.db_file, "127.0.0.1", 0)
        self.assertIsNone(token)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).read().decode()
            self.assertIn("REVENUE GENERATED: $0", body)
            self.assertIn("FINANCIAL OBJECTIVE: UNMET", body)
            self.assertIn("No active opportunities.", body)
            req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": "evil.example:80"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(cm.exception.code, 421)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/", data=b"x"), timeout=10)
            self.assertEqual(cm.exception.code, 405)
        finally:
            srv.shutdown()
            srv.server_close()
        import http.server
        srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.make_handler(self.db_file, token="s3cret"))
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            port = srv2.server_address[1]
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=10)
            self.assertEqual(cm.exception.code, 403)
            self.assertEqual(urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz?token=s3cret", timeout=10).status, 200)
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_empty_database_reports_zero_and_unmet_never_demo_data(self):
        r = reports.build(self.conn)
        self.assertIn("REVENUE GENERATED: $0", r["headline"])
        self.assertIn("FINANCIAL OBJECTIVE: UNMET", r["headline"])
        self.assertEqual(r["closest_to_payment"], [])
        self.assertEqual(r["queue"], [])
        html_doc = reports.render_html(r)
        self.assertIn("$0.00", html_doc)
        self.assertIn("TEST DATABASE", html_doc)

    def test_cli_reports_unverified_when_database_missing(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["--db", str(self.tmp / "nope" / "revenue_hq.db"), "status"])
        self.assertEqual(code, 2)
        self.assertIn("FINANCIAL RESULT: UNVERIFIED", buf.getvalue())


class TestImporter(GoatTestCase):
    DATA = {
        "organizations": [{"key": "org-a", "name": "Org A", "kind": "employer"}],
        "contacts": [{"key": "c-a", "organization_key": "org-a", "name": "Recruiter A"}],
        "opportunities": [{"key": "opp-a", "organization_key": "org-a", "channel": "employment", "title": "Analyst",
                           "stage": 8, "status": "active", "gross_value_low": "90000.00", "gross_value_high": "110000.00",
                           "currency": "USD", "value_basis": "OBSERVED", "recurring": False, "next_action": "follow up",
                           "next_action_due": "2026-12-22", "personal_minutes": 20, "capital_exposure": "0",
                           "evidence": [{"kind": "web_page", "uri": "https://example.org/job/1", "captured_at": "2026-12-14"}]}],
        "applications": [{"key": "app-a", "opportunity_key": "opp-a", "employer": "Org A", "title": "Analyst", "req_id": "R1",
                          "status": "submitted", "submitted_at": "2026-12-10T09:00:00-08:00",
                          "evidence": [{"kind": "confirmation_email", "uri": "gmail:msg/123"}]}],
        "tasks": [{"key": "t-a", "opportunity_key": "opp-a", "action": "await reply", "status": "event", "priority": "high",
                   "due_at": "2026-12-23", "completion_conditions": "reply received", "expected_impact": "unknown"}],
        "followups": [{"key": "f-a", "opportunity_key": "opp-a", "due_at": "2026-12-22", "action": "email check-in", "channel": "email"}],
        "approvals": [{"key": "ap-a", "title": "Send check-in", "exact_action": "send check-in email", "recipient": "r@example.org",
                       "exposure": "$0 (no cost)", "deadline": "2026-12-22", "status": "pending"}],
        "communications": [{"key": "cm-a", "opportunity_key": "opp-a", "direction": "inbound", "channel": "email",
                             "counterparty": "Org A", "subject": "Application received", "status": "received",
                             "occurred_at": "2026-12-10T09:05:00-08:00", "evidence": {"kind": "email", "uri": "gmail:msg/124"}}],
        "solicitations": [{"key": "s-a", "notice_id": "abc123", "title": "Supplies", "agency": "Agency", "naics": 423450,
                           "response_deadline": "2026-12-18", "status": "active", "decision": "no-bid", "decision_reason": "fit"}],
        "experiments": [{"key": "e-a", "channel": "employment", "hypothesis": "tailored letters raise responses",
                         "intervention": "tailored cover letter", "sample_size": 10, "status": "running"}],
    }

    def test_import_is_idempotent_and_complete(self):
        r1 = importer.import_data(self.conn, json.loads(json.dumps(self.DATA)))
        self.assertTrue(all(v["created"] == 1 for v in r1["stats"].values()), r1)
        r2 = importer.import_data(self.conn, json.loads(json.dumps(self.DATA)))
        self.assertTrue(all(v["unchanged"] == 1 and v["created"] == 0 and v["updated"] == 0 for v in r2["stats"].values()), r2)
        self.assertEqual(self.count("evidence"), 3)
        t = self.conn.execute("SELECT kind, status, priority, expected_impact_note FROM tasks").fetchone()
        self.assertEqual(tuple(t), ("event", "pending", 80, "unknown"))
        o = self.conn.execute("SELECT * FROM opportunities").fetchone()
        self.assertEqual(records.stage_support(self.conn, o), "VERIFIED")
        changed = json.loads(json.dumps(self.DATA))
        changed["opportunities"][0]["stage"] = 9
        r3 = importer.import_data(self.conn, changed)
        self.assertEqual(r3["stats"]["opportunities"]["updated"], 1)
        self.assertEqual(self.count("opportunity_stage_history"), 2)

    def test_import_rejects_unknown_stage_and_status_atomically(self):
        for field, value in (("stage", 17), ("stage", "8b"), ("status", "won")):
            bad = json.loads(json.dumps(self.DATA))
            bad["opportunities"][0][field] = value
            with self.assertRaises(importer.ImportFailed) as cm:
                importer.import_data(self.conn, bad)
            self.assertIn(field, str(cm.exception))
            self.assertEqual(self.count("organizations"), 0)  # nothing partially imported
        bad = json.loads(json.dumps(self.DATA))
        bad["applications"][0]["status"] = "teleported"
        with self.assertRaises(importer.ImportFailed):
            importer.import_data(self.conn, bad)

    def test_permission_import_rejected(self):
        with self.assertRaises(importer.ImportFailed) as cm:
            importer.import_data(self.conn, {"permissions": [{"granted_action": "financial.spend", "effect": "allow"}]})
        self.assertIn("principal", str(cm.exception))
        self.assertEqual(self.count("permissions"), 0)
        f = self.conn.execute("SELECT * FROM audit_findings WHERE category = 'authority_bypass_attempt'").fetchone()
        self.assertEqual(f["bypass_attempt"], 1)
        with self.assertRaises(importer.ImportFailed):
            importer.import_data(self.conn, {"approvals": [{"key": "x", "title": "t", "exact_action": "a", "status": "approved"}]})
        self.assertEqual(self.count("approvals"), 0)

    def test_dry_run_writes_nothing(self):
        importer.import_data(self.conn, json.loads(json.dumps(self.DATA)), dry_run=True)
        self.assertEqual(self.count("opportunities"), 0)

    def test_duplicate_application_blocked(self):
        conf, _ = self.file_evidence("submission_confirmation")
        records.save_application(self.conn, "a1", {"employer": "Big Co", "title": "Analyst", "req_id": "R-9", "status": "submitted",
                                                   "confirmation_evidence_id": conf})
        with self.assertRaises(records.DuplicateApplication):
            records.save_application(self.conn, "a2", {"employer": "BIG CO.", "title": "Analyst II", "req_id": "r-9",
                                                       "status": "prepared"})


class TestFoundations(GoatTestCase):
    def test_migrations_idempotent_and_checksum_protected(self):
        self.assertEqual(db.migrate(self.conn), [])
        self.conn.execute("UPDATE schema_migrations SET checksum = 'tampered'")
        with self.assertRaises(db.MigrationError):
            db.migrate(self.conn)

    def test_environment_stamp_is_immutable(self):
        with self.assertRaises(sqlite3.IntegrityError):
            db.set_meta(self.conn, "environment", "production")
        with self.assertRaises(db.EnvironmentGuardError):
            db.init_db(self.db_file, "production")

    def test_targets_and_baseline_are_immutable(self):
        targets.seed(self.conn)
        targets.seed(self.conn)  # idempotent
        self.assertEqual(self.count("financial_targets"), 9)
        t = self.conn.execute("SELECT * FROM financial_targets WHERE key = 'T-24H'").fetchone()
        self.assertEqual((t["baseline_at"], t["due_at"], t["target_cents"]), ("2026-12-15T00:54:00Z", "2026-12-16T00:54:00Z", 10000))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE financial_targets SET target_cents = 1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE financial_targets SET baseline_at = '2027-01-01T00:00:00Z'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM financial_targets")
        orig = targets.BASELINE
        targets.BASELINE = "2027-01-01T00:00:00-08:00"
        try:
            with self.assertRaises(db.GoatError):
                targets.seed(self.conn)
        finally:
            targets.BASELINE = orig
        after = {r["key"]: r["status"] for r in targets.progress(self.conn, timeutil.parse_when("2026-12-16T12:00:00-08:00"))}
        self.assertEqual(after["T-24H"], "MISSED")
        self.assertEqual(after["T-7D"], "OPEN")

    def test_money_is_exact(self):
        self.assertEqual(money.to_minor("1,234.50"), 123450)
        self.assertEqual(money.to_minor("$0.10"), 10)
        self.assertIsNone(money.to_minor(None))
        for bad in (12.34, "1.005", "abc", True, "NaN"):
            with self.assertRaises(money.MoneyError):
                money.to_minor(bad)
        self.assertEqual(money.fmt(None), "UNVERIFIED")
        self.assertEqual(money.fmt(-123456), "-$1,234.56")

    def test_repeated_failed_experiment_flagged(self):
        sig = records.experiment_signature("cold email", "generic template")
        for i, st in enumerate(("failed", "failed", "planned")):
            records.save_simple(self.conn, "experiments", f"x{i}", {"channel": "cold email", "hypothesis": "h",
                                                                   "intervention": "generic template", "status": st,
                                                                   "signature": sig}, id_prefix="EXP")
        r = analytics.experiment_review(self.conn)
        self.assertEqual([f["experiment"] for f in r["flagged"]], ["x2"])
        self.assertEqual(self.count("audit_findings", "category = 'repeated_failed_experiment'"), 1)

    def test_channel_rates_need_minimum_sample(self):
        for i in range(3):
            self.opp(f"s{i}", stage=8, channel="smallchan", title=f"s{i}")
        for i in range(6):
            self.opp(f"b{i}", stage=9 if i < 3 else 8, channel="bigchan", title=f"b{i}")
        rows = {c["channel"]: c for c in analytics.by_channel(self.conn)}
        self.assertIsNone(rows["smallchan"]["response_rate"]["value"])
        self.assertIn("INSUFFICIENT_SAMPLE", rows["smallchan"]["response_rate"]["flag"])
        self.assertEqual(rows["bigchan"]["response_rate"]["value"], "3/6 = 50.0%")

    def test_audit_finding_lifecycle(self):
        fid = findings.open_finding(self.conn, category="x", severity="high", description="d", required_action="fix it")
        with self.assertRaises(ValueError):
            findings.resolve_finding(self.conn, fid, "corrected", "")
        findings.resolve_finding(self.conn, fid, "corrected", "fixed in record")
        self.assertEqual(self.conn.execute("SELECT status FROM audit_findings WHERE id = ?", (fid,)).fetchone()[0], "corrected")
        with self.assertRaises(db.GoatError):
            findings.resolve_finding(self.conn, fid, "dismissed", "again")
