"""Test fixtures. Refuses any database whose environment is not 'test'; every fixture row is is_test=1."""
from __future__ import annotations

from . import db, importer


def load_fixture(conn, data: dict) -> dict:
    db.require_environment(conn, "test")
    return importer.import_data(conn, data, source="fixture", is_test=1)
