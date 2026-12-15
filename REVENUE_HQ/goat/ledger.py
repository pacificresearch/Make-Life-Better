"""Append-only ledger, invoices, payments, expenses, agreements, reconciliation.

Rules enforced here and in the schema:
* Collected cash = SETTLED gross_business_revenue / employment_compensation entries whose evidence is a
  structurally valid settlement_record. Nothing else is cash: invoices are receivables, contract values and
  ceilings are never cash, transfers / loans / refunds / deposits are never revenue.
* Corrections are reversing entries (negative amount, reverses_id); amounts and kinds are immutable.
* Duplicates: UNIQUE(external_ref) and a content fingerprint (kind, amount, currency, LA date, counterparty).
* Recurring revenue needs an executed agreement with recurrence terms and evidence.
"""
from __future__ import annotations

import json

from . import db, evidence, findings, money, timeutil
from .db import GoatError

KINDS = ("gross_business_revenue", "business_expense", "employment_compensation", "owner_distribution",
         "customer_deposit", "receivable", "confirmed_future_payment", "verified_saving", "refund_reimbursement",
         "capital_exposure", "speculative_pipeline", "internal_transfer", "loan_proceeds")
REVENUE_KINDS = ("gross_business_revenue", "employment_compensation")
NEVER_REVENUE = ("internal_transfer", "loan_proceeds", "refund_reimbursement", "customer_deposit")
SETTLEMENT = ("pending", "settled", "failed", "reversed")
BASES = ("VERIFIED", "OBSERVED", "ESTIMATED", "SPECULATIVE", "UNKNOWN")


class LedgerError(GoatError):
    pass


class DuplicateEntry(LedgerError):
    pass


def fingerprint(kind, amount_cents, currency, occurred_at, counterparty) -> str:
    day = timeutil.to_la(occurred_at).date().isoformat()
    return db.sha256_text(f"{kind}|{int(amount_cents)}|{currency.upper()}|{day}|{db.norm_text(counterparty)}")


def _cents(amount, amount_cents, currency):
    if amount_cents is not None:
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise LedgerError("amount_cents must be an integer")
        return amount_cents
    c = money.to_minor(amount, currency)
    if c is None:
        raise LedgerError("amount is required")
    return c


def _check_recurring_agreement(conn, agreement_id):
    if not agreement_id:
        raise LedgerError("recurring revenue requires an agreement with recurrence terms (--agreement)")
    a = conn.execute("SELECT * FROM agreements WHERE id = ? OR key = ?", (agreement_id, agreement_id)).fetchone()
    if not a:
        raise LedgerError(f"agreement {agreement_id} not found")
    if a["status"] != "executed" or a["recurrence"] == "none" or not a["evidence_id"]:
        raise LedgerError("recurring revenue requires an EXECUTED agreement with recurrence terms and evidence")
    return a["id"]


def record_entry(conn, *, kind, amount=None, amount_cents=None, currency="USD", occurred_at=None,
                 settlement_status="pending", settled_at=None, counterparty=None, description=None, evidence_id=None,
                 external_ref=None, basis="UNKNOWN", recurring=False, agreement_id=None, opportunity_id=None,
                 source_type="manual", source_id=None, attributable_source=None, key=None, is_test=0) -> str:
    if kind not in KINDS:
        raise LedgerError(f"unknown ledger kind {kind!r}; allowed: {', '.join(KINDS)}")
    currency = (currency or "USD").upper()
    cents = _cents(amount, amount_cents, currency)
    if cents <= 0:
        raise LedgerError("amounts are positive; corrections use reversing entries (goat.py ledger reverse)")
    if settlement_status not in ("pending", "settled", "failed"):
        raise LedgerError("settlement_status must be pending, settled or failed (reversal uses ledger reverse)")
    basis = (basis or "UNKNOWN").upper()
    if basis not in BASES:
        raise LedgerError(f"basis must be one of {BASES}")
    occurred = timeutil.iso(occurred_at) or timeutil.now_iso()
    if recurring:
        agreement_id = _check_recurring_agreement(conn, agreement_id)
    fp = fingerprint(kind, cents, currency, occurred, counterparty)
    with db.tx(conn):
        if key:
            row = conn.execute("SELECT * FROM ledger_entries WHERE key = ?", (key,)).fetchone()
            if row:
                if (row["kind"], row["amount_cents"], row["currency"], row["fingerprint"]) != (kind, cents, currency, fp):
                    raise LedgerError(f"ledger entry {key} already exists with different content; ledger is immutable "
                                      "- post a reversing entry and a new entry")
                return row["id"]
        if external_ref:
            row = conn.execute("SELECT id FROM ledger_entries WHERE external_ref = ?", (external_ref,)).fetchone()
            if row:
                raise DuplicateEntry(f"external_ref {external_ref!r} already recorded as {row['id']}")
        dup = conn.execute(
            "SELECT id, external_ref FROM ledger_entries WHERE fingerprint = ? AND reverses_id IS NULL", (fp,)).fetchall()
        for d in dup:
            if d["external_ref"] is None or external_ref is None:
                raise DuplicateEntry(f"duplicate of ledger entry {d['id']} (same kind, amount, currency, day and "
                                     "counterparty). A genuinely separate transaction needs a distinct external_ref.")
        lid = db.new_id("LE")
        now = timeutil.now_iso()
        conn.execute(
            "INSERT INTO ledger_entries(id, key, kind, amount_cents, currency, occurred_at, settlement_status, settled_at, "
            "counterparty, description, source_type, source_id, attributable_source, opportunity_id, agreement_id, "
            "evidence_id, basis, recurring, external_ref, fingerprint, reverses_id, is_test, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
            (lid, key, kind, cents, currency, occurred, settlement_status,
             (timeutil.iso(settled_at) or occurred) if settlement_status == "settled" else None,
             counterparty, description, source_type, source_id, attributable_source, opportunity_id, agreement_id,
             evidence_id, basis, 1 if recurring else 0, external_ref, fp, is_test, now))
    return lid


def _entry(conn, entry_id):
    row = conn.execute("SELECT * FROM ledger_entries WHERE id = ? OR key = ?", (entry_id, entry_id)).fetchone()
    if not row:
        raise LedgerError(f"no ledger entry {entry_id}")
    return row


def settle(conn, entry_id, evidence_id=None, settled_at=None):
    with db.tx(conn):
        row = _entry(conn, entry_id)
        if row["settlement_status"] != "pending":
            raise LedgerError(f"entry {row['id']} is {row['settlement_status']}, only pending entries can settle")
        conn.execute("UPDATE ledger_entries SET settlement_status = 'settled', settled_at = ?, "
                     "evidence_id = COALESCE(?, evidence_id) WHERE id = ?",
                     (timeutil.iso(settled_at) or timeutil.now_iso(), evidence_id, row["id"]))
        _sync_payment(conn, row["id"])


def fail(conn, entry_id, reason=None):
    with db.tx(conn):
        row = _entry(conn, entry_id)
        if row["settlement_status"] != "pending":
            raise LedgerError(f"entry {row['id']} is {row['settlement_status']}, only pending entries can fail")
        conn.execute("UPDATE ledger_entries SET settlement_status = 'failed' WHERE id = ?", (row["id"],))
        _sync_payment(conn, row["id"])


def attach_evidence(conn, entry_id, evidence_id):
    with db.tx(conn):
        row = _entry(conn, entry_id)
        conn.execute("UPDATE ledger_entries SET evidence_id = ? WHERE id = ?", (evidence_id, row["id"]))
        conn.execute("UPDATE payments SET evidence_id = ?, updated_at = ? WHERE ledger_entry_id = ?",
                     (evidence_id, timeutil.now_iso(), row["id"]))


def reverse(conn, entry_id, reason, evidence_id=None) -> str:
    if not reason:
        raise LedgerError("a reversal needs a reason")
    with db.tx(conn):
        row = _entry(conn, entry_id)
        if row["reverses_id"]:
            raise LedgerError("cannot reverse a reversing entry")
        if row["settlement_status"] == "reversed":
            raise LedgerError(f"entry {row['id']} is already reversed")
        rid = db.new_id("LE")
        now = timeutil.now_iso()
        conn.execute(
            "INSERT INTO ledger_entries(id, kind, amount_cents, currency, occurred_at, settlement_status, settled_at, "
            "counterparty, description, source_type, source_id, opportunity_id, agreement_id, evidence_id, basis, "
            "recurring, fingerprint, reverses_id, is_test, created_at) "
            "VALUES (?,?,?,?,?, 'settled', ?, ?,?, 'reversal', ?, ?,?,?,?,?,?,?,?,?)",
            (rid, row["kind"], -row["amount_cents"], row["currency"], now, now, row["counterparty"],
             f"REVERSAL of {row['id']}: {reason}", row["id"], row["opportunity_id"], row["agreement_id"], evidence_id,
             row["basis"], row["recurring"], f"reversal:{row['id']}", row["id"], row["is_test"], now))
        conn.execute("UPDATE ledger_entries SET settlement_status = 'reversed' WHERE id = ?", (row["id"],))
        _sync_payment(conn, row["id"])
    return rid


# ------------------------------------------------------------------ agreements / invoices / payments / expenses

def record_agreement(conn, *, key, counterparty, kind, status="draft", executed_at=None, value=None, ceiling=None,
                     currency="USD", recurrence="none", recurrence_amount=None, start_date=None, end_date=None,
                     evidence_id=None, opportunity_id=None, customer_id=None, is_test=0) -> str:
    now = timeutil.now_iso()
    with db.tx(conn):
        row = conn.execute("SELECT id FROM agreements WHERE key = ?", (key,)).fetchone()
        if row:
            conn.execute("UPDATE agreements SET status = ?, executed_at = COALESCE(?, executed_at), "
                         "evidence_id = COALESCE(?, evidence_id), updated_at = ? WHERE id = ?",
                         (status, timeutil.iso(executed_at), evidence_id, now, row["id"]))
            return row["id"]
        aid = db.new_id("AG")
        conn.execute(
            "INSERT INTO agreements(id, key, opportunity_id, customer_id, counterparty, kind, status, executed_at, value_cents, "
            "ceiling_cents, currency, recurrence, recurrence_amount_cents, start_date, end_date, evidence_id, is_test, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, key, opportunity_id, customer_id, counterparty, kind, status, timeutil.iso(executed_at),
             money.to_minor(value, currency), money.to_minor(ceiling, currency), currency, recurrence,
             money.to_minor(recurrence_amount, currency), timeutil.iso(start_date), timeutil.iso(end_date),
             evidence_id, is_test, now, now))
    return aid


def issue_invoice(conn, *, invoice_number, counterparty, amount, currency="USD", issued_at=None, due_at=None,
                  evidence_id=None, agreement_id=None, opportunity_id=None, customer_id=None, key=None, is_test=0) -> str:
    cents = money.to_minor(amount, currency)
    if not cents or cents <= 0:
        raise LedgerError("invoice amount must be positive")
    now = timeutil.now_iso()
    key = key or f"invoice:{invoice_number}"
    with db.tx(conn):
        row = conn.execute("SELECT id, amount_cents FROM invoices WHERE invoice_number = ?", (invoice_number,)).fetchone()
        if row:
            if row["amount_cents"] != cents:
                raise DuplicateEntry(f"invoice {invoice_number} already exists with a different amount")
            return row["id"]
        iid = db.new_id("INV")
        conn.execute(
            "INSERT INTO invoices(id, key, invoice_number, customer_id, opportunity_id, agreement_id, counterparty, issued_at, "
            "due_at, amount_cents, currency, status, evidence_id, is_test, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'issued', ?,?,?,?)",
            (iid, key, invoice_number, customer_id, opportunity_id, agreement_id, counterparty,
             timeutil.iso(issued_at) or now, timeutil.iso(due_at), cents, currency, evidence_id, is_test, now, now))
        record_entry(conn, kind="receivable", amount_cents=cents, currency=currency, occurred_at=issued_at or now,
                     settlement_status="pending", counterparty=counterparty, description=f"invoice {invoice_number}",
                     evidence_id=evidence_id, external_ref=f"invoice:{invoice_number}", basis="OBSERVED",
                     opportunity_id=opportunity_id, agreement_id=agreement_id, source_type="invoice", source_id=iid,
                     is_test=is_test)
    return iid


def _sync_invoice(conn, invoice_id):
    inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not inv or inv["status"] in ("void", "written_off", "draft"):
        return
    paid = conn.execute("SELECT COALESCE(sum(amount_cents),0) s FROM payments WHERE invoice_id = ? AND "
                        "settlement_status = 'settled'", (invoice_id,)).fetchone()["s"]
    status = "paid" if paid >= inv["amount_cents"] else ("partially_paid" if paid > 0 else "issued")
    conn.execute("UPDATE invoices SET status = ?, updated_at = ? WHERE id = ?", (status, timeutil.now_iso(), invoice_id))
    rec = conn.execute("SELECT id, settlement_status FROM ledger_entries WHERE source_type = 'invoice' AND source_id = ? "
                       "AND reverses_id IS NULL", (invoice_id,)).fetchone()
    if rec and status == "paid" and rec["settlement_status"] == "pending":
        # receivable converted to cash; the cash itself is the payment's revenue entry
        conn.execute("UPDATE ledger_entries SET settlement_status = 'settled', settled_at = ? WHERE id = ?",
                     (timeutil.now_iso(), rec["id"]))


def _sync_payment(conn, ledger_entry_id):
    p = conn.execute("SELECT p.id, p.invoice_id, l.settlement_status, l.evidence_id FROM payments p "
                     "JOIN ledger_entries l ON l.id = p.ledger_entry_id WHERE p.ledger_entry_id = ?",
                     (ledger_entry_id,)).fetchone()
    if not p:
        return
    conn.execute("UPDATE payments SET settlement_status = ?, evidence_id = COALESCE(?, evidence_id), updated_at = ? "
                 "WHERE id = ?", (p["settlement_status"], p["evidence_id"], timeutil.now_iso(), p["id"]))
    if p["invoice_id"]:
        _sync_invoice(conn, p["invoice_id"])


def record_payment(conn, *, amount, currency="USD", received_at=None, settlement_status="pending", kind="gross_business_revenue",
                   invoice_id=None, external_ref=None, payer=None, method=None, evidence_id=None, opportunity_id=None,
                   agreement_id=None, basis="OBSERVED", recurring=False, key=None, is_test=0) -> str:
    if kind not in ("gross_business_revenue", "employment_compensation", "customer_deposit", "refund_reimbursement"):
        raise LedgerError(f"payment kind {kind} not allowed")
    cents = money.to_minor(amount, currency)
    with db.tx(conn):
        if invoice_id:
            inv = conn.execute("SELECT * FROM invoices WHERE id = ? OR invoice_number = ?", (invoice_id, invoice_id)).fetchone()
            if not inv:
                raise LedgerError(f"invoice {invoice_id} not found")
            invoice_id = inv["id"]
            applied = conn.execute("SELECT COALESCE(sum(amount_cents),0) s FROM payments WHERE invoice_id = ? AND "
                                   "settlement_status IN ('pending','settled')", (invoice_id,)).fetchone()["s"]
            if applied + cents > inv["amount_cents"]:
                raise LedgerError("payment exceeds the invoice's remaining balance; record the excess separately")
            payer = payer or inv["counterparty"]
            opportunity_id = opportunity_id or inv["opportunity_id"]
            agreement_id = agreement_id or inv["agreement_id"]
        pid = db.new_id("PAY")
        lid = record_entry(conn, kind=kind, amount_cents=cents, currency=currency, occurred_at=received_at,
                           settlement_status=settlement_status, counterparty=payer, evidence_id=evidence_id,
                           external_ref=external_ref, basis=basis, recurring=recurring, agreement_id=agreement_id,
                           opportunity_id=opportunity_id, source_type="payment", source_id=pid,
                           description=f"payment via {method or 'unknown'}", is_test=is_test)
        now = timeutil.now_iso()
        conn.execute(
            "INSERT INTO payments(id, key, invoice_id, ledger_entry_id, external_ref, kind, amount_cents, currency, received_at, "
            "settlement_status, method, payer, evidence_id, is_test, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, key or f"payment:{lid}", invoice_id, lid, external_ref, kind, cents, currency,
             timeutil.iso(received_at) or now, settlement_status, method, payer, evidence_id, is_test, now, now))
        if invoice_id:
            _sync_invoice(conn, invoice_id)
    return pid


def settle_payment(conn, payment_id, evidence_id=None, settled_at=None):
    p = conn.execute("SELECT ledger_entry_id FROM payments WHERE id = ? OR key = ?", (payment_id, payment_id)).fetchone()
    if not p:
        raise LedgerError(f"no payment {payment_id}")
    settle(conn, p["ledger_entry_id"], evidence_id=evidence_id, settled_at=settled_at)


def record_expense(conn, *, amount, currency="USD", incurred_at=None, vendor=None, category=None, evidence_id=None,
                   recurring=False, acquisition_cost=False, opportunity_id=None, settlement_status="settled",
                   external_ref=None, key=None, is_test=0) -> str:
    cents = money.to_minor(amount, currency)
    with db.tx(conn):
        lid = record_entry(conn, kind="business_expense", amount_cents=cents, currency=currency, occurred_at=incurred_at,
                           settlement_status=settlement_status, counterparty=vendor, description=category,
                           evidence_id=evidence_id, external_ref=external_ref, basis="OBSERVED",
                           opportunity_id=opportunity_id, source_type="expense", is_test=is_test)
        eid = db.new_id("EXP")
        conn.execute(
            "INSERT INTO expenses(id, key, opportunity_id, ledger_entry_id, vendor, category, amount_cents, currency, incurred_at, "
            "recurring, acquisition_cost, evidence_id, is_test, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, key or f"expense:{lid}", opportunity_id, lid, vendor, category, cents, currency,
             timeutil.iso(incurred_at) or timeutil.now_iso(), 1 if recurring else 0, 1 if acquisition_cost else 0,
             evidence_id, is_test, timeutil.now_iso()))
    return eid


# ------------------------------------------------------------------ financial truth

def _window(rows_iter, start, end, field):
    for r in rows_iter:
        t = r[field]
        if start and (t is None or t < start):
            continue
        if end and (t is None or t >= end):
            continue
        yield r


def collected(conn, start=None, end=None, currency="USD") -> dict:
    """Verified collected cash (USD by default). start/end are canonical UTC strings (end exclusive)."""
    rows = conn.execute(
        "SELECT l.*, e.kind AS ev_kind, e.status AS ev_status FROM ledger_entries l LEFT JOIN evidence e ON e.id = l.evidence_id "
        f"WHERE l.kind IN ({','.join('?' * len(REVENUE_KINDS))}) AND l.reverses_id IS NULL AND l.is_test = 0 AND l.currency = ?",
        (*REVENUE_KINDS, currency)).fetchall()
    out = {"verified_cents": 0, "unverified_settled_cents": 0, "pending_cents": 0, "excluded_failed_or_reversed": 0,
           "by_kind": {k: 0 for k in REVENUE_KINDS}, "verified_entries": 0, "unverified_entries": []}
    for r in rows:
        if r["settlement_status"] in ("failed", "reversed"):
            out["excluded_failed_or_reversed"] += 1
            continue
        if r["settlement_status"] == "pending":
            if not (start or end) or list(_window([r], start, end, "occurred_at")):
                out["pending_cents"] += r["amount_cents"]
            continue
        if not list(_window([r], start, end, "settled_at")):
            continue
        if r["ev_kind"] == "settlement_record" and r["ev_status"] in evidence.OK_STATUSES:
            out["verified_cents"] += r["amount_cents"]
            out["by_kind"][r["kind"]] += r["amount_cents"]
            out["verified_entries"] += 1
        else:
            out["unverified_settled_cents"] += r["amount_cents"]
            out["unverified_entries"].append(r["id"])
    return out


def sum_kind(conn, kind, statuses=("settled",), start=None, end=None, currency="USD", time_field="occurred_at") -> int:
    q = ",".join("?" * len(statuses))
    rows = conn.execute(f"SELECT * FROM ledger_entries WHERE kind = ? AND settlement_status IN ({q}) AND reverses_id IS NULL "
                        "AND is_test = 0 AND currency = ?", (kind, *statuses, currency)).fetchall()
    return sum(r["amount_cents"] for r in _window(rows, start, end, time_field))


def expenses_total(conn, start=None, end=None, currency="USD") -> int:
    return sum_kind(conn, "business_expense", ("settled", "pending"), start, end, currency)


def receivables(conn, currency="USD") -> list[dict]:
    rows = conn.execute("SELECT * FROM invoices WHERE status IN ('issued','partially_paid') AND is_test = 0 AND currency = ? "
                        "ORDER BY due_at", (currency,)).fetchall()
    out = []
    for inv in rows:
        paid = conn.execute("SELECT COALESCE(sum(amount_cents),0) s FROM payments WHERE invoice_id = ? AND "
                            "settlement_status = 'settled'", (inv["id"],)).fetchone()["s"]
        out.append({"invoice_number": inv["invoice_number"], "counterparty": inv["counterparty"], "due_at": inv["due_at"],
                    "amount_cents": inv["amount_cents"], "outstanding_cents": inv["amount_cents"] - paid, "id": inv["id"]})
    return out


def recurring_revenue(conn, currency="USD") -> dict:
    """Monthly recurring revenue from EXECUTED agreements with recurrence terms and evidence (not cash)."""
    factor = {"monthly": (1, 1), "quarterly": (1, 3), "annual": (1, 12)}
    total, items = 0, []
    for a in conn.execute("SELECT * FROM agreements WHERE status = 'executed' AND recurrence != 'none' AND evidence_id IS NOT NULL "
                          "AND is_test = 0 AND currency = ?", (currency,)):
        num, den = factor[a["recurrence"]]
        mrr = a["recurrence_amount_cents"] * num // den
        total += mrr
        items.append({"agreement": a["key"], "counterparty": a["counterparty"], "mrr_cents": mrr})
    return {"mrr_cents": total, "items": items}


def summary(conn, now=None) -> dict:
    now = now or timeutil.now_utc()
    iso_now = timeutil.iso(now)
    periods = {}
    for p in ("today", "week", "month"):
        start = timeutil.iso(timeutil.la_period_start(now, p))
        periods[p] = collected(conn, start, iso_now)["verified_cents"]
    total = collected(conn)
    exp_total = expenses_total(conn)
    rec = receivables(conn)
    non_usd = conn.execute("SELECT currency, count(*) n FROM ledger_entries WHERE currency != 'USD' AND is_test = 0 "
                           "GROUP BY currency").fetchall()
    return {
        "collected_verified_cents": total["verified_cents"],
        "collected_today_cents": periods["today"], "collected_week_cents": periods["week"],
        "collected_month_cents": periods["month"],
        "revenue_verified_cents": total["by_kind"]["gross_business_revenue"],
        "compensation_verified_cents": total["by_kind"]["employment_compensation"],
        "settled_but_unverified_cents": total["unverified_settled_cents"],
        "pending_inflows_cents": total["pending_cents"],
        "expenses_cents": exp_total,
        "net_cash_cents": total["verified_cents"] - exp_total,
        "business_net_profit_cents": total["by_kind"]["gross_business_revenue"] - exp_total,
        "receivables_cents": sum(r["outstanding_cents"] for r in rec),
        "receivables": rec,
        "customer_deposits_cents": sum_kind(conn, "customer_deposit"),
        "refunds_reimbursements_cents": sum_kind(conn, "refund_reimbursement"),
        "internal_transfers_cents": sum_kind(conn, "internal_transfer"),
        "loan_proceeds_cents": sum_kind(conn, "loan_proceeds"),
        "verified_savings_cents": sum_kind(conn, "verified_saving"),
        "confirmed_future_payments_cents": sum_kind(conn, "confirmed_future_payment", ("pending",)),
        "capital_exposure_cents": sum_kind(conn, "capital_exposure", ("pending", "settled")),
        "recurring": recurring_revenue(conn),
        "non_usd_entries": [dict(r) for r in non_usd],
        "ledger_entries": conn.execute("SELECT count(*) c FROM ledger_entries WHERE is_test = 0").fetchone()["c"],
    }


# ------------------------------------------------------------------ reconciliation

def _own_accounts(conn):
    try:
        return {db.norm_text(x) for x in json.loads(db.get_meta(conn, "own_accounts", "[]"))}
    except ValueError:
        return set()


def reconcile(conn, now=None) -> list[dict]:
    """Detect ledger inconsistencies; every mismatch becomes an audit finding."""
    issues = []

    def add(category, severity, entity_type, entity_id, description, action):
        issues.append({"category": category, "severity": severity, "entity_type": entity_type, "entity_id": entity_id,
                       "description": description, "required_action": action})

    rev = ",".join("?" * len(REVENUE_KINDS))
    for r in conn.execute(
            f"SELECT l.id, l.amount_cents, e.kind ev_kind, e.status ev_status FROM ledger_entries l LEFT JOIN evidence e "
            f"ON e.id = l.evidence_id WHERE l.kind IN ({rev}) AND l.settlement_status = 'settled' AND l.reverses_id IS NULL",
            REVENUE_KINDS):
        if r["ev_kind"] != "settlement_record" or r["ev_status"] not in evidence.OK_STATUSES:
            add("unverified_settled_cash", "high", "ledger_entry", r["id"],
                f"settled inflow {money.fmt(r['amount_cents'])} lacks valid settlement evidence (excluded from collected cash)",
                "Attach a settlement_record (bank/processor record) or correct the entry.")
    for r in conn.execute("SELECT p.id, p.amount_cents pa, p.settlement_status ps, p.kind pk, l.amount_cents la, "
                          "l.settlement_status ls, l.kind lk FROM payments p JOIN ledger_entries l ON l.id = p.ledger_entry_id"):
        if (r["pa"], r["ps"], r["pk"]) != (r["la"], r["ls"], r["lk"]):
            add("payment_ledger_mismatch", "critical", "payment", r["id"],
                f"payment {r['id']} disagrees with its ledger entry (amount/status/kind)", "Investigate and post a correction.")
    for inv in conn.execute("SELECT * FROM invoices WHERE status NOT IN ('void','draft')"):
        paid = conn.execute("SELECT COALESCE(sum(amount_cents),0) s FROM payments WHERE invoice_id = ? AND "
                            "settlement_status = 'settled'", (inv["id"],)).fetchone()["s"]
        if paid > inv["amount_cents"]:
            add("invoice_overpaid", "high", "invoice", inv["id"], f"invoice {inv['invoice_number']} overpaid",
                "Verify payments; refund or reclassify the excess.")
        if inv["status"] == "paid" and paid < inv["amount_cents"]:
            add("invoice_status_mismatch", "high", "invoice", inv["id"],
                f"invoice {inv['invoice_number']} marked paid but settled payments are {money.fmt(paid)}",
                "Correct the invoice status or record the missing settlement.")
        recv = conn.execute("SELECT amount_cents FROM ledger_entries WHERE source_type = 'invoice' AND source_id = ? "
                            "AND reverses_id IS NULL AND settlement_status != 'reversed'", (inv["id"],)).fetchone()
        if not recv or recv["amount_cents"] != inv["amount_cents"]:
            add("receivable_mismatch", "high", "invoice", inv["id"],
                f"invoice {inv['invoice_number']} has no matching receivable ledger entry", "Repair the receivable entry.")
    for r in conn.execute("SELECT l.id, l.agreement_id, a.status, a.recurrence, a.evidence_id FROM ledger_entries l "
                          "LEFT JOIN agreements a ON a.id = l.agreement_id WHERE l.recurring = 1 AND l.reverses_id IS NULL"):
        if not r["agreement_id"] or r["status"] != "executed" or r["recurrence"] == "none" or not r["evidence_id"]:
            add("recurring_without_agreement", "high", "ledger_entry", r["id"],
                "entry is marked recurring without an executed recurring agreement with evidence",
                "Attach the executed agreement or reverse and re-record as non-recurring.")
    own = _own_accounts(conn)
    if own:
        for r in conn.execute(f"SELECT id, counterparty FROM ledger_entries WHERE kind IN ({rev}) AND reverses_id IS NULL "
                              "AND settlement_status != 'reversed'", REVENUE_KINDS):
            if db.norm_text(r["counterparty"]) in own:
                add("transfer_misclassified", "critical", "ledger_entry", r["id"],
                    "revenue entry whose counterparty is one of the principal's own accounts (internal transfer?)",
                    "Reverse and re-record as internal_transfer if it is a transfer.")
    rows = conn.execute(f"SELECT id, kind, amount_cents, counterparty, occurred_at FROM ledger_entries WHERE kind IN ({rev}) "
                        "AND reverses_id IS NULL AND settlement_status != 'reversed' ORDER BY occurred_at", REVENUE_KINDS).fetchall()
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if (a["kind"], a["amount_cents"], db.norm_text(a["counterparty"])) != (b["kind"], b["amount_cents"], db.norm_text(b["counterparty"])):
                continue
            gap = (timeutil.parse_when(b["occurred_at"]) - timeutil.parse_when(a["occurred_at"])).total_seconds()
            if gap <= 3 * 86400:
                add("possible_duplicate_inflow", "medium", "ledger_entry", b["id"],
                    f"{b['id']} resembles {a['id']} (same kind/amount/counterparty within 3 days)",
                    "Confirm both are distinct settlements; reverse one if duplicated.")
    for o in conn.execute("SELECT id, key, stage, status FROM opportunities WHERE (stage >= 15 OR status = 'paid_closed') AND is_test = 0"):
        cash = conn.execute(
            f"SELECT count(*) c FROM ledger_entries l JOIN evidence e ON e.id = l.evidence_id WHERE l.opportunity_id = ? "
            f"AND l.kind IN ({rev}) AND l.settlement_status = 'settled' AND l.reverses_id IS NULL "
            "AND e.kind = 'settlement_record' AND e.status IN ('structural_ok','independently_verified')",
            (o["id"], *REVENUE_KINDS)).fetchone()["c"]
        if not cash:
            add("payment_claim_without_cash", "critical", "opportunity", o["id"],
                f"opportunity {o['key']} claims payment (stage {o['stage']}/{o['status']}) without verified settled cash",
                "Revert the stage or record the verified settlement.")
    for i in issues:
        i["finding_id"] = findings.open_finding(conn, detected_by="reconcile", **i)
    return issues
