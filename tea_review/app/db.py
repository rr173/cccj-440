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

-- =====================================================================
-- 代销结算（consignment settlement）
-- 站务替作坊销售正式生产的拼配茶：销售/退款登记、按实际投料分账、
-- 付款指令、银行回单、余款撤销、请求幂等。
-- 金额一律整数分（cents），重量一律整数毫克（mg）。
-- =====================================================================

-- 新写操作的请求编号幂等记录：同号同内容返回原结果，同号异内容拒绝。
CREATE TABLE IF NOT EXISTS idempotency_keys (
    request_id    TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 代销销售单：一张单对应一个已存在的正式生产批；同一成品批可分次销售。
CREATE TABLE IF NOT EXISTS consignment_sales (
    id                  INTEGER PRIMARY KEY,
    sale_no             TEXT NOT NULL UNIQUE,          -- 销售单号
    production_batch_id INTEGER NOT NULL REFERENCES production_batches(id),
    sold_mg             INTEGER NOT NULL,              -- 本单售出重量（毫克，正数）
    received_cents      INTEGER NOT NULL,              -- 本单实收金额（分，正数）
    request_id          TEXT,                          -- 登记时的请求编号（审计）
    note                TEXT,
    current_run_id      INTEGER,                       -- 最新分账版本 allocation_runs.id
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consign_sales_batch
    ON consignment_sales(production_batch_id);

-- 售后退款单：按退款单号登记同笔销售的部分/全额退款；
-- 累计退款 <= 实收；退款不恢复可售重量。
CREATE TABLE IF NOT EXISTS sale_refunds (
    id           INTEGER PRIMARY KEY,
    refund_no    TEXT NOT NULL UNIQUE,                 -- 退款单号
    sale_id      INTEGER NOT NULL REFERENCES consignment_sales(id),
    amount_cents INTEGER NOT NULL,
    request_id   TEXT,
    note         TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sale_refunds_sale ON sale_refunds(sale_id);

-- 分账重算版本：销售登记 / 退款 / 原料来源更正各生成一版，逐版可审计。
CREATE TABLE IF NOT EXISTS allocation_runs (
    id        INTEGER PRIMARY KEY,
    sale_id   INTEGER NOT NULL REFERENCES consignment_sales(id),
    version   INTEGER NOT NULL,                        -- 同一销售内从 1 递增
    net_cents INTEGER NOT NULL,                        -- 本版基数 = 实收 - 累计退款
    reason    TEXT NOT NULL,                           -- sale_created|refund|source_correction
    ref       TEXT,                                    -- 关联请求编号/更正编号
    created_at TEXT NOT NULL,
    UNIQUE(sale_id, version)
);

-- 分账明细：某一版下每个实际投料原茶批分得的整数分，
-- payee_submitter_id 记录该版重算时原茶批当前登记的提交者（归属）。
CREATE TABLE IF NOT EXISTS allocation_lines (
    id                 INTEGER PRIMARY KEY,
    run_id             INTEGER NOT NULL REFERENCES allocation_runs(id),
    sale_id            INTEGER NOT NULL REFERENCES consignment_sales(id),
    batch_id           INTEGER NOT NULL REFERENCES raw_batches(id),
    amount_cents       INTEGER NOT NULL,
    payee_submitter_id INTEGER NOT NULL REFERENCES submitters(id),
    UNIQUE(run_id, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_alloc_lines_run ON allocation_lines(run_id);
CREATE INDEX IF NOT EXISTS idx_alloc_lines_sale ON allocation_lines(sale_id);
CREATE INDEX IF NOT EXISTS idx_alloc_lines_payee ON allocation_lines(payee_submitter_id);

-- 付款指令：一次可包含多家作坊，逐家指定正数金额。
CREATE TABLE IF NOT EXISTS payment_instructions (
    id             INTEGER PRIMARY KEY,
    instruction_no TEXT NOT NULL UNIQUE,              -- 指令单号
    request_id     TEXT,
    note           TEXT,
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL
);

-- 指令行：指定收款作坊（发出时的原收款人，后续来源更正不改写）。
CREATE TABLE IF NOT EXISTS payment_instruction_items (
    id             INTEGER PRIMARY KEY,
    instruction_id INTEGER NOT NULL REFERENCES payment_instructions(id),
    submitter_id   INTEGER NOT NULL REFERENCES submitters(id),
    amount_cents   INTEGER NOT NULL,                   -- 指令金额（分，正数）
    canceled_cents INTEGER NOT NULL DEFAULT 0,         -- 已撤销的未到账余款
    created_at     TEXT NOT NULL,
    UNIQUE(instruction_id, submitter_id)
);
CREATE INDEX IF NOT EXISTS idx_pii_instruction
    ON payment_instruction_items(instruction_id);
CREATE INDEX IF NOT EXISTS idx_pii_submitter
    ON payment_instruction_items(submitter_id);

-- 银行到账回单：按原指令项登记，可分次；始终记给原收款人。
CREATE TABLE IF NOT EXISTS bank_receipts (
    id           INTEGER PRIMARY KEY,
    receipt_no   TEXT NOT NULL UNIQUE,                 -- 回单号
    item_id      INTEGER NOT NULL REFERENCES payment_instruction_items(id),
    submitter_id INTEGER NOT NULL REFERENCES submitters(id), -- 冗余原收款人
    amount_cents INTEGER NOT NULL,
    arrived_at   TEXT,                                 -- 银行到账日期（可选）
    request_id   TEXT,
    note         TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bank_receipts_item ON bank_receipts(item_id);
CREATE INDEX IF NOT EXISTS idx_bank_receipts_submitter
    ON bank_receipts(submitter_id);

-- 指令项尚未到账余款的撤销记录（撤销不改变已到账金额）。
CREATE TABLE IF NOT EXISTS instruction_cancellations (
    id           INTEGER PRIMARY KEY,
    item_id      INTEGER NOT NULL REFERENCES payment_instruction_items(id),
    amount_cents INTEGER NOT NULL,                     -- 本次撤销的余款（分）
    request_id   TEXT,
    reason       TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cancellations_item
    ON instruction_cancellations(item_id);

-- =====================================================================
-- 门店试饮领用（tea requisition）
-- 站务按申请号登记门店领用申请，库房按拣货号拣货/退回/交运。
-- 领用与代销共用同一份成品重量：散货可用量 = 批重 - 代销实销 -
-- 在包（待交运/暂扣）- 已交运；同一份茶从拣好到交运只扣一次。
-- 重量一律整数毫克（mg）。
-- =====================================================================

-- 领用申请：按登记先后（id 顺序）参与贪心配货。
-- status: waiting(缺货等待) | allocatable(可配) | picked(已拣待交运)
--       | held(复核暂扣) | shipped(已交运) | canceled(已取消)
CREATE TABLE IF NOT EXISTS requisition_requests (
    id            INTEGER PRIMARY KEY,
    request_no    TEXT NOT NULL UNIQUE,                -- 申请号
    shop_name     TEXT NOT NULL,                       -- 门店
    required_mg   INTEGER NOT NULL,                    -- 所需重量（毫克，正数）
    status        TEXT NOT NULL DEFAULT 'waiting',
    note          TEXT,
    created_at    TEXT NOT NULL,
    canceled_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_requisitions_status
    ON requisition_requests(status);

-- 申请接受的正式生产批（一单可接受多个批次，可跨批凑足）。
CREATE TABLE IF NOT EXISTS requisition_accepted_batches (
    id                  INTEGER PRIMARY KEY,
    request_id          INTEGER NOT NULL
        REFERENCES requisition_requests(id),
    production_batch_id INTEGER NOT NULL
        REFERENCES production_batches(id),
    UNIQUE(request_id, production_batch_id)
);
CREATE INDEX IF NOT EXISTS idx_req_accepted_batch
    ON requisition_accepted_batches(production_batch_id);

-- 拣货单（一个物理茶包）：一张申请同时至多一个在途包。
-- status: picked(拣好待交运) | held(复核暂扣) | returned(整包退回) | shipped(已交运)
CREATE TABLE IF NOT EXISTS pick_packages (
    id          INTEGER PRIMARY KEY,
    pick_no     TEXT NOT NULL UNIQUE,                  -- 拣货号
    request_id  INTEGER NOT NULL REFERENCES requisition_requests(id),
    shop_name   TEXT NOT NULL,                         -- 门店快照
    status      TEXT NOT NULL DEFAULT 'picked',
    request_id_ref TEXT,                               -- 登记时请求编号（审计）
    created_at  TEXT NOT NULL,
    returned_at TEXT,
    shipped_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_picks_request ON pick_packages(request_id);
CREATE INDEX IF NOT EXISTS idx_picks_status ON pick_packages(status);

-- 拣货明细：实际拣出的成品批重量（足额，毫克正数），永久保留。
CREATE TABLE IF NOT EXISTS pick_package_lines (
    id                  INTEGER PRIMARY KEY,
    package_id          INTEGER NOT NULL
        REFERENCES pick_packages(id),
    production_batch_id INTEGER NOT NULL
        REFERENCES production_batches(id),
    amount_mg           INTEGER NOT NULL,
    UNIQUE(package_id, production_batch_id)
);
CREATE INDEX IF NOT EXISTS idx_pick_lines_batch
    ON pick_package_lines(production_batch_id);

-- 整包退回记录：退回后申请按原登记顺序重新等候配货。
CREATE TABLE IF NOT EXISTS pick_returns (
    id          INTEGER PRIMARY KEY,
    package_id  INTEGER NOT NULL REFERENCES pick_packages(id),
    request_id  INTEGER NOT NULL REFERENCES requisition_requests(id),
    pick_no     TEXT NOT NULL,
    reason      TEXT,
    request_id_ref TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pick_returns_package ON pick_returns(package_id);

-- 交运记录：一单只交运一次；保留门店、拣货号与实际批次重量（明细仍在
-- pick_package_lines，包状态为 shipped）。
CREATE TABLE IF NOT EXISTS ship_records (
    id          INTEGER PRIMARY KEY,
    package_id  INTEGER NOT NULL UNIQUE
        REFERENCES pick_packages(id),
    request_id  INTEGER NOT NULL UNIQUE
        REFERENCES requisition_requests(id),
    pick_no     TEXT NOT NULL,
    shop_name   TEXT NOT NULL,
    request_id_ref TEXT,
    shipped_at  TEXT NOT NULL
);

-- =====================================================================
-- 散茶盘点（stocktake）
-- 不停业盘点：站务用盘点号选定已生产批次与两名不同称量人员；两人各自为
-- 每个批次取开始号/结束号并报一次整数毫克实称重量。两次独立称量的候选
-- 差额交集唯一且修正后当前散茶不为负时，整轮才过账，只调整该批散茶。
-- =====================================================================

-- 全局受理顺序日志：取号、出入账（拣走/退回/代销实销）、盘点过账等完整
-- 操作各追加一行；seq 即服务按完整操作受理的全局先后（AUTOINCREMENT 在
-- 进程写锁 + BEGIN IMMEDIATE 串行事务内赋值，等价于某个完整先后顺序）。
-- delta_mg 是该操作对 batch_id 这批散茶的带符号变动（毫克）；取号/报数等
-- 不改变散茶的操作 delta_mg=0。同一逻辑操作跨多批次时按批次写多行、共用
-- op_ref（如 pick_package:12）。
CREATE TABLE IF NOT EXISTS op_journal (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    op_kind     TEXT NOT NULL,        -- stocktake_ticket_start|..._end|
                                      -- stocktake_reading|stocktake_round_*|
                                      -- pick|package_return|consignment_sale|
                                      -- stocktake_adjust
    op_ref      TEXT,                 -- 逻辑操作分组键
    batch_id    INTEGER,              -- 关联的正式生产批（散茶批次）
    delta_mg    INTEGER NOT NULL DEFAULT 0,
    request_id  TEXT,
    detail_json TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_op_journal_batch ON op_journal(batch_id, seq);
CREATE INDEX IF NOT EXISTS idx_op_journal_ref ON op_journal(op_ref);

-- 盘点轮次（盘点号）。status: open(未结) | posted(整轮过账结案) | canceled(作废)
-- 同一批次不能同时出现在两个 open 轮次（服务层在串行写事务内校验）。
CREATE TABLE IF NOT EXISTS stocktake_rounds (
    id            INTEGER PRIMARY KEY,
    round_no      TEXT NOT NULL UNIQUE,          -- 盘点号
    status        TEXT NOT NULL DEFAULT 'open',
    note          TEXT,
    created_by    INTEGER REFERENCES users(id),
    request_id    TEXT,
    created_at    TEXT NOT NULL,
    posted_at     TEXT,
    canceled_at   TEXT,
    cancel_reason TEXT,
    post_json     TEXT                             -- 过账时冻结的完整判断/回执
);

-- 轮次指定的已生产批次（一轮可多批）。
CREATE TABLE IF NOT EXISTS stocktake_round_batches (
    id                   INTEGER PRIMARY KEY,
    round_id             INTEGER NOT NULL
        REFERENCES stocktake_rounds(id),
    production_batch_id  INTEGER NOT NULL
        REFERENCES production_batches(id),
    created_at           TEXT NOT NULL,
    verdict              TEXT,   -- incomplete|contradiction|ambiguous|unique|negative
    common_diff_mg       INTEGER,
    judgment_json        TEXT,   -- 过账时冻结的该批完整判断依据
    posted_diff_mg       INTEGER,
    posted_at            TEXT,
    UNIQUE(round_id, production_batch_id)
);
CREATE INDEX IF NOT EXISTS idx_st_round_batch_pb
    ON stocktake_round_batches(production_batch_id);

-- 盘点指派：一轮 × 一批 × 一名称量人员；每批恰有两名不同称量人员各一行。
CREATE TABLE IF NOT EXISTS stocktake_assignments (
    id                   INTEGER PRIMARY KEY,
    round_id             INTEGER NOT NULL REFERENCES stocktake_rounds(id),
    round_batch_id       INTEGER NOT NULL
        REFERENCES stocktake_round_batches(id),
    production_batch_id  INTEGER NOT NULL
        REFERENCES production_batches(id),
    weigher_id           INTEGER NOT NULL REFERENCES users(id),
    start_ticket_id      INTEGER,
    end_ticket_id        INTEGER,
    reading_mg           INTEGER,                -- 实称全部散茶重量，整数毫克，可为 0
    reading_at           TEXT,
    reading_request_id   TEXT,
    created_at           TEXT NOT NULL,
    UNIQUE(round_id, production_batch_id, weigher_id)
);
CREATE INDEX IF NOT EXISTS idx_st_assign_weigher
    ON stocktake_assignments(weigher_id);
CREATE INDEX IF NOT EXISTS idx_st_assign_round
    ON stocktake_assignments(round_id);

-- 取号记录：一名称量人员对一个指派（同一人/同一轮/同一批）各取一次开始号、
-- 一次结束号；op_seq 指向 op_journal.seq，是区间还原的先后坐标。
CREATE TABLE IF NOT EXISTS stocktake_tickets (
    id                   INTEGER PRIMARY KEY,
    assignment_id        INTEGER NOT NULL
        REFERENCES stocktake_assignments(id),
    round_id             INTEGER NOT NULL REFERENCES stocktake_rounds(id),
    production_batch_id  INTEGER NOT NULL
        REFERENCES production_batches(id),
    weigher_id           INTEGER NOT NULL REFERENCES users(id),
    kind                 TEXT NOT NULL,           -- start|end
    ticket_no            TEXT NOT NULL UNIQUE,   -- 服务发放的取号号码
    op_seq               INTEGER NOT NULL,
    request_id           TEXT,
    created_at           TEXT NOT NULL,
    UNIQUE(assignment_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_st_ticket_round_batch
    ON stocktake_tickets(round_id, production_batch_id);

-- 盘点过账差额：整轮过账时每批一行，只调整该批散茶；原生产重量、拣退运、
-- 代销单据均不改动。delta_mg 正为盘盈、负为盘亏、0 为账实相符。
CREATE TABLE IF NOT EXISTS stocktake_adjustments (
    id                   INTEGER PRIMARY KEY,
    round_id             INTEGER NOT NULL REFERENCES stocktake_rounds(id),
    round_batch_id       INTEGER NOT NULL
        REFERENCES stocktake_round_batches(id),
    production_batch_id  INTEGER NOT NULL
        REFERENCES production_batches(id),
    delta_mg             INTEGER NOT NULL,
    request_id           TEXT,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_st_adjust_batch
    ON stocktake_adjustments(production_batch_id);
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
    idem_cols = {r["name"]
                 for r in conn.execute("PRAGMA table_info(idempotency_keys)")}
    if "owner_user_id" not in idem_cols:
        # Stocktake writes bind a request number to the authenticated person so
        # reusing someone else's number with a copied payload is rejected.
        conn.execute(
            "ALTER TABLE idempotency_keys ADD COLUMN owner_user_id INTEGER")
    conn.execute("PRAGMA user_version = 1")
    backfill_op_journal(conn)


# Default weighing staff for the stocktake feature (role `weigher`).
DEFAULT_WEIGHERS = [
    ("weigh1", "称量员·王秤", "weigh123"),
    ("weigh2", "称量员·李秤", "weigh123"),
    ("weigh3", "称量员·赵秤", "weigh123"),
]


def ensure_default_weighers(conn: sqlite3.Connection) -> None:
    """Idempotently provision the seeded weighers (also on old databases)."""
    now = utcnow()
    for username, display_name, password in DEFAULT_WEIGHERS:
        exists = conn.execute(
            "SELECT 1 FROM users WHERE username=?", (username,)).fetchone()
        if exists is not None:
            continue
        salt, digest = hash_password(password)
        conn.execute(
            """INSERT INTO users(username, display_name, roles, submitter_id,
                                 password_salt, password_hash, token, created_at)
               VALUES (?, ?, 'weigher', NULL, ?, ?, ?, ?)""",
            (username, display_name, salt, digest,
             secrets.token_hex(24), now))


def backfill_op_journal(conn: sqlite3.Connection) -> None:
    """Import loose-tea movements recorded before the op journal existed.

    Every historical pick line, whole-package return line and consignment sale
    becomes one ``op_journal`` row with a stable ``legacy_*`` op_ref so the
    backfill is idempotent and new hooked writes never double count.  Backfilled
    rows all precede post-upgrade ticket sequences; stocktake intervals only
    contain operations accepted after the upgrade, which are journaled live.
    """
    def has_ref(ref: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM op_journal WHERE op_ref=? LIMIT 1", (ref,)
        ).fetchone() is not None

    # Consignment actual sales decrease loose tea (refunds do not).
    for r in conn.execute(
            "SELECT id, production_batch_id, sold_mg, created_at "
            "FROM consignment_sales ORDER BY id"):
        ref = f"legacy_sale:{r['id']}"
        if not has_ref(ref):
            conn.execute(
                """INSERT INTO op_journal(op_kind, op_ref, batch_id,
                     delta_mg, request_id, detail_json, created_at)
                   VALUES ('consignment_sale', ?, ?, ?, NULL,
                           '{"backfilled": true}', ?)""",
                (ref, r["production_batch_id"], -int(r["sold_mg"]),
                 r["created_at"] or utcnow()))

    # Pick lines leave bulk at pick creation (one journal row per line).
    for r in conn.execute(
            """SELECT ppl.id AS line_id, ppl.production_batch_id,
                      ppl.amount_mg, pp.created_at AS created_at
               FROM pick_package_lines ppl
               JOIN pick_packages pp ON pp.id = ppl.package_id
               ORDER BY ppl.id"""):
        ref = f"legacy_pick_line:{r['line_id']}"
        if not has_ref(ref):
            conn.execute(
                """INSERT INTO op_journal(op_kind, op_ref, batch_id,
                     delta_mg, request_id, detail_json, created_at)
                   VALUES ('pick', ?, ?, ?, NULL,
                           '{"backfilled": true}', ?)""",
                (ref, r["production_batch_id"], -int(r["amount_mg"]),
                 r["created_at"] or utcnow()))

    # Whole-package returns put every line of the package back into bulk.
    for r in conn.execute(
            """SELECT pr.id AS return_id, pr.created_at AS created_at,
                      ppl.id AS line_id, ppl.production_batch_id,
                      ppl.amount_mg
               FROM pick_returns pr
               JOIN pick_package_lines ppl ON ppl.package_id = pr.package_id
               ORDER BY pr.id, ppl.id"""):
        ref = f"legacy_return_line:{r['return_id']}:{r['line_id']}"
        if not has_ref(ref):
            conn.execute(
                """INSERT INTO op_journal(op_kind, op_ref, batch_id,
                     delta_mg, request_id, detail_json, created_at)
                   VALUES ('package_return', ?, ?, ?, NULL,
                           '{"backfilled": true}', ?)""",
                (ref, r["production_batch_id"], int(r["amount_mg"]),
                 r["created_at"] or utcnow()))


def seed_data(conn: sqlite3.Connection) -> None:
    """Create default roles/users and submitters if the database is empty."""
    init_schema(conn)
    if conn.execute("SELECT COUNT(*) FROM submitters").fetchone()[0] == 0:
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
        add_user("sub3", "丙山作坊账号", "submitter", "sub123", sub_ids["S03"])
    # Weighers are provisioned on every database (including old ones upgraded
    # in place) so the stocktake feature is usable without manual SQL.
    ensure_default_weighers(conn)
