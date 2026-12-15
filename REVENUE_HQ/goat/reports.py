"""Status report built ONLY from database records (no demo data). Text, JSON and static HTML renderings."""
from __future__ import annotations

import datetime as _dt
import html
import json
import pathlib

from . import analytics, db, findings, health, ledger, priority, records, scheduler, targets, timeutil
from .money import fmt

OVERDUE_KINDS = ("task_overdue", "followup_overdue", "next_action_overdue", "deadline_passed", "payment_overdue")


def headline(fin, env):
    if fin is None:
        return ["FINANCIAL RESULT: UNVERIFIED"]
    lines = []
    if fin["collected_verified_cents"] == 0:
        lines += ["REVENUE GENERATED: $0", "FINANCIAL OBJECTIVE: UNMET"]
    else:
        lines += [f"REVENUE GENERATED: {fmt(fin['collected_verified_cents'])} (settled, with settlement evidence)"]
    if fin["settled_but_unverified_cents"]:
        lines.append(f"UNVERIFIED settled inflows (excluded): {fmt(fin['settled_but_unverified_cents'])}")
    if env != "production":
        lines.insert(0, f"*** {str(env).upper()} DATABASE - NOT PRODUCTION RECORDS ***")
    return lines


def build(conn, now=None) -> dict:
    now = now or timeutil.now_utc()
    iso_now = timeutil.iso(now)
    env = db.environment(conn)
    fin = ledger.summary(conn, now)
    pipeline = []
    for r in conn.execute(
            "SELECT s.stage, s.name, s.tier, count(o.id) n, COALESCE(sum(o.gross_value_low_cents),0) lo, "
            "COALESCE(sum(o.gross_value_high_cents),0) hi, sum(CASE WHEN o.value_basis IN ('VERIFIED','OBSERVED') THEN 1 ELSE 0 END) firm, "
            "sum(CASE WHEN o.gross_value_low_cents IS NULL AND o.gross_value_high_cents IS NULL THEN 1 ELSE 0 END) unvalued "
            "FROM opportunity_stages s LEFT JOIN opportunities o ON o.stage = s.stage AND o.status = 'active' AND o.is_test = 0 "
            "GROUP BY s.stage ORDER BY s.stage"):
        if r["n"]:
            pipeline.append(dict(r))
    firm = conn.execute("SELECT COALESCE(sum(gross_value_low_cents),0) s FROM opportunities WHERE status = 'active' AND is_test = 0 "
                        "AND value_basis IN ('VERIFIED','OBSERVED')").fetchone()["s"]
    spec = conn.execute("SELECT COALESCE(sum(COALESCE(gross_value_high_cents, gross_value_low_cents)),0) s FROM opportunities "
                        "WHERE status = 'active' AND is_test = 0 AND value_basis NOT IN ('VERIFIED','OBSERVED')").fetchone()["s"]
    ranked = priority.rank_opportunities(conn, now)
    closest = []
    for o in [x for x in ranked if x["tier"] >= 3][:10]:
        row = conn.execute("SELECT * FROM opportunities WHERE id = ?", (o["id"],)).fetchone()
        closest.append({**{k: o[k] for k in ("key", "title", "org", "stage", "tier", "score", "action", "due")},
                        "evidence": records.stage_support(conn, row)})
    horizon = timeutil.iso(now + _dt.timedelta(days=14))
    deadlines = [{"what": f"{r['key']}: {r['title']}", "type": "opportunity", "due": r["deadline"]} for r in conn.execute(
        "SELECT key, title, deadline FROM opportunities WHERE status = 'active' AND is_test = 0 AND deadline IS NOT NULL "
        "AND deadline <= ?", (horizon,))]
    deadlines += [{"what": f"{r['notice_id'] or r['key']}: {r['title']}", "type": "solicitation", "due": r["response_deadline"]}
                  for r in conn.execute("SELECT * FROM solicitations WHERE status = 'open' AND is_test = 0 AND "
                                        "response_deadline IS NOT NULL AND response_deadline <= ?", (horizon,))]
    deadlines += [{"what": f"approval: {r['title']}", "type": "approval", "due": r["deadline"]} for r in conn.execute(
        "SELECT * FROM approvals WHERE status = 'pending' AND deadline IS NOT NULL AND deadline <= ?", (horizon,))]
    deadlines.sort(key=lambda d: d["due"])
    week = timeutil.iso(now + _dt.timedelta(days=7))
    followups = [dict(r) for r in conn.execute(
        "SELECT f.key, f.action, f.due_at, f.channel, o.key AS opportunity FROM followups f LEFT JOIN opportunities o "
        "ON o.id = f.opportunity_id WHERE f.status = 'pending' AND f.is_test = 0 AND f.due_at <= ? ORDER BY f.due_at", (week,))]
    apps = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, count(*) n FROM applications WHERE is_test = 0 GROUP BY status")}
    verified_submissions = conn.execute(
        "SELECT count(*) c FROM applications a JOIN evidence e ON e.id = a.confirmation_evidence_id WHERE a.is_test = 0 AND "
        "a.status IN ('submitted','confirmed','screening','interview','offer','accepted') AND "
        "e.kind IN ('submission_confirmation','portal_record') AND e.status IN ('structural_ok','independently_verified')").fetchone()["c"]
    h = health.check(conn, now)
    rep = {
        "generated_at": iso_now, "generated_local": timeutil.la_str(now), "environment": env,
        "headline": headline(fin, env), "finance": fin, "targets": targets.progress(conn, now),
        "pipeline": pipeline, "pipeline_firm_low_cents": firm, "pipeline_speculative_high_cents": spec,
        "closest_to_payment": closest, "queue": priority.build_queue(conn, now, limit=15),
        "approvals": [dict(r) for r in conn.execute("SELECT key, title, exact_action, recipient, exposure, deadline "
                                                    "FROM approvals WHERE status = 'pending' ORDER BY deadline IS NULL, deadline")],
        "overdue": [dict(r) for r in conn.execute(
            f"SELECT kind, severity, message, first_seen_at FROM alerts WHERE status = 'open' AND kind IN "
            f"({','.join('?' * len(OVERDUE_KINDS))}) ORDER BY first_seen_at", OVERDUE_KINDS)],
        "alerts_open": conn.execute("SELECT count(*) c FROM alerts WHERE status = 'open'").fetchone()["c"],
        "deadlines": deadlines, "followups": followups,
        "applications": {"by_status": apps, "verified_submissions": verified_submissions},
        "channels": analytics.by_channel(conn),
        "experiments": [dict(r) for r in conn.execute("SELECT key, channel, status, hypothesis FROM experiments WHERE is_test = 0")],
        "findings": [dict(r) for r in findings.list_findings(conn)][:15],
        "findings_by_severity": h["open_findings_by_severity"],
        "health": h, "jobs": scheduler.schedule_status(conn, now),
        "active_opportunities": conn.execute("SELECT count(*) c FROM opportunities WHERE status = 'active' AND is_test = 0").fetchone()["c"],
    }
    return rep


def render_text(r) -> str:
    f = r["finance"]
    out = list(r["headline"])
    out += ["", f"As of {r['generated_local']} ({r['environment']} database)",
            f"Collected (verified): today {fmt(f['collected_today_cents'])} | 7d {fmt(f['collected_week_cents'])} | "
            f"30d {fmt(f['collected_month_cents'])} | total {fmt(f['collected_verified_cents'])}",
            f"Expenses {fmt(f['expenses_cents'])} | net cash {fmt(f['net_cash_cents'])} | receivables {fmt(f['receivables_cents'])} | "
            f"confirmed future {fmt(f['confirmed_future_payments_cents'])} | MRR (executed agreements) {fmt(f['recurring']['mrr_cents'])}",
            f"Pipeline (NOT cash): firm-basis low {fmt(r['pipeline_firm_low_cents'])}; speculative high "
            f"{fmt(r['pipeline_speculative_high_cents'])}; {r['active_opportunities']} active opportunities", "", "Targets:"]
    for t in r["targets"]:
        out.append(f"  {t['key']:7} {t['status']:7} {fmt(t['actual_cents'])} / {fmt(t['target_cents'])}  due {timeutil.la_str(t['due_at'])}")
    out += ["", "Closest to payment:"]
    out += [f"  [{c['evidence']}] stage {c['stage']} {c['key']}: {c['action'] or '-'}" for c in r["closest_to_payment"]] or ["  none"]
    out += ["", "Top of queue:"]
    out += [f"  {i + 1}. [{q['type']} t{q['tier']} {q['score']}] {q.get('key') or q['id']}: {q.get('action') or q['title']}"
            f"{'  due ' + timeutil.la_str(q['due']) if q.get('due') else ''}" for i, q in enumerate(r["queue"][:10])] or ["  empty"]
    out += ["", f"Approvals pending: {len(r['approvals'])}"]
    out += [f"  - {a['title']} (deadline {timeutil.la_str(a['deadline'])})" for a in r["approvals"]]
    out += [f"Overdue: {len(r['overdue'])}"] + [f"  - {o['message']}" for o in r["overdue"][:10]]
    out += [f"Deadlines (14d): {len(r['deadlines'])}"] + [f"  - {timeutil.la_str(d['due'])} {d['what']}" for d in r["deadlines"][:10]]
    out += [f"Follow-ups due (7d): {len(r['followups'])}"]
    out += [f"Applications: {r['applications']['by_status'] or 'none'}; verified submissions {r['applications']['verified_submissions']}"]
    out += [f"Open findings: {r['findings_by_severity'] or 'none'}"]
    h = r["health"]
    out += [f"Health: {h['overall']}" + (f" - {'; '.join(h['problems'][:6])}" if h["problems"] else "")]
    jobs = r["jobs"]["jobs"]
    states = {}
    for j in jobs:
        states[j["status"]] = states.get(j["status"], 0) + 1
    out += [f"Scheduled windows: {states or 'none seeded'}; missed: {len(r['jobs']['missed'])}"]
    return "\n".join(out)


# ------------------------------------------------------------------ HTML

CSS = """
:root{--surface:#ffffff;--page:#f9f9f9;--ink:#191919;--ink2:#666666;--grid:#e7e7e7;--axis:#c2c2c2;
--border:rgba(11,11,11,0.10);--good:#0aac23;--warning:#fbb315;--serious:#f18a59;--critical:#dc3c3d;--goodtext:#006c10}
@media (prefers-color-scheme: dark){:root{--surface:#191919;--page:#0b0b0b;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;
--axis:#474747;--border:rgba(255,255,255,0.10);--goodtext:#53c556}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:0 0 10px}
.sub{color:var(--ink2);margin:0 0 18px}
.banner{border:1px solid var(--border);background:var(--surface);border-radius:8px;padding:14px 16px;margin-bottom:16px;font-weight:600}
.hero{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:18px 20px;margin-bottom:16px}
.hero .label{color:var(--ink2)}.hero .value{font-size:52px;font-weight:600;line-height:1.1}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px}
.tile .label{color:var(--ink2);font-size:13px}.tile .value{font-size:22px;font-weight:600}
.tile .note{color:var(--ink2);font-size:12px}
section{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:14px 16px;margin-bottom:16px;overflow-x:auto}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--ink2);font-weight:600;font-size:12px;border-bottom:1px solid var(--axis)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.empty{color:var(--ink2)}
.badge{display:inline-block;border-radius:4px;padding:1px 6px;font-size:12px;font-weight:600;white-space:nowrap}
.b-good{background:var(--good);color:#fff}.b-warning{background:var(--warning);color:#0b0b0b}
.b-serious{background:var(--serious);color:#fff}.b-critical{background:var(--critical);color:#fff}
.b-neutral{border:1px solid var(--axis);color:var(--ink)}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(460px,1fr));gap:16px}
"""
STATUS_BADGE = {  # status colour always paired with an icon and a label
    "OK": ("good", "✓"), "MET": ("good", "✓"), "VERIFIED": ("good", "✓"),
    "VERIFIED_SCHEDULED_EXECUTION": ("good", "✓"), "DEGRADED": ("warning", "!"), "OPEN": ("neutral", "•"),
    "UNVERIFIED": ("warning", "?"), "SCHEDULED": ("warning", "◷"), "MANUALLY_TESTED": ("neutral", "•"),
    "CONFIGURED": ("neutral", "•"), "FAILING": ("critical", "✕"), "FAILED": ("critical", "✕"),
    "MISSED": ("critical", "✕"), "UNAVAILABLE": ("serious", "✕"), "internal": ("neutral", "•"),
    "critical": ("critical", "✕"), "high": ("serious", "!"), "medium": ("warning", "!"), "low": ("neutral", "•"),
}


def _e(x):
    return html.escape("-" if x is None else str(x))


def _badge(status):
    cls, icon = STATUS_BADGE.get(str(status), ("neutral", "•"))
    return f'<span class="badge b-{cls}">{icon} {_e(status)}</span>'


def _table(headers, rows, empty="None recorded."):
    if not rows:
        return f'<p class="empty">{_e(empty)}</p>'
    th = "".join(f'<th class="num">{_e(h[1:])}</th>' if h.startswith("#") else f"<th>{_e(h)}</th>" for h in headers)
    body = []
    for row in rows:
        tds = []
        for h, cell in zip(headers, row):
            raw = isinstance(cell, tuple) and cell[0] == "raw"
            val = cell[1] if raw else _e(cell)
            tds.append(f'<td class="num">{val}</td>' if h.startswith("#") else f"<td>{val}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    return f"<table><thead><tr>{th}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _sec(title, inner):
    return f"<section><h2>{_e(title)}</h2>{inner}</section>"


def render_html(r, *, refresh_seconds=None) -> str:
    f = r["finance"]
    la = timeutil.la_str
    tiles = [("Collected today", fmt(f["collected_today_cents"]), "verified, settled"),
             ("Collected last 7 days", fmt(f["collected_week_cents"]), "verified, settled"),
             ("Collected last 30 days", fmt(f["collected_month_cents"]), "verified, settled"),
             ("Net cash", fmt(f["net_cash_cents"]), "collected minus business expenses"),
             ("Receivables", fmt(f["receivables_cents"]), "invoiced, not cash"),
             ("Confirmed future payments", fmt(f["confirmed_future_payments_cents"]), "not cash"),
             ("Pipeline, firm basis (low)", fmt(r["pipeline_firm_low_cents"]), "not cash"),
             ("Pipeline, speculative (high)", fmt(r["pipeline_speculative_high_cents"]), "not cash")]
    tile_html = "".join(f'<div class="tile"><div class="label">{_e(a)}</div><div class="value">{_e(b)}</div>'
                        f'<div class="note">{_e(c)}</div></div>' for a, b, c in tiles)
    h = r["health"]
    parts = [
        f'<div class="banner">{"<br>".join(_e(x) for x in r["headline"])}</div>',
        f'<div class="hero"><div class="label">Collected cash, verified (all time)</div>'
        f'<div class="value">{_e(fmt(f["collected_verified_cents"]))}</div>'
        f'<div class="label">Unverified settled inflows excluded: {_e(fmt(f["settled_but_unverified_cents"]))} · '
        f'pending inflows: {_e(fmt(f["pending_inflows_cents"]))}</div></div>',
        f'<div class="tiles">{tile_html}</div>',
        _sec("Mandate targets (Article 3, baseline 2026-12-14 16:54 PST)", _table(
            ["Target", "Status", "#Actual", "#Target", "#Shortfall", "Due", "Basis"],
            [(t["label"], ("raw", _badge(t["status"])), fmt(t["actual_cents"]), fmt(t["target_cents"]), fmt(t["shortfall_cents"]),
              la(t["due_at"]), t["basis"]) for t in r["targets"]], "Targets not seeded (run: goat.py targets seed).")),
        '<div class="grid2">',
        _sec("Closest to payment", _table(["Opportunity", "Stage", "Evidence", "Next action", "Due"],
             [(f"{c['key']}: {c['title']}", c["stage"], ("raw", _badge(c["evidence"])), c["action"], la(c["due"]))
              for c in r["closest_to_payment"]], "No opportunity has reached a conversion or payment stage.")),
        _sec("Approval queue (principal decisions)", _table(["Approval", "Exact action", "Exposure", "Deadline"],
             [(a["title"], a["exact_action"], a["exposure"] or "$0", la(a["deadline"])) for a in r["approvals"]],
             "No pending approvals.")),
        "</div>",
        _sec("Action queue (ranked; tier 4 = payment-ready)", _table(["#Rank", "Type", "Item", "#Tier", "#Score", "Due"],
             [(i + 1, q["type"], f"{q.get('key') or q['id']}: {q.get('action') or q['title']}", q["tier"], q["score"], la(q.get("due")))
              for i, q in enumerate(r["queue"])], "Queue is empty.")),
        '<div class="grid2">',
        _sec("Overdue", _table(["Severity", "Item", "Since"], [(("raw", _badge(o["severity"])), o["message"], la(o["first_seen_at"]))
                                                               for o in r["overdue"]], "Nothing overdue.")),
        _sec("Deadlines (next 14 days)", _table(["Due", "Type", "Item"], [(la(d["due"]), d["type"], d["what"]) for d in r["deadlines"]],
                                                 "No deadlines in the next 14 days.")),
        _sec("Follow-ups due (7 days)", _table(["Due", "Action", "Opportunity", "Channel"],
             [(la(x["due_at"]), x["action"], x["opportunity"], x["channel"]) for x in r["followups"]], "No follow-ups due.")),
        _sec("Applications", _table(["Status", "#Count"], sorted(r["applications"]["by_status"].items()), "No applications recorded.")
             + f'<p class="sub">Submissions with valid confirmation evidence: {r["applications"]["verified_submissions"]}</p>'),
        "</div>",
        _sec("Pipeline by stage (estimates; never cash)", _table(["#Stage", "Name", "#Tier", "#Count", "#Low", "#High", "#Firm basis", "#Unvalued"],
             [(p["stage"], p["name"], p["tier"], p["n"], fmt(p["lo"]), fmt(p["hi"]), p["firm"], p["unvalued"]) for p in r["pipeline"]],
             "No active opportunities.")),
        _sec("Channels", _table(["Channel", "#Opps", "#Submitted", "Response rate", "Win rate", "#Collected"],
             [(c["channel"], c["opportunities"], c["submitted"], c["response_rate"]["value"] or c["response_rate"]["flag"],
               c["win_rate"]["value"] or c["win_rate"]["flag"], fmt(c["collected_cents"])) for c in r["channels"]], "No channel data.")),
        _sec("Experiments", _table(["Key", "Channel", "Status", "Hypothesis"],
             [(x["key"], x["channel"], x["status"], x["hypothesis"]) for x in r["experiments"]], "No experiments recorded.")),
        _sec("Open audit findings", _table(["Severity", "Category", "Finding", "Required action"],
             [(("raw", _badge(x["severity"])), x["category"], x["description"], x["required_action"]) for x in r["findings"]],
             "No open findings.")),
        _sec("Automation (status derived from heartbeats)", _table(["Job", "Status", "Schedule", "External ref", "Last scheduled success"],
             [(j["name"], ("raw", _badge(j["status"])), j["cron"], j["external_schedule_ref"], la(j["last_verified_scheduled"]))
              for j in r["jobs"]["jobs"]], "No jobs seeded.")
             + (f'<p class="sub">Missed windows: {_e(", ".join(m["job"] + " " + m["due_local"] for m in r["jobs"]["missed"]))}</p>'
                if r["jobs"]["missed"] else "")),
        _sec("System health", f"<p>{_badge(h['overall'])} integrity {_e(h['integrity_check'])} · schema {_e(h['schema_version'])} · "
             f"disk free {_e(h['disk_free_mib'])} MiB · backup "
             f"{_e((str(h['backup']['age_hours']) + 'h old, ' + ('verified' if h['backup']['verified'] else 'NOT verified') + ', ' + ('offsite' if h['backup']['offsite_ref'] else 'NOT offsite')) if h['backup'] else 'none')}"
             f"</p>" + _table(["Problem"], [(p,) for p in h["problems"]], "No problems detected.")
             + f'<p class="sub">{_e(h["connector_authentication"])}</p>'),
    ]
    meta = f'<meta http-equiv="refresh" content="{int(refresh_seconds)}">' if refresh_seconds else ""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">{meta}'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>REVENUE_HQ status</title>'
            f"<style>{CSS}</style></head><body><main><h1>REVENUE_HQ</h1>"
            f'<p class="sub">Generated {_e(r["generated_local"])} from the {_e(r["environment"])} database. Every figure comes from '
            f"recorded data; nothing is estimated as cash.</p>{''.join(parts)}</main></body></html>")


def write_reports(conn, out_dir, now=None) -> dict:
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    r = build(conn, now)
    stamp = (now or timeutil.now_utc()).strftime("%Y%m%dT%H%M%SZ")
    (out / "latest.html").write_text(render_html(r), encoding="utf-8")
    (out / "latest.json").write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
    (out / f"status_{stamp}.txt").write_text(render_text(r), encoding="utf-8")
    return {"html": str(out / "latest.html"), "json": str(out / "latest.json")}
