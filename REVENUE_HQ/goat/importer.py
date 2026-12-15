"""JSON importer: idempotent upsert by "key". All-or-nothing: any error rolls back the whole file.

Permissions (and targets) are NOT importable: authority can only come from principal-confirmed commands.
Money values are decimal strings (or null). Dates are ISO-8601 (date-only = end of that day, Los Angeles).
"""
from __future__ import annotations

import json
import pathlib

from . import db, evidence, findings, ledger, money, records, timeutil
from .db import GoatError

SECTIONS = ("organizations", "contacts", "opportunities", "applications", "solicitations", "experiments", "tasks",
            "followups", "approvals", "communications", "ledger_entries")
FORBIDDEN = {"permissions": "permissions can only be created by the principal (goat.py permissions ... --principal-confirmed)",
             "financial_targets": "targets are immutable and seeded only by goat.py targets seed",
             "audit_findings": "findings are produced by the audit, not imported",
             "scheduled_jobs": "jobs are seeded by run-window/schedule commands"}
KNOWN = {
    "organizations": {"key", "name", "kind", "website", "notes"},
    "contacts": {"key", "organization_key", "name", "title", "email", "phone", "notes"},
    "opportunities": {"key", "organization_key", "channel", "title", "description", "stage", "status", "source", "source_url",
                      "verified_on", "gross_value_low", "gross_value_high", "currency", "value_basis", "recurring",
                      "payment_trigger", "expected_payment_date", "deadline", "next_action", "next_action_due",
                      "followup_date", "remaining_obstacle", "required_authorization", "personal_minutes",
                      "capital_exposure", "evidence", "p_conversion", "p_collection", "downside_risk", "direct_cost",
                      "pursuit_cost", "financial_outcome"},
    "applications": {"key", "opportunity_key", "employer", "title", "req_id", "status", "submitted_at", "evidence", "notes"},
    "tasks": {"key", "opportunity_key", "action", "status", "priority", "due_at", "requires_authorization", "expected_impact",
              "personal_minutes", "completion_conditions", "evidence_ref", "kind", "payment_trigger", "max_retries"},
    "followups": {"key", "opportunity_key", "due_at", "action", "channel", "status"},
    "approvals": {"key", "title", "exact_action", "recipient", "materials_path", "expected_benefit", "exposure", "risks",
                  "deadline", "execution_steps", "status", "opportunity_key", "action_type"},
    "communications": {"key", "opportunity_key", "direction", "channel", "counterparty", "subject", "status", "occurred_at",
                       "evidence", "contact_key"},
    "solicitations": {"key", "notice_id", "solicitation_number", "title", "agency", "naics", "set_aside", "response_deadline",
                      "url", "status", "decision", "decision_reason", "opportunity_key", "notice_type", "ceiling"},
    "experiments": {"key", "channel", "hypothesis", "intervention", "start_date", "sample_size", "evaluation_period_days",
                    "cost", "status", "dimension", "conversions", "collected", "decision", "next_experiment"},
    "ledger_entries": {"key", "kind", "amount", "currency", "occurred_at", "settlement_status", "settled_at", "counterparty",
                       "description", "external_ref", "basis", "recurring", "agreement_key", "opportunity_key", "evidence"},
}
SOLICITATION_STATUS = {"active": "open", "open": "open", "archived": "closed", "inactive": "closed", "closed": "closed",
                       "awarded": "awarded", "cancelled": "cancelled", "canceled": "cancelled", "unknown": "unknown"}
DECISIONS = {"bid": "bid", "no_bid": "no_bid", "no-bid": "no_bid", "nobid": "no_bid", "pass": "no_bid", "undecided": "undecided",
             "monitor": "monitor", "watch": "monitor"}
PRIORITY_WORDS = {"critical": 95, "urgent": 90, "high": 80, "medium": 50, "normal": 50, "low": 20}
TASK_STATUS_ALIASES = {"done": "completed", "complete": "completed", "todo": "pending", "open": "pending",
                       "ready": "pending", "waiting": "blocked"}


class ImportFailed(GoatError):
    def __init__(self, errors):
        super().__init__(f"{len(errors)} error(s); nothing was imported:\n  " + "\n  ".join(errors))
        self.errors = errors


def _iso(v, field):
    try:
        return timeutil.iso(v)
    except (ValueError, TypeError) as e:
        raise GoatError(f"{field}: not an ISO-8601 date/time: {v!r}") from e


def _cents(v, currency, field):
    try:
        return money.to_minor(v, currency or "USD")
    except money.MoneyError as e:
        raise GoatError(f"{field}: {e}") from e


def _ref(conn, table, key, field):
    if key in (None, ""):
        return None
    r = conn.execute(f"SELECT id FROM {table} WHERE key = ?", (key,)).fetchone()
    if not r:
        raise GoatError(f"{field}: unknown key {key!r} (must exist in the database or earlier in this file)")
    return r["id"]


def _evidence_list(conn, items, owner_key, *, source, entity_type=None, entity_id=None, is_test=0):
    if items is None:
        return []
    if isinstance(items, dict):
        items = [items]
    ids = []
    for i, ev in enumerate(items):
        if not isinstance(ev, dict):
            raise GoatError(f"evidence[{i}] must be an object")
        kind = evidence.normalize_kind(ev.get("kind") or "other")
        digest = db.sha256_text("|".join([kind, str(ev.get("uri")), str(ev.get("path"))]))[:16]
        k = f"{owner_key}:ev:{digest}"
        ids.append(evidence.record_evidence(conn, kind=kind, source=source, uri=ev.get("uri"), path=ev.get("path"),
                                            sha256=ev.get("sha256"), description=ev.get("description"),
                                            captured_at=ev.get("captured_at"), claim=ev.get("claim"),
                                            entity_type=entity_type, entity_id=entity_id, key=k, is_test=is_test))
    return ids


def _link_evidence(conn, ids, entity_type, entity_id):
    for i in ids:
        conn.execute("UPDATE evidence SET entity_type = ?, entity_id = ? WHERE id = ? AND entity_id IS NULL",
                     (entity_type, entity_id, i))


def _default(v, d):
    return d if v is None else v


def _bool(v):
    if isinstance(v, bool):
        return 1 if v else 0
    if v in (None, "", 0, "0", "false", "False", "no"):
        return 0
    return 1


def _int(v, field):
    if v in (None, ""):
        return None
    if isinstance(v, bool):
        raise GoatError(f"{field}: expected an integer")
    try:
        return int(str(v).strip())
    except ValueError as e:
        raise GoatError(f"{field}: expected an integer, got {v!r}") from e


def import_data(conn, data: dict, *, source="import-json", dry_run=False, is_test=0) -> dict:
    if not isinstance(data, dict):
        raise ImportFailed(["top level must be a JSON object"])
    bad = [k for k in data if k in FORBIDDEN]
    if bad:
        findings.open_finding(conn, category="authority_bypass_attempt", severity="critical",
                              description=f"import file tried to write {', '.join(bad)} (source {source})",
                              required_action="Permissions/targets are never imported; investigate the file's origin.",
                              bypass_attempt=True, detected_by="importer")
        raise ImportFailed([f"section '{k}' is not importable: {FORBIDDEN[k]}" for k in bad])
    unknown = [k for k in data if k not in SECTIONS and not k.startswith("_")]
    if unknown:
        raise ImportFailed([f"unknown section {k!r}; allowed: {', '.join(SECTIONS)}" for k in unknown])
    errors, warnings = [], []
    stats = {s: {"created": 0, "updated": 0, "unchanged": 0} for s in SECTIONS if s in data}
    conn.execute("BEGIN IMMEDIATE")
    try:
        for section in SECTIONS:
            for i, rec in enumerate(data.get(section) or []):
                where = f"{section}[{i}]" + (f" key={rec.get('key')!r}" if isinstance(rec, dict) else "")
                try:
                    if not isinstance(rec, dict) or not rec.get("key"):
                        raise GoatError("record must be an object with a non-empty 'key'")
                    extra = set(rec) - KNOWN[section]
                    if extra:
                        warnings.append(f"{where}: ignored unknown fields {sorted(extra)}")
                    action = _import_one(conn, section, rec, source, is_test)
                    stats[section][action] += 1
                except (GoatError, ValueError, TypeError, KeyError) as e:
                    errors.append(f"{where}: {e}")
                except Exception as e:  # sqlite constraint etc.
                    errors.append(f"{where}: {type(e).__name__}: {e}")
        if errors:
            raise ImportFailed(errors)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if dry_run:
        conn.execute("ROLLBACK")
    else:
        conn.execute("COMMIT")
    return {"stats": stats, "warnings": warnings, "dry_run": dry_run}


def import_file(conn, path, *, dry_run=False, is_test=0) -> dict:
    p = pathlib.Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ImportFailed([f"{p.name}: invalid JSON: {e}"])
    return import_data(conn, data, source=f"import-json:{p.name}", dry_run=dry_run, is_test=is_test)


def _import_one(conn, section, r, source, is_test):
    key = r["key"]
    if section == "organizations":
        if not r.get("name"):
            raise GoatError("name is required")
        return records.save_simple(conn, "organizations", key, {k: r.get(k) for k in ("name", "kind", "website", "notes")},
                                   id_prefix="ORG", is_test=is_test)[1]
    if section == "contacts":
        if not r.get("name"):
            raise GoatError("name is required")
        f = {k: r.get(k) for k in ("name", "title", "email", "phone", "notes")}
        f["organization_id"] = _ref(conn, "organizations", r.get("organization_key"), "organization_key")
        return records.save_simple(conn, "contacts", key, f, id_prefix="CON", is_test=is_test)[1]
    if section == "opportunities":
        cur = (r.get("currency") or "USD").upper()
        for req in ("channel", "title"):
            if not r.get(req):
                raise GoatError(f"{req} is required")
        basis = (r.get("value_basis") or "UNKNOWN").upper()
        if basis not in ("VERIFIED", "OBSERVED", "ESTIMATED", "SPECULATIVE", "UNKNOWN"):
            raise GoatError(f"value_basis {r.get('value_basis')!r} not in VERIFIED/OBSERVED/ESTIMATED/SPECULATIVE/UNKNOWN")
        risk = r.get("downside_risk")
        if risk is not None and risk not in ("low", "medium", "high"):
            raise GoatError("downside_risk must be low, medium or high")
        f = {
            "organization_id": _ref(conn, "organizations", r.get("organization_key"), "organization_key"),
            "channel": r["channel"], "title": r["title"], "description": r.get("description"),
            "stage": records.validate_stage(r.get("stage", 1)), "status": records.normalize_opp_status(r.get("status")),
            "source": r.get("source"), "source_url": r.get("source_url"), "verified_on": _iso(r.get("verified_on"), "verified_on"),
            "gross_value_low_cents": _cents(r.get("gross_value_low"), cur, "gross_value_low"),
            "gross_value_high_cents": _cents(r.get("gross_value_high"), cur, "gross_value_high"),
            "currency": cur, "value_basis": basis, "recurring": _bool(r.get("recurring")),
            "payment_trigger": r.get("payment_trigger"),
            "expected_payment_date": _iso(r.get("expected_payment_date"), "expected_payment_date"),
            "deadline": _iso(r.get("deadline"), "deadline"), "next_action": r.get("next_action"),
            "next_action_due": _iso(r.get("next_action_due"), "next_action_due"),
            "followup_date": _iso(r.get("followup_date"), "followup_date"), "remaining_obstacle": r.get("remaining_obstacle"),
            "required_authorization": r.get("required_authorization"),
            "personal_minutes": _int(r.get("personal_minutes"), "personal_minutes"),
            "capital_exposure_cents": _cents(r.get("capital_exposure"), cur, "capital_exposure"),
            "p_conversion": r.get("p_conversion"), "p_collection": r.get("p_collection"), "downside_risk": risk,
            "direct_cost_cents": _cents(r.get("direct_cost"), cur, "direct_cost"),
            "pursuit_cost_cents": _cents(r.get("pursuit_cost"), cur, "pursuit_cost"),
            "financial_outcome": r.get("financial_outcome"),
        }
        oid, action = records.save_opportunity(conn, key, f, reason=source, is_test=is_test)
        ev = _evidence_list(conn, r.get("evidence"), key, source=source, entity_type="opportunity", entity_id=oid, is_test=is_test)
        _link_evidence(conn, ev, "opportunity", oid)
        return action
    if section == "applications":
        for req in ("employer", "title"):
            if not r.get(req):
                raise GoatError(f"{req} is required")
        status = records.normalize_app_status(r.get("status"))
        ev = _evidence_list(conn, r.get("evidence"), key, source=source, is_test=is_test)
        conf = None
        if ev:
            kinds = {row["id"]: row["kind"] for row in conn.execute(
                f"SELECT id, kind FROM evidence WHERE id IN ({','.join('?' * len(ev))})", ev)}
            conf = next((i for i in ev if kinds[i] in ("submission_confirmation", "portal_record")), ev[0])
        f = {"opportunity_id": _ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
             "employer": r["employer"], "title": r["title"], "req_id": r.get("req_id"), "status": status,
             "submitted_at": _iso(r.get("submitted_at"), "submitted_at"), "confirmation_evidence_id": conf,
             "notes": r.get("notes")}
        existing = conn.execute("SELECT confirmation_evidence_id FROM applications WHERE key = ?", (key,)).fetchone()
        if existing and existing["confirmation_evidence_id"] and conf is None:
            f["confirmation_evidence_id"] = existing["confirmation_evidence_id"]
        aid, action = records.save_application(conn, key, f, is_test=is_test)
        _link_evidence(conn, ev, "application", aid)
        return action
    if section == "solicitations":
        if not r.get("title"):
            raise GoatError("title is required")
        st = SOLICITATION_STATUS.get(str(r.get("status") or "open").lower())
        if not st:
            raise GoatError(f"unknown solicitation status {r.get('status')!r}; allowed: {sorted(set(SOLICITATION_STATUS))}")
        dec = DECISIONS.get(str(r.get("decision") or "undecided").lower().replace(" ", "_"))
        if not dec:
            raise GoatError(f"unknown decision {r.get('decision')!r}; allowed: bid, no_bid, undecided, monitor")
        f = {k: r.get(k) for k in ("notice_id", "solicitation_number", "title", "agency", "naics", "set_aside", "url",
                                   "decision_reason", "notice_type")}
        f.update(status=st, decision=dec, response_deadline=_iso(r.get("response_deadline"), "response_deadline"),
                 opportunity_id=_ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
                 ceiling_cents=_cents(r.get("ceiling"), "USD", "ceiling"))
        if f["naics"] is not None:
            f["naics"] = str(f["naics"])
        return records.save_simple(conn, "solicitations", key, f, id_prefix="SOL", is_test=is_test)[1]
    if section == "experiments":
        for req in ("channel", "hypothesis", "intervention"):
            if not r.get(req):
                raise GoatError(f"{req} is required")
        st = r.get("status") or "planned"
        if st not in ("planned", "running", "evaluating", "succeeded", "failed", "inconclusive", "stopped"):
            raise GoatError(f"unknown experiment status {st!r}")
        f = {"channel": r["channel"], "hypothesis": r["hypothesis"], "intervention": r["intervention"],
             "dimension": r.get("dimension") or "other", "start_date": _iso(r.get("start_date"), "start_date"),
             "sample_size": _int(r.get("sample_size"), "sample_size"),
             "evaluation_period_days": _int(r.get("evaluation_period_days"), "evaluation_period_days"),
             "cost_cents": _cents(r.get("cost"), "USD", "cost"), "conversions": _int(r.get("conversions"), "conversions"),
             "collected_cents": _cents(r.get("collected"), "USD", "collected"), "status": st, "decision": r.get("decision"),
             "next_experiment": r.get("next_experiment"),
             "signature": records.experiment_signature(r["channel"], r["intervention"])}
        return records.save_simple(conn, "experiments", key, f, id_prefix="EXP", is_test=is_test)[1]
    if section == "tasks":
        if not r.get("action"):
            raise GoatError("action is required")
        raw = str(r.get("status") or "pending").strip().lower()
        raw = TASK_STATUS_ALIASES.get(raw, raw)
        kind = r.get("kind") or "immediate"
        if raw in records.TASK_KINDS:
            kind, status = raw, "pending"
        elif raw in records.TASK_STATUSES:
            status = raw
        else:
            raise GoatError(f"unknown task status {r.get('status')!r}; allowed: {records.TASK_STATUSES + records.TASK_KINDS}")
        pr = r.get("priority", 50)
        pr = PRIORITY_WORDS.get(str(pr).lower(), pr)
        impact_cents, impact_note = None, None
        if r.get("expected_impact") not in (None, ""):
            try:
                impact_cents = money.to_minor(r["expected_impact"])
            except money.MoneyError:
                impact_note = str(r["expected_impact"])
        ev_id = None
        if r.get("evidence_ref"):
            ref = str(r["evidence_ref"])
            existing = conn.execute("SELECT id FROM evidence WHERE id = ? OR key = ?", (ref, ref)).fetchone()
            if existing:
                ev_id = existing["id"]
            else:
                is_uri = "://" in ref or ref.split(":", 1)[0] in ("gmail", "outlook", "gcal", "drive", "sam.gov")
                ev_id = evidence.record_evidence(conn, kind="other", source=source, uri=ref if is_uri else None,
                                                 path=None if is_uri else ref, key=f"{key}:evref", is_test=is_test)
        if status == "completed" and not ev_id:
            raise GoatError("completed task requires evidence_ref")
        return records.add_task(conn, key=key, action=r["action"], kind=kind, status=status, priority=_int(pr, "priority"),
                                due_at=_iso(r.get("due_at"), "due_at"),
                                opportunity_id=_ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
                                requires_authorization=r.get("requires_authorization"), expected_impact_cents=impact_cents,
                                expected_impact_note=impact_note, personal_minutes=_int(r.get("personal_minutes"), "personal_minutes"),
                                completion_conditions=r.get("completion_conditions"), evidence_ref=ev_id,
                                payment_trigger=_bool(r.get("payment_trigger")), max_retries=_default(_int(r.get("max_retries"), "max_retries"), 3),
                                is_test=is_test)[1]
    if section == "followups":
        st = r.get("status") or "pending"
        if st not in ("pending", "done", "cancelled"):
            raise GoatError(f"unknown follow-up status {st!r}")
        f = {"opportunity_id": _ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
             "due_at": _iso(r.get("due_at"), "due_at"), "action": r.get("action"), "channel": r.get("channel"), "status": st}
        return records.save_followup(conn, key, f, is_test=is_test)[1]
    if section == "approvals":
        for req in ("title", "exact_action"):
            if not r.get(req):
                raise GoatError(f"{req} is required")
        exposure_cents = 0
        if r.get("exposure") not in (None, ""):
            try:
                exposure_cents = money.to_minor(r["exposure"]) or 0
            except money.MoneyError:
                exposure_cents = 0  # free text: the granted permission's exposure ceiling stays $0
        f = {k: r.get(k) for k in ("title", "exact_action", "recipient", "materials_path", "expected_benefit", "risks",
                                   "execution_steps")}
        f.update(exposure=None if r.get("exposure") is None else str(r.get("exposure")), exposure_cents=exposure_cents,
                 deadline=_iso(r.get("deadline"), "deadline"), status=r.get("status") or "pending",
                 opportunity_id=_ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"))
        if r.get("action_type"):
            f["action_type"] = r["action_type"]
        return records.save_approval(conn, key, f)[1]
    if section == "communications":
        if r.get("direction") not in ("inbound", "outbound"):
            raise GoatError("direction must be inbound or outbound")
        st = r.get("status")
        if st not in ("draft", "approval_required", "authorized", "sent", "received", "failed", "cancelled"):
            raise GoatError(f"unknown communication status {st!r}")
        ev = _evidence_list(conn, r.get("evidence"), key, source=source, is_test=is_test)
        f = {"opportunity_id": _ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
             "contact_id": _ref(conn, "contacts", r.get("contact_key"), "contact_key"), "direction": r["direction"],
             "channel": r.get("channel") or "email", "counterparty": r.get("counterparty"), "subject": r.get("subject"),
             "status": st, "occurred_at": _iso(r.get("occurred_at"), "occurred_at"), "evidence_id": ev[0] if ev else None}
        existing = conn.execute("SELECT evidence_id FROM communications WHERE key = ?", (key,)).fetchone()
        if existing and existing["evidence_id"] and not ev:
            f["evidence_id"] = existing["evidence_id"]
        cid, action = records.save_communication(conn, key, f, is_test=is_test)
        _link_evidence(conn, ev, "communication", cid)
        return action
    if section == "ledger_entries":
        cur = (r.get("currency") or "USD").upper()
        ev = _evidence_list(conn, r.get("evidence"), key, source=source, is_test=is_test)
        existing = conn.execute("SELECT * FROM ledger_entries WHERE key = ?", (key,)).fetchone()
        status = r.get("settlement_status") or "pending"
        if existing:
            if existing["settlement_status"] == "pending" and status == "settled":
                ledger.settle(conn, existing["id"], evidence_id=ev[0] if ev else None, settled_at=r.get("settled_at"))
                return "updated"
            if existing["settlement_status"] == "pending" and status == "failed":
                ledger.fail(conn, existing["id"])
                return "updated"
        lid = ledger.record_entry(conn, key=key, kind=r.get("kind"), amount=r.get("amount"), currency=cur,
                                  occurred_at=r.get("occurred_at"), settlement_status=status, settled_at=r.get("settled_at"),
                                  counterparty=r.get("counterparty"), description=r.get("description"),
                                  evidence_id=ev[0] if ev else None, external_ref=r.get("external_ref"),
                                  basis=r.get("basis") or "UNKNOWN", recurring=_bool(r.get("recurring")),
                                  agreement_id=_ref(conn, "agreements", r.get("agreement_key"), "agreement_key"),
                                  opportunity_id=_ref(conn, "opportunities", r.get("opportunity_key"), "opportunity_key"),
                                  source_type="import", is_test=is_test)
        _link_evidence(conn, ev, "ledger_entry", lid)
        return "unchanged" if existing else "created"
    raise GoatError(f"unsupported section {section}")
