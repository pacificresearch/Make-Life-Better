"""Deterministic, explainable prioritization.

Ordering key: (stage tier DESC, score DESC, earliest due ASC, id). Tier comes from opportunity_stages:
4 = payment-ready (agreement secured .. repeat business), 3 = conversion (submitted .. negotiation/interview),
2 = preparation, 1 = discovery. A payment-ready item therefore always outranks a speculative one.

Score components (points):
  expected_net_proceeds  0..30   6*log10(net dollars + 1); net = midpoint value * p_conversion * p_collection - costs
  evidence_quality       1..10   value_basis VERIFIED 10, OBSERVED 7, ESTIMATED 4, SPECULATIVE 1
  time_to_payment        1..10   expected payment <=7d 10, <=30d 7, <=90d 4, later 1 (overdue 10)
  urgency                0..10   earliest of deadline/next_action_due/followup: overdue 10, <=24h 9, <=72h 7, <=7d 5, <=30d 2
  readiness              0..10   stage/16*10 (less remaining work)
  personal_labor         0..5    minutes <=30 5, <=120 3, <=480 1, more 0
  capital_exposure     -10..5    none 5, otherwise -min(10, dollars/100)
  downside              -5..3    low 3, medium 0, high -5
Each UNKNOWN input (value, value_basis, expected_payment_date, personal_minutes, capital_exposure, downside_risk)
costs a fixed UNKNOWN_PENALTY instead of points. Missing p_conversion uses the documented stage default.
"""
from __future__ import annotations

import math
from decimal import Decimal

from . import timeutil

UNKNOWN_PENALTY = 3.0
STAGE_P_CONVERSION = {1: "0.02", 2: "0.03", 3: "0.05", 4: "0.07", 5: "0.10", 6: "0.12", 7: "0.15", 8: "0.15", 9: "0.25",
                      10: "0.35", 11: "0.80", 12: "0.85", 13: "0.90", 14: "0.95", 15: "1", 16: "1"}
DEFAULT_P_COLLECTION = "0.90"
BASIS_POINTS = {"VERIFIED": 10, "OBSERVED": 7, "ESTIMATED": 4, "SPECULATIVE": 1}


def _hours_until(ts, now):
    if not ts:
        return None
    return (timeutil.parse_when(ts) - now).total_seconds() / 3600


def urgency_points(hours):
    if hours is None:
        return 0.0
    if hours < 0:
        return 10.0
    if hours <= 24:
        return 9.0
    if hours <= 72:
        return 7.0
    if hours <= 168:
        return 5.0
    if hours <= 720:
        return 2.0
    return 0.0


def _dec(s, default):
    try:
        return Decimal(str(s)) if s not in (None, "") else Decimal(default)
    except Exception:
        return Decimal(default)


def score_opportunity(o, tier, now=None):
    now = now or timeutil.now_utc()
    comps = []

    def add(name, pts, detail, unknown=False):
        comps.append({"component": name, "points": round(-UNKNOWN_PENALTY if unknown else pts, 2),
                      "detail": ("UNKNOWN (fixed penalty) - " if unknown else "") + detail})

    low, high = o["gross_value_low_cents"], o["gross_value_high_cents"]
    if low is None and high is None:
        add("expected_net_proceeds", 0, "no value estimate", unknown=True)
    else:
        mid = Decimal((low if low is not None else high) + (high if high is not None else low)) / 2
        p_conv = _dec(o["p_conversion"], STAGE_P_CONVERSION[o["stage"]])
        p_coll = _dec(o["p_collection"], DEFAULT_P_COLLECTION)
        costs = (o["direct_cost_cents"] or 0) + (o["pursuit_cost_cents"] or 0)
        net_cents = int(mid * p_conv * p_coll) - costs
        pts = 0.0 if net_cents <= 0 else min(30.0, 6 * math.log10(net_cents / 100 + 1))
        add("expected_net_proceeds", pts, f"expected net ${net_cents / 100:,.0f} (p_conv {p_conv}, p_coll {p_coll})")
    basis = o["value_basis"]
    if basis in BASIS_POINTS:
        add("evidence_quality", BASIS_POINTS[basis], f"value basis {basis}")
    else:
        add("evidence_quality", 0, "value basis UNKNOWN", unknown=True)
    h = _hours_until(o["expected_payment_date"], now)
    if h is None:
        add("time_to_payment", 0, "no expected payment date", unknown=True)
    else:
        pts = 10 if h <= 168 else 7 if h <= 720 else 4 if h <= 2160 else 1
        add("time_to_payment", pts, f"expected payment in {h / 24:.1f} days")
    dues = [x for x in (o["deadline"], o["next_action_due"], o["followup_date"]) if x]
    earliest = min(dues) if dues else None
    hu = _hours_until(earliest, now)
    add("urgency", urgency_points(hu), "no dated action" if hu is None else
        ("OVERDUE" if hu < 0 else f"due in {hu:.0f}h"))
    add("readiness", o["stage"] / 16 * 10, f"stage {o['stage']}/16")
    m = o["personal_minutes"]
    if m is None:
        add("personal_labor", 0, "personal minutes unknown", unknown=True)
    else:
        add("personal_labor", 5 if m <= 30 else 3 if m <= 120 else 1 if m <= 480 else 0, f"{m} principal minutes")
    cap = o["capital_exposure_cents"]
    if cap is None:
        add("capital_exposure", 0, "capital exposure unknown", unknown=True)
    else:
        add("capital_exposure", 5 if cap == 0 else -min(10.0, cap / 100 / 100), f"${cap / 100:,.2f} at risk")
    d = o["downside_risk"]
    if d is None:
        add("downside", 0, "downside unknown", unknown=True)
    else:
        add("downside", {"low": 3, "medium": 0, "high": -5}[d], f"downside {d}")
    score = round(sum(c["points"] for c in comps), 2)
    return {"tier": tier, "score": score, "due": earliest, "components": comps}


def rank_key(item):
    return (-item["tier"], -item["score"], item.get("due") or "9999", item["id"])


def rank_opportunities(conn, now=None):
    now = now or timeutil.now_utc()
    tiers = {r["stage"]: r["tier"] for r in conn.execute("SELECT stage, tier FROM opportunity_stages")}
    out = []
    for o in conn.execute("SELECT o.*, g.name AS org_name FROM opportunities o LEFT JOIN organizations g "
                          "ON g.id = o.organization_id WHERE o.status = 'active' AND o.is_test = 0"):
        s = score_opportunity(o, tiers[o["stage"]], now)
        out.append({"type": "opportunity", "id": o["id"], "key": o["key"], "title": o["title"], "org": o["org_name"],
                    "stage": o["stage"], "channel": o["channel"], "action": o["next_action"], **s})
    out.sort(key=rank_key)
    return out


def build_queue(conn, now=None, limit=None):
    """Unified action queue: opportunity next actions, open tasks, pending approvals, pending follow-ups."""
    now = now or timeutil.now_utc()
    opps = {o["id"]: o for o in rank_opportunities(conn, now)}
    items = list(opps.values())
    for t in conn.execute("SELECT * FROM tasks WHERE status IN ('pending','in_progress','blocked') AND is_test = 0"):
        base = opps.get(t["opportunity_id"])
        tier = 4 if t["payment_trigger"] else (base["tier"] if base else 2)
        hu = _hours_until(t["due_at"], now)
        score = (base["score"] if base else 0) + urgency_points(hu) + (t["priority"] - 50) / 10
        comps = [{"component": "opportunity", "points": base["score"] if base else 0,
                  "detail": base["key"] if base else "no linked opportunity"},
                 {"component": "urgency", "points": urgency_points(hu), "detail": "no due date" if hu is None else
                  ("OVERDUE" if hu < 0 else f"due in {hu:.0f}h")},
                 {"component": "task_priority", "points": (t["priority"] - 50) / 10, "detail": f"priority {t['priority']}"}]
        if t["payment_trigger"]:
            comps.append({"component": "payment_trigger", "points": 0, "detail": "payment trigger: tier 4"})
        items.append({"type": "task", "id": t["id"], "key": t["key"], "title": t["action"], "action": t["action"],
                      "tier": tier, "score": round(score, 2), "due": t["due_at"], "components": comps,
                      "kind": t["kind"], "status": t["status"]})
    for a in conn.execute("SELECT * FROM approvals WHERE status = 'pending'"):
        base = opps.get(a["opportunity_id"])
        hu = _hours_until(a["deadline"], now)
        items.append({"type": "approval", "id": a["id"], "key": a["key"], "title": a["title"],
                      "action": f"PRINCIPAL DECISION: {a['exact_action']}", "tier": base["tier"] if base else 3,
                      "score": round((base["score"] if base else 0) + urgency_points(hu) + 5, 2), "due": a["deadline"],
                      "components": [{"component": "approval", "points": 5, "detail": "unblocks an external action"},
                                     {"component": "urgency", "points": urgency_points(hu),
                                      "detail": "no deadline" if hu is None else f"{hu:.0f}h to deadline"}]})
    for f in conn.execute("SELECT * FROM followups WHERE status = 'pending' AND is_test = 0"):
        base = opps.get(f["opportunity_id"])
        hu = _hours_until(f["due_at"], now)
        items.append({"type": "followup", "id": f["id"], "key": f["key"], "title": f["action"], "action": f["action"],
                      "tier": base["tier"] if base else 3, "score": round((base["score"] if base else 0) + urgency_points(hu), 2),
                      "due": f["due_at"], "components": [{"component": "urgency", "points": urgency_points(hu),
                                                          "detail": "OVERDUE" if hu is not None and hu < 0 else f"due {f['due_at']}"}]})
    items.sort(key=rank_key)
    return items[:limit] if limit else items


def explain(item) -> str:
    lines = [f"{item['type'].upper()} {item.get('key') or item['id']}: {item.get('action') or item.get('title')}",
             f"  tier {item['tier']} (4=payment-ready .. 1=discovery), score {item['score']}, due {timeutil.la_str(item.get('due'))}"]
    for c in item["components"]:
        lines.append(f"  {c['points']:>7} {c['component']}: {c['detail']}")
    return "\n".join(lines)
