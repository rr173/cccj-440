"""SQLite persistence layer for the tea review station backend.

All weights are stored internally as integer milligrams (mg) to avoid
floating point accounting errors.  The HTTP layer converts grams <-> mg.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Optional

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    roles         TEXT NOT NULL,            -- comma separated
    submitter_id  INTEGER NULL REFERENCES submitters(id),
    password_salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    token         TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submitters (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_batches (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    submitter_id  INTEGER NOT NULL REFERENCES submitters(id),
    initial_mg    INTEGER NOT NULL,
    available_mg  INTEGER NOT NULL,
    description   TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_batches_submitter ON raw_batches(submitter_id);

-- Every movement of tea that touches a raw batch account.
-- amount_mg is signed: negative leaves the batch, positive returns to it.
CREATE TABLE IF NOT EXISTS ledger_entries (
    id                 INTEGER PRIMARY KEY,
    ts                 TEXT NOT NULL,
    entry_type         TEXT NOT NULL,       -- intake|mix_out|portion_ref|recover|production_out|correction
    batch_id           INTEGER NULL REFERENCES raw_batches(id),
    submitter_id       INTEGER NULL,        -- snapshot of the submitter at posting time
    sample_id          INTEGER NULL REFERENCES samples(id),
    portion_id         INTEGER NULL REFERENCES sample_portions(id),
    production_batch_id INTEGER NULL REFERENCES production_batches(id),
    amount_mg          INTEGER NOT NULL,
    balance_after_mg   INTEGER NULL,
    destination        TEXT,                -- human readable actual destination
    note               TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_submitter ON ledger_entries(submitter_id);
CREATE INDEX IF NOT EXISTS idx_ledger_batch ON ledger_entries(batch_id);

CREATE TABLE IF NOT EXISTS review_rounds (
    id                   INTEGER PRIMARY KEY,
    code                 TEXT NOT NULL UNIQUE,
    kind                 TEXT NOT NULL DEFAULT 'initial',  -- initial|supplementary
    parent_round_id      INTEGER NULL REFERENCES review_rounds(id),
    source_correction_id INTEGER NULL REFERENCES source_corrections(id),
    status               TEXT NOT NULL DEFAULT 'open',     -- open|sealed|unblinded|authorized
    unblind_freeze_json  TEXT,
    created_at           TEXT NOT NULL,
    sealed_at            TEXT,
    unblinded_at         TEXT,
    authorized_at        TEXT
);

CREATE TABLE IF NOT EXISTS samples (
    id                        INTEGER PRIMARY KEY,
    round_id                  INTEGER NOT NULL REFERENCES review_rounds(id),
    blind_code                TEXT NOT NULL,
    blind_order               INTEGER NOT NULL,
    drinkable_note            TEXT,
    total_mg                  INTEGER NOT NULL,
    remaining_mg              INTEGER NOT NULL,
    is_placeholder            INTEGER NOT NULL DEFAULT 0,
    status                    TEXT NOT NULL DEFAULT 'ready', -- ready|sealed|superseded
    superseded_by_sample_id   INTEGER NULL REFERENCES samples(id),
    created_at                TEXT NOT NULL,
    UNIQUE(round_id, blind_code),
    UNIQUE(round_id, blind_order)
);

CREATE TABLE IF NOT EXISTS sample_components (
    id           INTEGER PRIMARY KEY,
    sample_id    INTEGER NOT NULL REFERENCES samples(id),
    batch_id     INTEGER NOT NULL REFERENCES raw_batches(id),
    amount_mg    INTEGER NOT NULL,   -- amount assigned when mixed (reference amount for placeholders)
    remaining_mg INTEGER NOT NULL,   -- amount physically still held by the test sample (0 for placeholders)
    is_reference INTEGER NOT NULL DEFAULT 0,
    UNIQUE(sample_id, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_components_batch ON sample_components(batch_id);

CREATE TABLE IF NOT EXISTS sample_portions (
    id          INTEGER PRIMARY KEY,
    sample_id   INTEGER NOT NULL REFERENCES samples(id),
    seq         INTEGER NOT NULL,
    ratio_num   INTEGER NOT NULL,
    ratio_den   INTEGER NOT NULL,
    amount_mg   INTEGER NOT NULL,
    purpose     TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE(sample_id, seq)
);

CREATE TABLE IF NOT EXISTS review_groups (
    id         INTEGER PRIMARY KEY,
    round_id   INTEGER NOT NULL REFERENCES review_rounds(id),
    name       TEXT NOT NULL,
    qualified  INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(round_id, name)
);

CREATE TABLE IF NOT EXISTS group_members (
    id          INTEGER PRIMARY KEY,
    group_id    INTEGER NOT NULL REFERENCES review_groups(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    is_backfill INTEGER NOT NULL DEFAULT 0,
    joined_at   TEXT NOT NULL,
    withdrawn_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_members_user_round ON group_members(user_id, group_id);

CREATE TABLE IF NOT EXISTS conflicts (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    batch_id    INTEGER NOT NULL REFERENCES raw_batches(id),
    round_id    INTEGER NOT NULL REFERENCES review_rounds(id),
    declared_at TEXT NOT NULL,
    UNIQUE(user_id, batch_id, round_id)
);

CREATE TABLE IF NOT EXISTS scores (
    id          INTEGER PRIMARY KEY,
    sample_id   INTEGER NOT NULL REFERENCES samples(id),
    group_id    INTEGER NOT NULL REFERENCES review_groups(id),
    user_id     INTEGER NOT NULL REFERENCES users(id),
    score       INTEGER NOT NULL,
    comment     TEXT,
    -- A conflicted opinion is retained on record but never enters ranking
    -- for samples containing the conflicting raw tea.
    conflicted  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    UNIQUE(sample_id, user_id)
);

-- Ranking is fixed at sealing time and never mutated afterwards.
CREATE TABLE IF NOT EXISTS rank_snapshots (
    id           INTEGER PRIMARY KEY,
    round_id     INTEGER NOT NULL REFERENCES review_rounds(id),
    sample_id    INTEGER NOT NULL REFERENCES samples(id),
    rank_position INTEGER NULL,          -- NULL when the sample had no valid result
    median       REAL,
    group_count  INTEGER NOT NULL,
    qualified    INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rank_snapshot_entries (
    id          INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES rank_snapshots(id),
    group_id    INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    score       INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS authorizations (
    id              INTEGER PRIMARY KEY,
    round_id        INTEGER NOT NULL REFERENCES review_rounds(id),
    sample_id       INTEGER NOT NULL UNIQUE REFERENCES samples(id),
    status          TEXT NOT NULL,       -- active|withdrawn
    freeze_json     TEXT NOT NULL,       -- fixed ordering, sources, available weights
    authorized_at   TEXT NOT NULL,
    withdrawn_at    TEXT,
    withdraw_reason TEXT
);

CREATE TABLE IF NOT EXISTS production_batches (
    id                  INTEGER PRIMARY KEY,
    code                TEXT NOT NULL UNIQUE,
    authorization_id    INTEGER NOT NULL REFERENCES authorizations(id),
    sample_id           INTEGER NOT NULL REFERENCES samples(id),
    total_mg            INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'normal',  -- normal|in_recheck
    produced_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS production_inputs (
    id                    INTEGER PRIMARY KEY,
    production_batch_id   INTEGER NOT NULL REFERENCES production_batches(id),
    batch_id              INTEGER NOT NULL REFERENCES raw_batches(id),
    submitter_id_snapshot INTEGER NOT NULL,
    amount_mg             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS source_corrections (
    id               INTEGER PRIMARY KEY,
    batch_id         INTEGER NOT NULL REFERENCES raw_batches(id),
    old_submitter_id INTEGER NOT NULL,
    new_submitter_id INTEGER NOT NULL,
    reason           TEXT,
    corrected_at     TEXT NOT NULL,
    processed        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS recheck_items (
    id                  INTEGER PRIMARY KEY,
    source_correction_id INTEGER NOT NULL REFERENCES source_corrections(id),
    production_batch_id INTEGER NOT NULL REFERENCES production_batches(id),
    status              TEXT NOT NULL DEFAULT 'open',   -- open|resolved
    note                TEXT,
    created_at          TEXT NOT NULL,
    resolved_at         TEXT,
    UNIQUE(source_correction_id, production_batch_id)
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, salt: Optional[str] = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000
    ).hex()
    return salt, digest


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    _, digest = hash_password(password, salt)
    return secrets.compare_digest(digest, expected_hash)


def connect(db_path: str) -> sqlite3.Connection:
    new_file = not os.path.exists(db_path)
    if new_file and os.path.dirname(db_path):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # lightweight additive migrations for databases created by older versions
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(scores)")}
    if "conflicted" not in cols:
        conn.execute(
            "ALTER TABLE scores ADD COLUMN conflicted INTEGER NOT NULL "
            "DEFAULT 0")
    conn.execute("PRAGMA user_version = 1")


def seed_data(conn: sqlite3.Connection) -> None:
    """Create default roles/users and submitters if the database is empty."""
    init_schema(conn)
    if conn.execute("SELECT COUNT(*) FROM submitters").fetchone()[0]:
        return
    now = utcnow()
    submitters = [
        ("S01", "甲山作坊"),
        ("S02", "乙山作坊"),
        ("S03", "丙山作坊"),
    ]
    for code, name in submitters:
        conn.execute(
            "INSERT INTO submitters(code, name, created_at) VALUES (?,?,?)",
            (code, name, now),
        )
    sub_ids = {
        code: conn.execute("SELECT id FROM submitters WHERE code=?", (code,)).fetchone()[0]
        for code, _ in submitters
    }

    def add_user(username, display, roles, password, submitter_id=None):
        salt, digest = hash_password(password)
        conn.execute(
            """INSERT INTO users(username, display_name, roles, submitter_id,
                                 password_salt, password_hash, token, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (username, display, roles, submitter_id, salt, digest,
             secrets.token_hex(24), now),
        )

    add_user("admin", "站务管理员", "admin", "admin123")
    for i in range(1, 6):
        add_user(f"rev{i}", f"评审员{i}", "reviewer", "review123")
    add_user("prod1", "生产方", "production", "prod123")
    add_user("sub1", "甲山作坊账号", "submitter", "sub123", sub_ids["S01"])
    add_user("sub2", "乙山作坊账号", "submitter", "sub123", sub_ids["S02"])
