"""Mandate Article 3 financial targets. The baseline and targets are immutable (schema triggers)."""
from __future__ import annotations

import datetime as _dt

from . import db, ledger, money, timeutil
from .db import GoatError

BASELINE = "2026-12-14T16:54:00-08:00"
SOURCE = "GOAT 3.0 mandate, Article 3 (principal instruction, 2026-12-14)"
# key, label, metric, amount (USD), horizon
TARGETS = [
    ("T-24H", "24 hours: cumulative collected", "cumulative_collected", "100.00", _dt.timedelta(hours=24)),
    ("T-72H", "72 hours: cumulative collected", "cumulative_collected", "500.00", _dt.timedelta(hours=72)),
    ("T-7D", "7 days: cumulative collected", "cumulative_collected", "1000.00", _dt.timedelta(days=7)),
    ("T-30D", "30 days: cumulative collected", "cumulative_collected", "5000.00", _dt.timedelta(days=30)),
    ("T-60D", "60 days: monthly run rate", "monthly_run_rate", "10000.00", _dt.timedelta(days=60)),
    ("T-90D", "90 days: monthly run rate", "monthly_run_rate", "15000.00", _dt.timedelta(days=90)),
    ("T-180D", "180 days: monthly run rate", "monthly_run_rate", "25000.00", _dt.timedelta(days=180)),
    ("T-365D", "365 days: monthly run rate", "monthly_run_rate", "50000.00", _dt.timedelta(days=365)),
    ("T-LONG", "Long term: annual personal net income", "annual_net_income", "1000000.00", None),
]


def seed(conn) -> dict:
    base = timeutil.parse_when(BASELINE)
    created = 0
    with db.tx(conn):
        for key, label, metric, amount, horizon in TARGETS:
            cents = money.to_minor(amount)
            due = timeutil.iso(base + horizon) if horizon else None
            row = conn.execute("SELECT * FROM financial_targets WHERE key = ?", (key,)).fetchone()
            if row:
                if (row["target_cents"], row["baseline_at"], row["due_at"], row["metric"]) != (cents, timeutil.iso(base), due, metric):
                    raise GoatError(f"target {key} already exists with different terms; targets and baseline are immutable")
                continue
            conn.execute("INSERT INTO financial_targets(id, key, label, metric, target_cents, currency, baseline_at, due_at, "
                         "source, created_at) VALUES (?,?,?,?,?, 'USD', ?,?,?,?)",
                         (db.new_id("TGT"), key, label, metric, cents, timeutil.iso(base), due, SOURCE, timeutil.now_iso()))
            created += 1
    return {"created": created, "total": len(TARGETS)}


def progress(conn, now=None) -> list[dict]:
    now = now or timeutil.now_utc()
    out = []
    for t in conn.execute("SELECT * FROM financial_targets ORDER BY due_at IS NULL, due_at"):
        due = timeutil.parse_when(t["due_at"]) if t["due_at"] else None
        as_of = min(now, due) if due else now
        if t["metric"] == "cumulative_collected":
            actual = ledger.collected(conn, t["baseline_at"], timeutil.iso(as_of + _dt.timedelta(seconds=1)))["verified_cents"]
            basis = "verified collected since baseline"
        elif t["metric"] == "monthly_run_rate":
            start = timeutil.iso(as_of - _dt.timedelta(days=30))
            actual = ledger.collected(conn, start, timeutil.iso(as_of + _dt.timedelta(seconds=1)))["verified_cents"]
            basis = "verified collected in trailing 30 days"
        else:
            start = timeutil.iso(as_of - _dt.timedelta(days=365))
            end = timeutil.iso(as_of + _dt.timedelta(seconds=1))
            actual = ledger.collected(conn, start, end)["verified_cents"] - ledger.expenses_total(conn, start, end)
            basis = "verified collected minus business expenses, trailing 365 days"
        if actual >= t["target_cents"]:
            status = "MET"
        elif due and now >= due:
            status = "MISSED"
        else:
            status = "OPEN"
        reviewed = conn.execute("SELECT count(*) c FROM target_reviews WHERE target_id = ?", (t["id"],)).fetchone()["c"]
        out.append({"key": t["key"], "label": t["label"], "target_cents": t["target_cents"], "actual_cents": actual,
                    "shortfall_cents": max(0, t["target_cents"] - actual), "due_at": t["due_at"], "status": status,
                    "basis": basis, "reviews": reviewed, "id": t["id"]})
    return out


def review(conn, key, *, principal_cause, corrective_action, revised_forecast, now=None):
    t = conn.execute("SELECT * FROM financial_targets WHERE key = ?", (key,)).fetchone()
    if not t:
        raise GoatError(f"no target {key}")
    p = [x for x in progress(conn, now) if x["key"] == key][0]
    with db.tx(conn):
        conn.execute("INSERT INTO target_reviews(target_id, reviewed_at, actual_cents, shortfall_cents, principal_cause, "
                     "corrective_action, revised_forecast) VALUES (?,?,?,?,?,?,?)",
                     (t["id"], timeutil.now_iso(), p["actual_cents"], p["shortfall_cents"], principal_cause,
                      corrective_action, revised_forecast))
