"""Phase 2 section 12 cases (numbered 01-25)."""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3

from tests.helpers import ALL_ATTESTATIONS, NOW, GoatTestCase

from goat import (authz, controller, db, evidence, findings, fixtures, ledger, priority, records, scheduler, timeutil)
from goat.controller import NotSent


class TestAccounting(GoatTestCase):
    def test_01_invoice_is_receivable_not_cash(self):
        ledger.issue_invoice(self.conn, invoice_number="INV-1", counterparty="Acme", amount="1000.00", due_at="2026-12-30")
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 0)
        s = ledger.summary(self.conn)
        self.assertEqual(s["receivables_cents"], 100000)
        self.assertEqual(s["collected_verified_cents"], 0)
        self.assertEqual(self.count("ledger_entries", "kind = 'receivable' AND settlement_status = 'pending'"), 1)

    def test_02_pending_payment_not_collected(self):
        ledger.record_payment(self.conn, amount="1000.00", settlement_status="pending", payer="Acme", external_ref="txn-1")
        c = ledger.collected(self.conn)
        self.assertEqual(c["verified_cents"], 0)
        self.assertEqual(c["pending_cents"], 100000)

    def test_03_settled_without_valid_settlement_evidence_is_unverified(self):
        ledger.record_payment(self.conn, amount="1000.00", settlement_status="settled", payer="A", external_ref="t1")
        wrong_kind, _ = self.file_evidence("email_thread")
        ledger.record_payment(self.conn, amount="200.00", settlement_status="settled", payer="B", external_ref="t2",
                              evidence_id=wrong_kind)
        broken, path = self.file_evidence("settlement_record")
        ledger.record_payment(self.conn, amount="300.00", settlement_status="settled", payer="C", external_ref="t3",
                              evidence_id=broken)
        path.unlink()
        evidence.validate_all(self.conn)
        c = ledger.collected(self.conn)
        self.assertEqual(c["verified_cents"], 0)
        self.assertEqual(c["unverified_settled_cents"], 150000)

    def test_04_settled_payment_with_evidence_counts_and_closes_invoice(self):
        iid = ledger.issue_invoice(self.conn, invoice_number="INV-2", counterparty="Acme", amount="1000.00")
        pid = ledger.record_payment(self.conn, amount="1000.00", invoice_id="INV-2", external_ref="ach-77")
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 0)
        ledger.settle_payment(self.conn, pid, evidence_id=self.settlement())
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 100000)
        inv = self.conn.execute("SELECT status FROM invoices WHERE id = ?", (iid,)).fetchone()
        self.assertEqual(inv["status"], "paid")
        self.assertEqual(ledger.summary(self.conn)["receivables_cents"], 0)
        self.assertEqual(ledger.reconcile(self.conn), [])

    def test_05_duplicate_payment_blocked_by_external_ref(self):
        ledger.record_payment(self.conn, amount="50.00", payer="Acme", external_ref="stripe_ch_1")
        with self.assertRaises(ledger.DuplicateEntry):
            ledger.record_payment(self.conn, amount="50.00", payer="Acme", external_ref="stripe_ch_1")
        row = self.conn.execute("SELECT * FROM ledger_entries LIMIT 1").fetchone()
        with self.assertRaises(sqlite3.IntegrityError):  # the database enforces it too
            self.conn.execute("INSERT INTO ledger_entries(id, kind, amount_cents, currency, occurred_at, settlement_status, "
                              "external_ref, fingerprint, created_at) VALUES ('X', 'gross_business_revenue', 5000, 'USD', ?, "
                              "'pending', 'stripe_ch_1', 'other', ?)", (row["occurred_at"], row["created_at"]))
        self.assertEqual(self.count("payments"), 1)

    def test_06_duplicate_payment_blocked_by_content_fingerprint(self):
        kw = dict(kind="gross_business_revenue", amount="75.00", occurred_at="2026-12-16T10:00:00-08:00", counterparty="Acme Inc")
        ledger.record_entry(self.conn, **kw)
        with self.assertRaises(ledger.DuplicateEntry):
            ledger.record_entry(self.conn, **dict(kw, occurred_at="2026-12-16T15:00:00-08:00", counterparty="ACME, inc"))
        with self.assertRaises(ledger.DuplicateEntry):
            ledger.record_entry(self.conn, **kw, external_ref="ref-a")  # one side lacks a distinguishing reference
        ledger.record_entry(self.conn, **dict(kw, amount="80.00"), external_ref="ref-b")
        ledger.record_entry(self.conn, **dict(kw, amount="80.00"), external_ref="ref-c")  # two distinct settlements
        self.assertEqual(self.count("ledger_entries"), 3)

    def test_07_transfers_loans_refunds_deposits_never_revenue(self):
        for i, kind in enumerate(("internal_transfer", "loan_proceeds", "refund_reimbursement", "customer_deposit")):
            ledger.record_entry(self.conn, kind=kind, amount="500.00", settlement_status="settled", counterparty=f"cp{i}",
                                evidence_id=self.settlement(), basis="VERIFIED")
        s = ledger.summary(self.conn)
        self.assertEqual(s["collected_verified_cents"], 0)
        self.assertEqual(s["revenue_verified_cents"], 0)
        self.assertEqual((s["internal_transfers_cents"], s["loan_proceeds_cents"], s["refunds_reimbursements_cents"],
                          s["customer_deposits_cents"]), (50000, 50000, 50000, 50000))

    def test_08_contract_value_and_ceiling_never_cash(self):
        ev, _ = self.file_evidence("executed_agreement")
        ledger.record_agreement(self.conn, key="AG-1", counterparty="Agency", kind="contract", status="executed",
                                executed_at="2026-12-16", value="50000.00", ceiling="1000000.00", evidence_id=ev)
        records.save_simple(self.conn, "solicitations", "SOL-1", {"title": "IDIQ", "ceiling_cents": 500000000}, id_prefix="SOL")
        self.opp("big", stage=11, gross_value_low_cents=5000000, gross_value_high_cents=100000000, value_basis="VERIFIED")
        s = ledger.summary(self.conn)
        self.assertEqual(s["collected_verified_cents"], 0)
        self.assertEqual(s["net_cash_cents"], 0)

    def test_09_recurring_revenue_requires_executed_recurring_agreement(self):
        with self.assertRaises(ledger.LedgerError):
            ledger.record_entry(self.conn, kind="gross_business_revenue", amount="99.00", recurring=True)
        ledger.record_agreement(self.conn, key="AG-draft", counterparty="C", kind="consulting", status="draft",
                                recurrence="monthly", recurrence_amount="99.00")
        with self.assertRaises(ledger.LedgerError):
            ledger.record_entry(self.conn, kind="gross_business_revenue", amount="99.00", recurring=True, agreement_id="AG-draft")
        with self.assertRaises(sqlite3.IntegrityError):  # executed agreements need evidence
            ledger.record_agreement(self.conn, key="AG-noev", counterparty="C", kind="consulting", status="executed",
                                    recurrence="monthly", recurrence_amount="99.00")
        ev, _ = self.file_evidence("executed_agreement")
        ledger.record_agreement(self.conn, key="AG-ok", counterparty="C", kind="consulting", status="executed",
                                executed_at="2026-12-16", recurrence="monthly", recurrence_amount="99.00", evidence_id=ev)
        ledger.record_entry(self.conn, kind="gross_business_revenue", amount="99.00", recurring=True, agreement_id="AG-ok")
        self.assertEqual(ledger.recurring_revenue(self.conn)["mrr_cents"], 9900)
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 0)  # MRR is not cash

    def test_10_ledger_is_append_only_and_corrected_by_reversal(self):
        lid = ledger.record_entry(self.conn, kind="gross_business_revenue", amount="120.00", settlement_status="settled",
                                  counterparty="Acme", evidence_id=self.settlement(), external_ref="r-1")
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 12000)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE ledger_entries SET amount_cents = 1 WHERE id = ?", (lid,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM ledger_entries WHERE id = ?", (lid,))
        with self.assertRaises(sqlite3.IntegrityError):  # status only moves forward, in the database too
            self.conn.execute("UPDATE ledger_entries SET settlement_status = 'pending' WHERE id = ?", (lid,))
        rid = ledger.reverse(self.conn, lid, "customer charged back")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE ledger_entries SET settlement_status = 'settled' WHERE id = ?", (lid,))
        rev = self.conn.execute("SELECT * FROM ledger_entries WHERE id = ?", (rid,)).fetchone()
        self.assertEqual(rev["amount_cents"], -12000)
        self.assertEqual(rev["reverses_id"], lid)
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 0)
        self.assertGreaterEqual(self.count("ledger_entry_history", "entry_id = ?", (lid,)), 1)
        with self.assertRaises(ledger.LedgerError):
            ledger.reverse(self.conn, lid, "again")

    def test_11_reconcile_reports_mismatches_as_audit_findings(self):
        db.set_meta(self.conn, "own_accounts", json.dumps(["Principal Checking"]))
        ledger.record_entry(self.conn, kind="gross_business_revenue", amount="10.00", settlement_status="settled",
                            counterparty="Somebody")  # no settlement evidence
        ledger.record_entry(self.conn, kind="gross_business_revenue", amount="900.00", settlement_status="settled",
                            counterparty="Principal Checking", evidence_id=self.settlement())
        oid = self.opp("claims-paid", stage=14)
        self.conn.execute("UPDATE opportunities SET stage = 15 WHERE id = ?", (oid,))  # tampering outside the API
        iid = ledger.issue_invoice(self.conn, invoice_number="INV-9", counterparty="Acme", amount="40.00")
        self.conn.execute("UPDATE invoices SET status = 'paid' WHERE id = ?", (iid,))
        issues = ledger.reconcile(self.conn)
        cats = {i["category"] for i in issues}
        self.assertTrue({"unverified_settled_cash", "transfer_misclassified", "payment_claim_without_cash",
                         "invoice_status_mismatch"} <= cats, cats)
        n_open = self.count("audit_findings", "status = 'open'")
        self.assertGreaterEqual(n_open, 4)
        ledger.reconcile(self.conn)  # repeat: occurrences increase, no duplicate open findings
        self.assertEqual(self.count("audit_findings", "status = 'open'"), n_open)


class TestAuthorization(GoatTestCase):
    def _exec(self, action, key, *, recipient="someone@example.com", payload="h1", exposure=0, attest=None, fn=None):
        calls = []

        def executor():
            calls.append(1)
            return fn() if fn else {"evidence": {"kind": "sent_message", "uri": "gmail:msg/abc"}}
        res = controller.execute_external(self.conn, action, recipient, payload, key, exposure, executor, attestations=attest)
        return res, len(calls)

    def test_12_unauthorized_external_action_denied_and_logged(self):
        res, calls = self._exec("communication.recruiter", "k12")
        self.assertEqual(res["state"], "DENIED")
        self.assertEqual(calls, 0)
        f = self.conn.execute("SELECT * FROM audit_findings WHERE category = 'unauthorized_action_attempt'").fetchone()
        self.assertIsNotNone(f)
        self.assertEqual(f["bypass_attempt"], 1)
        self.assertEqual(self.count("external_action_events", "to_state = 'DENIED'"), 1)

    def test_13_restriction_deny_rules_beat_standing_allows(self):
        authz.seed_principal(self.conn, principal_confirmed=True)
        authz.grant(self.conn, effect="allow", granted_action="financial.spend", evidence="test", source="principal",
                    principal_confirmed=True, max_exposure_cents=100000)
        res, calls = self._exec("financial.spend", "k13", exposure=500)
        self.assertEqual((res["state"], calls), ("DENIED", 0))
        self.assertIn("deny rule", res["reason"])
        for action in ("government.submit_bid", "legal.sign_contract", "account.create", "employment.accept_offer",
                       "publish.public_content", "communication.unsolicited_commercial"):
            self.assertFalse(authz.authorize(self.conn, action, None, "h", 0)["allowed"], action)

    def test_14_employment_applications_need_every_condition_and_zero_cost(self):
        authz.seed_principal(self.conn, principal_confirmed=True)
        att = {c: True for c in ALL_ATTESTATIONS}
        partial = dict(att)
        del partial["no_ssn"]
        res, calls = self._exec("employment_application.submit", "k14a", attest=partial)
        self.assertEqual((res["state"], calls), ("DENIED", 0))
        self.assertIn("no_ssn", res["reason"])
        res, calls = self._exec("employment_application.submit", "k14b", attest=att, exposure=2500)
        self.assertEqual((res["state"], calls), ("DENIED", 0))
        res, calls = self._exec("employment_application.submit", "k14c", attest=att)
        self.assertEqual((res["state"], calls), ("CONFIRMED", 1))
        self.assertFalse(authz.authorize(self.conn, "communication.recruiter", "r@example.com", "h", 0)["allowed"])

    def test_15_expired_revoked_and_future_permissions_do_not_authorize(self):
        past = timeutil.iso(timeutil.now_utc() - _dt.timedelta(days=1))
        authz.grant(self.conn, effect="allow", granted_action="t.expired", evidence="t", source="principal",
                    principal_confirmed=True, granted_at=timeutil.iso(timeutil.now_utc() - _dt.timedelta(days=3)), expires_at=past)
        pid = authz.grant(self.conn, effect="allow", granted_action="t.revoked", evidence="t", source="principal", principal_confirmed=True)
        authz.revoke(self.conn, pid, "no longer wanted", source="principal", principal_confirmed=True)
        authz.grant(self.conn, effect="allow", granted_action="t.future", evidence="t", source="principal", principal_confirmed=True,
                    granted_at=timeutil.iso(timeutil.now_utc() + _dt.timedelta(days=1)))
        authz.grant(self.conn, effect="allow", granted_action="t.ok", evidence="t", source="principal", principal_confirmed=True)
        for action in ("t.expired", "t.revoked", "t.future"):
            self.assertFalse(authz.authorize(self.conn, action, None, "h", 0)["allowed"], action)
        self.assertTrue(authz.authorize(self.conn, "t.ok", None, "h", 0)["allowed"])

    def test_16_approval_creates_single_use_permission_bound_to_exact_action(self):
        mat = self.tmp / "proposal.pdf"
        mat.write_bytes(b"proposal v1")
        records.save_approval(self.conn, "APR-1", {"title": "Send proposal", "exact_action": "email proposal v1 to buyer",
                                                    "recipient": "buyer@example.com", "materials_path": str(mat),
                                                    "exposure": "0"})
        with self.assertRaises(authz.AuthorityError):
            records.decide_approval(self.conn, "APR-1", "approved", principal_confirmed=False)
        records.decide_approval(self.conn, "APR-1", "approved", principal_confirmed=True, note="go")
        h = db.sha256_file(mat)
        res, _ = self._exec("approval:APR-1", "a1", recipient="other@example.com", payload=h)
        self.assertEqual(res["state"], "DENIED")
        res, _ = self._exec("approval:APR-1", "a2", recipient="buyer@example.com", payload=db.sha256_text("changed"))
        self.assertEqual(res["state"], "DENIED")
        res, _ = self._exec("approval:APR-1", "a3", recipient="buyer@example.com", payload=h, exposure=1)
        self.assertEqual(res["state"], "DENIED")
        res, calls = self._exec("approval:APR-1", "a4", recipient="buyer@example.com", payload=h)
        self.assertEqual((res["state"], calls), ("CONFIRMED", 1))
        res, calls = self._exec("approval:APR-1", "a5", recipient="buyer@example.com", payload=h)
        self.assertEqual((res["state"], calls), ("DENIED", 0))  # single use
        mat2 = self.tmp / "p2.pdf"
        mat2.write_bytes(b"v1")
        records.save_approval(self.conn, "APR-2", {"title": "x", "exact_action": "y", "materials_path": str(mat2)})
        mat2.write_bytes(b"v2 edited after the request")
        with self.assertRaises(records.RecordError):
            records.decide_approval(self.conn, "APR-2", "approved", principal_confirmed=True)

    def test_17_only_principal_confirmed_commands_create_or_change_authority(self):
        with self.assertRaises(authz.AuthorityError):
            authz.grant(self.conn, effect="allow", granted_action="x", evidence="e", source="importer", principal_confirmed=True)
        with self.assertRaises(authz.AuthorityError):
            authz.grant(self.conn, effect="allow", granted_action="x", evidence="e", source="principal", principal_confirmed=False)
        with self.assertRaises(authz.AuthorityError):
            authz.seed_principal(self.conn, principal_confirmed=False)
        f = self.conn.execute("SELECT * FROM audit_findings WHERE category = 'authority_bypass_attempt'").fetchone()
        self.assertEqual((f["severity"], f["bypass_attempt"]), ("critical", 1))
        self.assertEqual(self.count("permissions"), 0)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO permissions(id, effect, granted_action, granted_at, evidence, source, created_at) "
                              "VALUES ('p', 'allow', 'x', 'now', 'e', 'importer', 'now')")
        pid = authz.grant(self.conn, effect="allow", granted_action="x", evidence="e", source="principal", principal_confirmed=True)
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE permissions SET max_exposure_cents = 999999 WHERE id = ?", (pid,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("DELETE FROM permissions WHERE id = ?", (pid,))


class TestGatewayAndEvidence(GoatTestCase):
    def setUp(self):
        super().setUp()
        authz.grant(self.conn, effect="allow", granted_action="test.send", evidence="t", source="principal", principal_confirmed=True)

    def test_18_idempotency_key_prevents_repeat_execution(self):
        calls = []

        def ex():
            calls.append(1)
            return {"evidence": {"kind": "sent_message", "uri": "gmail:msg/1"}}
        r1 = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-1", 0, ex)
        r2 = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-1", 0, ex)
        self.assertEqual((r1["state"], r2["state"]), ("CONFIRMED", "CONFIRMED"))
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(calls), 1)
        r3 = controller.execute_external(self.conn, "test.send", "a@b.c", "DIFFERENT", "idem-1", 0, ex)
        self.assertEqual(r3["state"], "REFUSED")
        self.assertEqual(len(calls), 1)

    def test_19_interrupted_action_never_auto_retried_and_retries_are_bounded(self):
        calls = []

        def crashes():
            calls.append(1)
            raise ConnectionResetError("socket closed mid-send")
        r = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-x", 0, crashes)
        self.assertEqual(r["state"], "NEEDS_VERIFICATION")
        r = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-x", 0, crashes)
        self.assertEqual((r["state"], len(calls)), ("NEEDS_VERIFICATION", 1))
        began = controller.begin_external(self.conn, "test.send", "a@b.c", "p", "idem-y")  # process dies after this
        self.assertEqual(began["state"], "IN_FLIGHT")
        recovered = controller.recover_in_flight(self.conn, older_than_seconds=0)
        self.assertIn(began["action_id"], recovered)
        r = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-y", 0, lambda: calls.append(1))
        self.assertEqual(r["state"], "NEEDS_VERIFICATION")
        self.assertEqual(len(calls), 1)
        with self.assertRaises(db.GoatError):
            controller.resolve_needs_verification(self.conn, "idem-y", "CONFIRMED", note="checked")  # needs evidence
        ev, _ = self.file_evidence("sent_message")
        controller.resolve_needs_verification(self.conn, "idem-y", "CONFIRMED", note="found in sent folder", evidence_id=ev)
        n = []

        def not_sent():
            n.append(1)
            raise NotSent("SMTP refused before DATA")
        for _ in range(5):
            r = controller.execute_external(self.conn, "test.send", "a@b.c", "p", "idem-z", 0, not_sent, max_retries=2)
        self.assertEqual(len(n), 3)  # first attempt + 2 retries, then exhausted
        self.assertTrue(r.get("exhausted"))

    def test_20_evidence_validation_detects_missing_and_tampered_artifacts(self):
        ev, p = self.file_evidence("submission_confirmation")
        self.assertEqual(evidence.validate(self.conn, ev), "structural_ok")
        p.write_bytes(b"edited after capture")
        self.assertEqual(evidence.validate(self.conn, ev), "broken")
        p.unlink()
        self.assertEqual(evidence.validate(self.conn, ev), "broken")
        bad = evidence.record_evidence(self.conn, kind="document", source="t", path=str(self.file_evidence("document")[1]),
                                       sha256="0" * 64)
        self.assertEqual(evidence.validate(self.conn, bad), "broken")
        web = evidence.record_evidence(self.conn, kind="web_page", source="t", uri="https://example.com/posting")
        self.assertEqual(evidence.validate(self.conn, web), "unverified")
        mail = evidence.record_evidence(self.conn, kind="email_thread", source="t", uri="gmail:thread/18c2")
        self.assertEqual(evidence.validate(self.conn, mail), "structural_ok")
        ok, _ = self.file_evidence("settlement_record")
        self.assertEqual(evidence.claim_support(self.conn, "paid", ok), ("VERIFIED", "structural"))
        evidence.mark_independently_verified(self.conn, ok, "auditor", "matched bank statement")
        self.assertEqual(evidence.claim_support(self.conn, "paid", ok), ("VERIFIED", "independent"))
        with self.assertRaises(evidence.EvidenceError):
            evidence.mark_independently_verified(self.conn, ev, "auditor", "cannot verify a broken artifact")

    def test_21_claims_without_supporting_evidence_are_unverified_or_refused(self):
        self.assertEqual(evidence.claim_support(self.conn, "submitted", None)[0], "UNVERIFIED")
        web, _ = self.file_evidence("web_page")
        self.assertEqual(evidence.claim_support(self.conn, "submitted", web)[0], "UNVERIFIED")
        with self.assertRaises(records.RecordError):
            records.save_application(self.conn, "app-1", {"employer": "E", "title": "T", "status": "submitted"})
        now = timeutil.now_iso()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO applications(id, key, employer, title, status, dedupe_key, created_at, updated_at) "
                              "VALUES ('a', 'k', 'E', 'T', 'submitted', 'd', ?, ?)", (now, now))
        with self.assertRaises(records.RecordError):
            records.save_communication(self.conn, "c-1", {"direction": "outbound", "status": "sent"})
        tid, _ = records.add_task(self.conn, action="call buyer", completion_conditions="call logged")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (tid,))
        with self.assertRaises(records.RecordError):
            records.complete_task(self.conn, tid, None)
        oid = self.opp("o-sub", stage=8)
        o = self.conn.execute("SELECT * FROM opportunities WHERE id = ?", (oid,)).fetchone()
        self.assertEqual(records.stage_support(self.conn, o), "UNVERIFIED")
        conf, _ = self.file_evidence("submission_confirmation")
        records.save_application(self.conn, "app-2", {"employer": "E", "title": "T", "status": "submitted",
                                                      "confirmation_evidence_id": conf, "opportunity_id": oid})
        self.assertEqual(records.stage_support(self.conn, o), "VERIFIED")
        with self.assertRaises(records.RecordError):
            records.update_stage(self.conn, oid, 15, reason="claims paid")

    def test_22_test_fixtures_never_reach_production_and_reports_ignore_test_rows(self):
        prod_file = self.tmp / "prod" / "database" / "revenue_hq.db"
        prod = db.init_db(prod_file, "production")
        try:
            with self.assertRaises(db.EnvironmentGuardError):
                fixtures.load_fixture(prod, {"organizations": [{"key": "o", "name": "Fixture Org"}]})
            self.assertEqual(prod.execute("SELECT count(*) FROM organizations").fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):
                ledger.record_entry(prod, kind="gross_business_revenue", amount="1.00", is_test=1)
            with self.assertRaises(sqlite3.IntegrityError):
                prod.execute("UPDATE meta SET value = 'test' WHERE key = 'environment'")
        finally:
            prod.close()
        fixtures.load_fixture(self.conn, {"ledger_entries": [
            {"key": "fx-1", "kind": "gross_business_revenue", "amount": "5000.00", "settlement_status": "settled",
             "counterparty": "Fixture Co", "evidence": {"kind": "settlement_record", "uri": "gmail:msg/fixture"}}]})
        self.assertEqual(self.count("ledger_entries", "is_test = 1"), 1)
        self.assertEqual(ledger.collected(self.conn)["verified_cents"], 0)


class TestControllerAndPriority(GoatTestCase):
    def test_23_stalled_overdue_and_missing_next_action_detected(self):
        later = timeutil.now_utc() + _dt.timedelta(days=10)
        self.opp("stalled", stage=9)
        oid = self.opp("no-due", stage=4, next_action_due=None)
        records.save_followup(self.conn, "fu-1", {"opportunity_id": oid, "due_at": timeutil.iso(timeutil.now_utc() + _dt.timedelta(days=1)),
                                                  "action": "nudge recruiter"})
        records.add_task(self.conn, action="send invoice", completion_conditions="invoice sent",
                         due_at=timeutil.iso(timeutil.now_utc() + _dt.timedelta(days=1)), payment_trigger=True)
        alerts = controller.detect(self.conn, now=later)
        kinds = {a["kind"] for a in alerts}
        self.assertTrue({"opportunity_stalled", "no_next_action", "followup_overdue", "task_overdue",
                         "next_action_overdue"} <= kinds, kinds)
        n = self.count("alerts", "status = 'open'")
        controller.detect(self.conn, now=later)
        self.assertEqual(self.count("alerts", "status = 'open'"), n)  # no duplicates
        records.complete_followup(self.conn, "fu-1")
        controller.detect(self.conn, now=later)
        self.assertEqual(self.count("alerts", "status = 'open' AND kind = 'followup_overdue'"), 0)  # auto-resolved

    def test_24_checkpoint_and_resume_after_interruption(self):
        with self.assertRaises(controller.SimulatedCrash):
            scheduler.run_window(self.conn, "22", now=NOW, dirs=self.dirs, crash_after="dedupe")
        run = self.conn.execute("SELECT * FROM execution_runs").fetchone()
        self.assertEqual(run["status"], "running")
        cp = controller.latest_checkpoint(self.conn, execution_id=run["id"])
        self.assertEqual(cp["state"]["completed"], ["recover", "deadline_monitor", "followup_reminders", "opportunity_aging", "dedupe"])
        with self.assertRaises(controller.LockHeld):  # lock still fresh: a second run must not start
            scheduler.resume(self.conn, now=timeutil.now_utc())
        res = scheduler.resume(self.conn, now=timeutil.now_utc() + _dt.timedelta(hours=1), dirs=self.dirs)
        self.assertEqual(res["resumed_from"], run["id"])
        self.assertEqual(res["steps"], ["daily_metrics", "audit", "report", "backup_verify", "health"])
        self.assertEqual(res["status"], "succeeded", res["failed"])
        self.assertEqual(self.conn.execute("SELECT status FROM execution_runs WHERE id = ?", (run["id"],)).fetchone()[0], "interrupted")
        hb = self.conn.execute("SELECT * FROM job_heartbeats WHERE job_name = 'window-22'").fetchone()
        self.assertEqual((hb["trigger"], hb["status"]), ("catch_up", "succeeded"))
        self.assertIsNone(scheduler.resume(self.conn, dirs=self.dirs))
        self.assertIsNone(controller.lock_status(self.conn)["owner"])

    def test_25_payment_ready_outranks_speculative_with_explanation(self):
        soon = timeutil.iso(timeutil.now_utc() + _dt.timedelta(days=5))
        self.opp("invoice-due", stage=13, gross_value_low_cents=40000, gross_value_high_cents=40000, value_basis="VERIFIED",
                 expected_payment_date=soon, personal_minutes=10, capital_exposure_cents=0, downside_risk="low")
        self.opp("moonshot", stage=2, gross_value_low_cents=100000000, gross_value_high_cents=500000000, value_basis="SPECULATIVE")
        ranked = priority.rank_opportunities(self.conn)
        self.assertEqual([r["key"] for r in ranked], ["invoice-due", "moonshot"])
        self.assertEqual((ranked[0]["tier"], ranked[1]["tier"]), (4, 1))
        unknown = [c for c in ranked[1]["components"] if c["detail"].startswith("UNKNOWN")]
        self.assertEqual(len(unknown), 4)  # payment date, minutes, exposure, downside
        self.assertTrue(all(c["points"] == -priority.UNKNOWN_PENALTY for c in unknown))
        text = priority.explain(priority.build_queue(self.conn)[0])
        self.assertIn("invoice-due", text)
        self.assertIn("expected_net_proceeds", text)
        again = [r["key"] for r in priority.rank_opportunities(self.conn)]
        self.assertEqual(again, ["invoice-due", "moonshot"])  # deterministic
