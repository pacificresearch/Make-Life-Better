"""Audit findings: one open row per fingerprint; repeats increment occurrences."""
from __future__ import annotations

from . import db, timeutil

SEVERITIES = ("critical", "high", "medium", "low")
RESOLUTIONS = ("corrected", "accepted", "dismissed")


def open_finding(conn, *, category, severity, description, required_action, entity_type=None, entity_id=None,
                 fingerprint=None, bypass_attempt=False, detected_by="system", now=None) -> str:
    if severity not in SEVERITIES:
        raise ValueError(f"bad severity {severity}")
    at = timeutil.iso(now) if now else timeutil.now_iso()
    fp = fingerprint or db.sha256_text(f"{category}|{entity_type}|{entity_id}|{description}")
    with db.tx(conn):
        row = conn.execute("SELECT id FROM audit_findings WHERE fingerprint = ? AND status = 'open'", (fp,)).fetchone()
        if row:
            conn.execute("UPDATE audit_findings SET occurrences = occurrences + 1, last_seen_at = ?, description = ?, "
                         "bypass_attempt = max(bypass_attempt, ?) WHERE id = ?",
                         (at, description, 1 if bypass_attempt else 0, row["id"]))
            return row["id"]
        fid = db.new_id("AF")
        conn.execute(
            "INSERT INTO audit_findings(id, fingerprint, category, severity, entity_type, entity_id, description, "
            "required_action, status, bypass_attempt, occurrences, detected_at, last_seen_at, detected_by) "
            "VALUES (?,?,?,?,?,?,?,?, 'open', ?, 1, ?, ?, ?)",
            (fid, fp, category, severity, entity_type, entity_id, description, required_action,
             1 if bypass_attempt else 0, at, at, detected_by))
        return fid


def resolve_finding(conn, finding_id, status, note, evidence_id=None):
    if status not in RESOLUTIONS:
        raise ValueError(f"resolution must be one of {RESOLUTIONS}")
    if not note:
        raise ValueError("a resolution note is required")
    with db.tx(conn):
        row = conn.execute("SELECT status FROM audit_findings WHERE id = ?", (finding_id,)).fetchone()
        if not row:
            raise db.GoatError(f"no finding {finding_id}")
        if row["status"] != "open":
            raise db.GoatError(f"finding {finding_id} is already {row['status']}")
        conn.execute("UPDATE audit_findings SET status = ?, resolved_at = ?, resolution_note = ?, resolution_evidence_id = ? "
                     "WHERE id = ?", (status, timeutil.now_iso(), note, evidence_id, finding_id))


def list_findings(conn, status="open"):
    order = "CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, detected_at"
    if status == "all":
        return conn.execute(f"SELECT * FROM audit_findings ORDER BY {order}").fetchall()
    return conn.execute(f"SELECT * FROM audit_findings WHERE status = ? ORDER BY {order}", (status,)).fetchall()
