"""Shared helpers for the test suite."""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")))

from tea_review.app import db  # noqa: E402
from tea_review.app.services import Service, ApiError  # noqa: E402


def fresh_service() -> tuple[Service, str]:
    tmpdir = tempfile.mkdtemp(prefix="tea_test_")
    path = os.path.join(tmpdir, "test.db")
    conn = db.connect(path)
    db.seed_data(conn)  # creates schema + default users/submitters
    return Service(conn), path


def user(svc: Service, username: str) -> dict:
    return dict(svc._row("SELECT * FROM users WHERE username=?", (username,)))


def uid(svc: Service, username: str) -> int:
    return user(svc, username)["id"]


def sub_id(svc: Service, code: str) -> int:
    return svc._row("SELECT id FROM submitters WHERE code=?", (code,))["id"]


def batch(svc: Service, code: str):
    return svc._row("SELECT * FROM raw_batches WHERE code=?", (code,))


__all__ = ["fresh_service", "user", "uid", "sub_id", "batch",
           "Service", "ApiError"]
