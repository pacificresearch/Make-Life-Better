"""Shared test scaffolding. Every test uses a temporary database stamped environment='test'."""
from __future__ import annotations

import datetime as _dt
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from goat import db, evidence, records, scheduler, timeutil  # noqa: E402

NOW = timeutil.parse_when("2026-12-20T12:00:00-08:00")

ALL_ATTESTATIONS = ["meets_minimum_qualifications", "position_currently_active", "employer_legitimate", "destination_legitimate",
                    "representations_truthful", "approved_professional_information_only", "role_compatible_with_known_preferences",
                    "no_application_fee", "no_unusual_binding_agreement", "no_financial_commitment",
                    "no_sensitive_identity_documents", "no_ssn", "no_banking_information", "not_duplicate_application",
                    "no_deceptive_assessment", "no_unsupported_representation", "platform_rules_permit"]


class GoatTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="goat_test_"))
        self.db_file = self.tmp / "database" / "revenue_hq.db"
        assert self.db_file.resolve() != db.DEFAULT_DB.resolve(), "tests must never touch the production database"
        self.conn = db.init_db(self.db_file, "test")
        self.dirs = scheduler.default_dirs(self.tmp)
        self._n = 0

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def file_evidence(self, kind="settlement_record", content=None, name=None, **kw):
        self._n += 1
        d = self.tmp / "evidence" / "files"
        d.mkdir(parents=True, exist_ok=True)
        p = d / (name or f"ev{self._n}.txt")
        p.write_bytes(content if content is not None else f"record {self._n}".encode())
        return evidence.record_evidence(self.conn, kind=kind, source="test", path=str(p), **kw), p

    def settlement(self):
        return self.file_evidence("settlement_record")[0]

    def opp(self, key, stage=3, **fields):
        base = {"channel": fields.pop("channel", "employment"), "title": fields.pop("title", f"title {key}"),
                "stage": stage, "status": "active", "next_action": "do the next thing",
                "next_action_due": timeutil.iso(timeutil.now_utc() + _dt.timedelta(days=2)), "value_basis": "ESTIMATED"}
        base.update(fields)
        oid, _ = records.save_opportunity(self.conn, key, base)
        return oid

    def count(self, table, where="1=1", params=()):
        return self.conn.execute(f"SELECT count(*) c FROM {table} WHERE {where}", params).fetchone()["c"]
