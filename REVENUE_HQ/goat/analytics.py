"""Channel analytics (with minimum-sample flags) and experiment review (repeated-failure detection)."""
from __future__ import annotations

from . import db, findings

MIN_SAMPLE = 5          # below this many observations a rate is reported as INSUFFICIENT_SAMPLE, not a number
REPEAT_FAILURE_LIMIT = 2  # an approach (channel + intervention) that failed this many times must not be repeated


def _rate(num, den):
    if den < MIN_SAMPLE:
        return {"value": None, "flag": f"INSUFFICIENT_SAMPLE (n={den} < {MIN_SAMPLE})"}
    return {"value": f"{num}/{den} = {100 * num / den:.1f}%", "flag": None}


def by_channel(conn) -> list[dict]:
    out = {}
    for o in conn.execute("SELECT o.id, o.channel, o.stage, o.status, (SELECT max(to_stage) FROM opportunity_stage_history h "
                          "WHERE h.opportunity_id = o.id) AS max_stage FROM opportunities o WHERE o.is_test = 0"):
        c = out.setdefault(o["channel"], {"channel": o["channel"], "opportunities": 0, "active": 0, "submitted": 0,
                                          "responded": 0, "interview_or_negotiation": 0, "agreements": 0, "paid": 0,
                                          "collected_cents": 0, "acquisition_cost_cents": 0})
        reached = max(o["stage"], o["max_stage"] or 0)
        c["opportunities"] += 1
        c["active"] += o["status"] == "active"
        c["submitted"] += reached >= 8
        c["responded"] += reached >= 9 or (reached >= 8 and o["status"] == "rejected")
        c["interview_or_negotiation"] += reached >= 10
        c["agreements"] += reached >= 11
        c["paid"] += reached >= 15
        cash = conn.execute(
            "SELECT COALESCE(sum(l.amount_cents),0) s FROM ledger_entries l JOIN evidence e ON e.id = l.evidence_id "
            "WHERE l.opportunity_id = ? AND l.kind IN ('gross_business_revenue','employment_compensation') AND "
            "l.settlement_status = 'settled' AND l.reverses_id IS NULL AND e.kind = 'settlement_record' AND "
            "e.status IN ('structural_ok','independently_verified')", (o["id"],)).fetchone()["s"]
        c["collected_cents"] += cash
        c["acquisition_cost_cents"] += conn.execute(
            "SELECT COALESCE(sum(amount_cents),0) s FROM expenses WHERE opportunity_id = ? AND is_test = 0", (o["id"],)).fetchone()["s"]
    rows = []
    for c in sorted(out.values(), key=lambda x: (-x["collected_cents"], -x["opportunities"], x["channel"])):
        c["response_rate"] = _rate(c["responded"], c["submitted"])
        c["interview_rate"] = _rate(c["interview_or_negotiation"], c["submitted"])
        c["win_rate"] = _rate(c["agreements"], c["submitted"])
        rows.append(c)
    return rows


def experiment_review(conn) -> dict:
    exps = conn.execute("SELECT * FROM experiments WHERE is_test = 0 ORDER BY created_at").fetchall()
    failures = {}
    for e in exps:
        if e["status"] == "failed":
            failures.setdefault(e["signature"], []).append(e["key"])
    flagged = []
    for e in exps:
        n = len(failures.get(e["signature"], []))
        if n >= REPEAT_FAILURE_LIMIT and e["status"] in ("planned", "running"):
            fid = findings.open_finding(
                conn, category="repeated_failed_experiment", severity="high", entity_type="experiment", entity_id=e["id"],
                description=f"experiment {e['key']} repeats an approach that already failed {n} times ({', '.join(failures[e['signature']])})",
                required_action="Stop or materially change the experiment (different channel, offer, segment or format).",
                detected_by="analytics")
            flagged.append({"experiment": e["key"], "prior_failures": n, "finding": fid})
    for sig, keys in failures.items():
        if len(keys) >= REPEAT_FAILURE_LIMIT:
            findings.open_finding(conn, category="repeated_failure_pattern", severity="medium", entity_type="experiment",
                                  entity_id=sig, description=f"approach failed {len(keys)} times: {', '.join(keys)}",
                                  required_action="Do not repeat this approach without a material change.",
                                  fingerprint=db.sha256_text(f"repeat_fail|{sig}"), detected_by="analytics")
    return {"experiments": [dict(e) for e in exps], "flagged": flagged,
            "repeated_failure_signatures": {k: v for k, v in failures.items() if len(v) >= REPEAT_FAILURE_LIMIT}}
