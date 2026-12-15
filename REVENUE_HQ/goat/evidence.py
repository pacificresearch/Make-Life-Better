"""Evidence records and claim support.

Structural truth: the artifact exists and is intact (file present + sha256 matches, or a well-formed
reference into an authoritative record system). Structural truth is NOT financial truth: it proves a
record exists, not that the money or event it describes is real. `independently_verified` is only set
by an explicit human/auditor command (`goat.py evidence verify`).
"""
from __future__ import annotations

import pathlib

from . import db, timeutil
from .db import GoatError

KINDS = ("document", "draft", "sent_message", "submission_confirmation", "portal_record", "calendar_invite",
         "interview_invitation", "executed_agreement", "documented_acceptance", "invoice_record", "settlement_record",
         "execution_log", "config", "email_thread", "web_page", "screenshot", "principal_instruction", "other")
KIND_ALIASES = {
    "email": "email_thread", "gmail": "email_thread", "outlook": "email_thread", "email_message": "email_thread",
    "confirmation": "submission_confirmation", "confirmation_email": "submission_confirmation",
    "application_confirmation": "submission_confirmation", "submission": "submission_confirmation",
    "portal": "portal_record", "sam": "portal_record", "sam_notice": "portal_record", "sam_gov": "portal_record",
    "calendar": "calendar_invite", "calendar_event": "calendar_invite", "invite": "calendar_invite",
    "interview": "interview_invitation", "web": "web_page", "url": "web_page", "webpage": "web_page", "link": "web_page",
    "job_posting": "web_page", "posting": "web_page", "file": "document", "doc": "document", "drive": "document",
    "drive_file": "document", "log": "execution_log", "contract": "executed_agreement", "agreement": "executed_agreement",
    "acceptance": "documented_acceptance", "invoice": "invoice_record", "payment": "settlement_record",
    "receipt": "settlement_record", "bank_record": "settlement_record", "settlement": "settlement_record",
    "sent": "sent_message", "sent_email": "sent_message", "message": "sent_message", "instruction": "principal_instruction",
    "image": "screenshot",
}
CLAIM_REQUIREMENTS = {
    "drafted": ("document", "draft"),
    "submitted": ("submission_confirmation", "portal_record"),
    "contacted": ("sent_message", "email_thread"),
    "interview": ("interview_invitation", "calendar_invite"),
    "contract_secured": ("executed_agreement", "documented_acceptance"),
    "invoiced": ("invoice_record",),
    "paid": ("settlement_record",),
    "automation_operational": ("execution_log",),
    "received": ("email_thread", "portal_record", "interview_invitation", "calendar_invite"),
}
# URI-only evidence is structurally acceptable only when it points into an authoritative record system.
AUTHORITATIVE_URI_PREFIXES = (
    "gmail:", "outlook:", "gcal:", "google_calendar:", "drive:", "sam.gov:", "samgov:",
    "https://mail.google.com/", "https://drive.google.com/", "https://docs.google.com/",
    "https://calendar.google.com/", "https://sam.gov/", "https://api.sam.gov/",
    "https://outlook.office.com/", "https://outlook.office365.com/", "https://outlook.live.com/",
)
OK_STATUSES = ("structural_ok", "independently_verified")


class EvidenceError(GoatError):
    pass


def normalize_kind(kind: str) -> str:
    k = (kind or "").strip().lower().replace("-", "_").replace(" ", "_")
    k = KIND_ALIASES.get(k, k)
    if k not in KINDS:
        raise EvidenceError(f"unknown evidence kind {kind!r}; allowed: {', '.join(KINDS)}")
    return k


def resolve_path(path) -> pathlib.Path:
    p = pathlib.Path(path)
    return p if p.is_absolute() else (db.ROOT / p)


def _structural(uri, path, stored_sha):
    """Return (status, note, actual_sha) for the artifact as it exists now."""
    if path:
        p = resolve_path(path)
        try:
            p.resolve().relative_to(db.ROOT.resolve())
            inside = True
        except ValueError:
            inside = False
        if not pathlib.Path(path).is_absolute() and not inside:
            return "broken", "relative path escapes REVENUE_HQ", None
        if not p.is_file():
            return "broken", f"file not found: {path}", None
        actual = db.sha256_file(p)
        if stored_sha and stored_sha != actual:
            return "broken", "sha256 mismatch: file changed after capture", actual
        note = "file present, sha256 matches" + ("" if inside else " (outside REVENUE_HQ: not included in backups)")
        return "structural_ok", note, actual
    if uri:
        if uri.lower().startswith(AUTHORITATIVE_URI_PREFIXES):
            return "structural_ok", "reference into authoritative record system (not fetched by python)", None
        return "unverified", "URI outside the authoritative-source list; capture a file or verify independently", None
    return "broken", "no uri or path", None


def record_evidence(conn, *, kind, source, uri=None, path=None, sha256=None, description=None, captured_at=None,
                    claim=None, entity_type=None, entity_id=None, key=None, is_test=0) -> str:
    kind = normalize_kind(kind)
    if not uri and not path:
        raise EvidenceError("evidence needs a uri or a path")
    if claim is not None and claim not in CLAIM_REQUIREMENTS and claim not in ("verified", "other"):
        raise EvidenceError(f"unknown claim {claim!r}")
    if key:
        row = conn.execute("SELECT id FROM evidence WHERE key = ?", (key,)).fetchone()
        if row:
            return row["id"]
    status, note, actual = _structural(uri, path, sha256)
    stored_sha = sha256 or actual
    now = timeutil.now_iso()
    eid = db.new_id("EV")
    with db.tx(conn):
        conn.execute(
            "INSERT INTO evidence(id, key, kind, claim, entity_type, entity_id, uri, path, sha256, description, captured_at, "
            "source, status, validated_at, validation_note, is_test, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, key, kind, claim, entity_type, entity_id, uri, str(path) if path else None, stored_sha, description,
             timeutil.iso(captured_at) or now, source, status, now, note, is_test, now))
    return eid


def validate(conn, evidence_id) -> str:
    row = conn.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
    if not row:
        raise EvidenceError(f"no evidence {evidence_id}")
    status, note, actual = _structural(row["uri"], row["path"], row["sha256"])
    if status == "structural_ok" and row["status"] == "independently_verified":
        status = "independently_verified"
    with db.tx(conn):
        conn.execute("UPDATE evidence SET status = ?, validated_at = ?, validation_note = ?, "
                     "sha256 = COALESCE(sha256, ?) WHERE id = ?",
                     (status, timeutil.now_iso(), note, actual, evidence_id))
    return status


def validate_all(conn) -> dict:
    counts = {"structural_ok": 0, "broken": 0, "unverified": 0, "independently_verified": 0}
    broken = []
    for r in conn.execute("SELECT id FROM evidence ORDER BY created_at").fetchall():
        st = validate(conn, r["id"])
        counts[st] += 1
        if st == "broken":
            broken.append(r["id"])
    return {"counts": counts, "broken": broken}


def mark_independently_verified(conn, evidence_id, verified_by, note):
    if not verified_by or not note:
        raise EvidenceError("independent verification needs --by and --note")
    st = validate(conn, evidence_id)
    if st not in OK_STATUSES:
        raise EvidenceError(f"evidence {evidence_id} is {st}; fix it before independent verification")
    with db.tx(conn):
        conn.execute("UPDATE evidence SET status = 'independently_verified', verified_by = ?, validated_at = ?, "
                     "validation_note = ? WHERE id = ?", (verified_by, timeutil.now_iso(), note, evidence_id))


def claim_support(conn, claim, evidence_id) -> tuple[str, str]:
    """('VERIFIED', 'structural'|'independent') or ('UNVERIFIED', reason)."""
    if claim not in CLAIM_REQUIREMENTS:
        raise EvidenceError(f"unknown claim {claim}")
    if not evidence_id:
        return "UNVERIFIED", "no evidence"
    row = conn.execute("SELECT kind, status FROM evidence WHERE id = ?", (evidence_id,)).fetchone()
    if not row:
        return "UNVERIFIED", f"evidence {evidence_id} not found"
    if row["kind"] not in CLAIM_REQUIREMENTS[claim]:
        return "UNVERIFIED", f"evidence kind {row['kind']} does not prove '{claim}' (needs {'/'.join(CLAIM_REQUIREMENTS[claim])})"
    if row["status"] not in OK_STATUSES:
        return "UNVERIFIED", f"evidence is {row['status']}"
    return "VERIFIED", ("independent" if row["status"] == "independently_verified" else "structural")


def kinds_support(conn, evidence_ids, kinds) -> tuple[str, str | None]:
    """VERIFIED if any of evidence_ids is of an allowed kind and structurally OK."""
    ids = [i for i in evidence_ids if i]
    if not ids:
        return "UNVERIFIED", None
    q = ",".join("?" * len(ids))
    for r in conn.execute(f"SELECT id, kind, status FROM evidence WHERE id IN ({q})", ids):
        if r["kind"] in kinds and r["status"] in OK_STATUSES:
            return "VERIFIED", r["id"]
    return "UNVERIFIED", None
