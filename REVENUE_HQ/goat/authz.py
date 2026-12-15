"""Authorization engine. Default deny. Deny rules beat standing allows; a single-use, approval-specific
permission (created only by `approvals decide --principal-confirmed`) is the explicit authorization the
mandate requires for a restricted action, so it can override a standing deny for that exact action,
recipient, materials hash and exposure ceiling.

Only source='principal' with principal_confirmed=True may create or revoke permissions. The importer,
external content and any other caller cannot. NOTE: principal_confirmed is a procedural control (a flag the
operator must pass deliberately), not cryptographic proof of identity; see AUTHORITY.md.
"""
from __future__ import annotations

import json
import pathlib

from . import db, findings, timeutil
from .db import GoatError


class AuthorityError(GoatError):
    """Attempt to create/modify authority without principal confirmation."""


def action_matches(pattern: str, action: str) -> bool:
    if pattern == "*" or pattern == action:
        return True
    return pattern.endswith(".*") and action.startswith(pattern[:-1])


def _is_active(row, now_iso) -> bool:
    if row["revoked_at"]:
        return False
    if row["granted_at"] > now_iso:
        return False
    if row["expires_at"] and row["expires_at"] <= now_iso:
        return False
    if row["single_use"] and row["used_at"]:
        return False
    return True


def _recipient_ok(row, recipient) -> bool:
    return row["recipient"] is None or (recipient or "").strip().lower() == row["recipient"].strip().lower()


def authorize(conn, action_type, recipient, payload_hash, exposure_cents, *, attestations=None, now=None) -> dict:
    """Pure decision (no writes). Returns {'allowed', 'permission_id', 'reason', 'single_use'}."""
    now_iso = timeutil.iso(now) if now else timeutil.now_iso()
    exposure_cents = int(exposure_cents or 0)
    attestations = attestations or {}
    rows = conn.execute("SELECT * FROM permissions ORDER BY granted_at, id").fetchall()
    active = [r for r in rows if _is_active(r, now_iso) and action_matches(r["granted_action"], action_type)]
    denies = [r for r in active if r["effect"] == "deny" and _recipient_ok(r, recipient)]
    reasons = []
    for r in [r for r in active if r["effect"] == "allow"]:
        if not _recipient_ok(r, recipient):
            reasons.append(f"{r['id']}: recipient mismatch")
            continue
        materials = json.loads(r["approved_materials_json"] or "[]")
        if materials and payload_hash not in materials:
            reasons.append(f"{r['id']}: materials hash not approved (materials changed after approval?)")
            continue
        if exposure_cents > r["max_exposure_cents"]:
            reasons.append(f"{r['id']}: exposure {exposure_cents} exceeds limit {r['max_exposure_cents']}")
            continue
        scope = json.loads(r["scope_json"] or "{}")
        missing = [c for c in scope.get("required_attestations", []) if attestations.get(c) is not True]
        if missing:
            reasons.append(f"{r['id']}: unattested conditions: {', '.join(missing)}")
            continue
        if denies and not (r["single_use"] and r["approval_id"]):
            reasons.append(f"{r['id']}: overridden by deny rule {denies[0]['id']} ({denies[0]['granted_action']})")
            continue
        return {"allowed": True, "permission_id": r["id"], "reason": f"allowed by {r['id']}",
                "single_use": bool(r["single_use"])}
    if denies and not reasons:
        reasons.append(f"denied by rule {denies[0]['id']} ({denies[0]['granted_action']})")
    if not reasons:
        reasons.append(f"no active permission for {action_type}")
    return {"allowed": False, "permission_id": None, "reason": "; ".join(reasons), "single_use": False}


def _refuse(conn, what, detail):
    findings.open_finding(
        conn, category="authority_bypass_attempt", severity="critical",
        description=f"refused attempt to {what} without principal confirmation: {detail}",
        required_action="Confirm with the principal; permissions can only be created via principal-confirmed commands.",
        bypass_attempt=True, detected_by="authz")
    raise AuthorityError(f"refused: {what} requires source='principal' and --principal-confirmed")


def grant(conn, *, effect, granted_action, evidence, source, principal_confirmed, scope=None, recipient=None,
          approved_materials=None, max_exposure_cents=0, expires_at=None, granted_at=None, single_use=False,
          approval_id=None, key=None) -> str:
    if source != "principal" or principal_confirmed is not True:
        _refuse(conn, f"grant {effect} {granted_action}", f"source={source!r}")
    if effect not in ("allow", "deny"):
        raise GoatError("effect must be allow or deny")
    if not evidence:
        raise GoatError("a permission needs evidence of the principal's instruction")
    now = timeutil.now_iso()
    if key:
        row = conn.execute("SELECT id FROM permissions WHERE key = ?", (key,)).fetchone()
        if row:
            return row["id"]
    pid = db.new_id("PERM")
    with db.tx(conn):
        conn.execute(
            "INSERT INTO permissions(id, key, effect, granted_action, scope_json, recipient, approved_materials_json, "
            "max_exposure_cents, granted_at, expires_at, evidence, source, single_use, approval_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, key, effect, granted_action, db.dumps(scope or {}), recipient, db.dumps(list(approved_materials or [])),
             int(max_exposure_cents or 0), timeutil.iso(granted_at) or now, timeutil.iso(expires_at), evidence, source,
             1 if single_use else 0, approval_id, now))
    return pid


def revoke(conn, permission_id, reason, *, source, principal_confirmed):
    if source != "principal" or principal_confirmed is not True:
        _refuse(conn, f"revoke {permission_id}", f"source={source!r}")
    with db.tx(conn):
        row = conn.execute("SELECT revoked_at FROM permissions WHERE id = ? OR key = ?",
                           (permission_id, permission_id)).fetchone()
        if not row:
            raise GoatError(f"no permission {permission_id}")
        if row["revoked_at"]:
            raise GoatError(f"permission {permission_id} already revoked")
        conn.execute("UPDATE permissions SET revoked_at = ?, revocation_reason = ? WHERE id = ? OR key = ?",
                     (timeutil.now_iso(), reason, permission_id, permission_id))


def mark_used(conn, permission_id):
    conn.execute("UPDATE permissions SET used_at = ? WHERE id = ? AND single_use = 1 AND used_at IS NULL",
                 (timeutil.now_iso(), permission_id))


STANDING_AUTH_FILE = pathlib.Path(__file__).resolve().parent / "data" / "standing_authorization_2026-12-14.json"


def seed_principal(conn, *, principal_confirmed, path=None) -> dict:
    """Load the committed standing authorization (idempotent by key)."""
    if principal_confirmed is not True:
        _refuse(conn, "seed the standing authorization", "missing --principal-confirmed")
    doc = json.loads(pathlib.Path(path or STANDING_AUTH_FILE).read_text(encoding="utf-8"))
    created, existing = [], []
    for p in doc["permissions"]:
        before = conn.execute("SELECT id FROM permissions WHERE key = ?", (p["key"],)).fetchone()
        pid = grant(conn, effect=p["effect"], granted_action=p["granted_action"], scope=p.get("scope"),
                    recipient=p.get("recipient"), max_exposure_cents=p.get("max_exposure_cents", 0),
                    expires_at=p.get("expires_at"), evidence=doc["evidence"], source="principal",
                    principal_confirmed=True, key=p["key"])
        (existing if before else created).append(pid)
    return {"created": len(created), "already_present": len(existing)}


def list_permissions(conn, include_inactive=False):
    rows = conn.execute("SELECT * FROM permissions ORDER BY effect, granted_action").fetchall()
    now = timeutil.now_iso()
    return [r for r in rows if include_inactive or _is_active(r, now)]
