"""Business service layer: all domain rules for the tea review station.

Weight convention
-----------------
All amounts are integer milligrams in storage; the HTTP layer uses grams.

Lifecycle of a review round
---------------------------
open -> sealed (ranking fixed, reviewers still blind)
      -> unblinded (blind codes mapped to sources, view frozen)
      -> authorized (production list frozen with available weights)

Audit principles
----------------
* Every change of a raw batch account is a ledger_entries row with a
  snapshot of the submitter and the actual destination.
* Rank snapshots are written once at sealing and never updated.
* Authorizations carry an immutable freeze of ordering, sources and stock.
* Source corrections never rewrite old scores/rankings: they create a
  supplementary review round and, where production already happened,
  recheck items instead.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

from .db import utcnow
from .tx import WRITE_LOCK

GRAMS = 1000  # mg per gram


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        # Optional structured payload (e.g. per-batch stocktake reasons).
        self.details = details


def not_found(msg: str = "not found") -> ApiError:
    return ApiError(404, "not_found", msg)


def bad(msg: str) -> ApiError:
    return ApiError(400, "bad_request", msg)


def conflict(msg: str) -> ApiError:
    return ApiError(409, "conflict", msg)


def unauthorized(msg: str = "authentication required") -> ApiError:
    return ApiError(401, "unauthorized", msg)


def forbidden(msg: str = "operation not permitted for this role") -> ApiError:
    return ApiError(403, "forbidden", msg)


def require_any(user: dict, *roles: str) -> None:
    if user is None:
        raise unauthorized()
    have = set(user["roles"].split(","))
    if not have.intersection(roles):
        raise forbidden()


def require_role(user: dict, role: str) -> None:
    require_any(user, role)


# ---------------------------------------------------------------------------
# integer arithmetic helpers
# ---------------------------------------------------------------------------

def parse_grams_to_mg(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise bad(f"{field} must be a number of grams")
    if value <= 0:
        raise bad(f"{field} must be positive")
    mg = round(float(value) * GRAMS)
    if mg <= 0:
        raise bad(f"{field} is smaller than the minimum 1 mg precision")
    return mg


def mg_to_grams(mg: int) -> float:
    # 3 decimals = milligram precision, trim trailing zeros for display
    return round(mg / GRAMS, 3)


def allocate_largest_remainder(total: int, parts: list[int]) -> list[int]:
    """Split *total* into len(parts) integers proportional to *parts*.

    Sum of the returned list always equals *total*; no part is negative.
    Used whenever a physical quantity must be divided by a recipe ratio.
    """
    if total < 0 or any(p < 0 for p in parts):
        raise ValueError("negative values in proportional allocation")
    s = sum(parts)
    if s == 0:
        raise bad("allocation ratios sum to zero")
    if total == 0:
        return [0 for _ in parts]
    raw = [total * p / s for p in parts]
    floors = [int(x) for x in raw]
    remainder = total - sum(floors)
    # distribute the remaining units to the parts with the largest fractions
    order = sorted(range(len(parts)), key=lambda i: (raw[i] - floors[i], parts[i]),
                   reverse=True)
    out = floors[:]
    for i in order[:remainder]:
        out[i] += 1
    return out


def allocate_by_ratio(total: int, weights: list[int],
                      ratio_num: int, ratio_den: int) -> list[int]:
    """Allocate ratio_num/ratio_den of *total* across components.

    Each component is reduced by the same fraction of its own weight
    (largest remainder), so the original recipe ratio is preserved exactly.
    """
    if not (0 < ratio_num <= ratio_den):
        raise bad("require 0 < ratio_num <= ratio_den")
    # exact fractional targets (all weights already in integer mg)
    raw = [w * ratio_num / ratio_den for w in weights]
    targets = [int(x) for x in raw]
    wanted = total * ratio_num // ratio_den
    # adjust rounding so the parts sum to the exact scaled total
    diff = wanted - sum(targets)
    if diff > 0:
        order = sorted(range(len(weights)),
                       key=lambda i: (raw[i] - targets[i], weights[i]),
                       reverse=True)
        for i in order[:diff]:
            targets[i] += 1
    elif diff < 0:
        order = sorted(range(len(weights)),
                       key=lambda i: (targets[i] - raw[i], weights[i]),
                       reverse=True)
        for i in order[:-diff]:
            targets[i] -= 1
    return targets


def median_int(scores: list[int]) -> float:
    s = sorted(scores)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------

class Service:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    # ----- small utilities -------------------------------------------------

    def _row(self, sql: str, params: tuple = ()) -> Optional[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def _get(self, table: str, obj_id: int) -> sqlite3.Row:
        row = self._row(f"SELECT * FROM {table} WHERE id=?", (obj_id,))
        if row is None:
            raise not_found(f"{table} {obj_id} does not exist")
        return row

    def authenticate_token(self, token: Optional[str]) -> Optional[dict]:
        if not token:
            return None
        row = self._row("SELECT * FROM users WHERE token=?", (token,))
        return dict(row) if row else None

    def authenticate_password(self, username: str, password: str) -> dict:
        from .db import verify_password
        row = self._row("SELECT * FROM users WHERE username=?", (username,))
        if row is None:
            raise unauthorized("invalid credentials")
        if not verify_password(password, row["password_salt"], row["password_hash"]):
            raise unauthorized("invalid credentials")
        return dict(row)

    # ----- submitters & raw batches ---------------------------------------

    def create_submitter(self, user, code: str, name: str) -> dict:
        require_role(user, "admin")
        if self._row("SELECT 1 FROM submitters WHERE code=?", (code,)):
            raise conflict(f"submitter code {code} already exists")
        cur = self.conn.execute(
            "INSERT INTO submitters(code, name, created_at) VALUES (?,?,?)",
            (code, name, utcnow()),
        )
        return dict(self._get("submitters", cur.lastrowid))

    def list_submitters(self, user) -> list[dict]:
        require_any(user, "admin", "production")
        return [dict(r) for r in self._all("SELECT * FROM submitters ORDER BY code")]

    def create_raw_batch(self, user, code: str, submitter_id: int,
                         grams: float, description: str = "") -> dict:
        require_role(user, "admin")
        self._get("submitters", submitter_id)
        if self._row("SELECT 1 FROM raw_batches WHERE code=?", (code,)):
            raise conflict(f"raw batch code {code} already exists")
        mg = parse_grams_to_mg(grams, "initial_weight_g")
        now = utcnow()
        cur = self.conn.execute(
            """INSERT INTO raw_batches(code, submitter_id, initial_mg,
                                       available_mg, description, created_at)
               VALUES (?,?,?,?,?,?)""",
            (code, submitter_id, mg, mg, description, now),
        )
        batch_id = cur.lastrowid
        # intake opens the account at mg: ledger row records it without
        # adding on top of the already initialized available_mg.
        self.conn.execute(
            """INSERT INTO ledger_entries(ts, entry_type, batch_id,
                 submitter_id, sample_id, portion_id, production_batch_id,
                 amount_mg, balance_after_mg, destination, note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), "intake", batch_id, submitter_id, None, None, None,
             mg, mg, "入库", "原茶批入库"))
        return self.raw_batch_view(self._get("raw_batches", batch_id))

    def list_raw_batches(self, user) -> list[dict]:
        require_any(user, "admin", "production")
        rows = self._all(
            """SELECT b.*, s.name AS submitter_name FROM raw_batches b
               JOIN submitters s ON s.id = b.submitter_id ORDER BY b.code""")
        return [self.raw_batch_view(r) for r in rows]

    def raw_batch_view(self, row: sqlite3.Row) -> dict:
        out = {
            "id": row["id"],
            "code": row["code"],
            "submitter_id": row["submitter_id"],
            "description": row["description"],
            "initial_weight_g": mg_to_grams(row["initial_mg"]),
            "available_weight_g": mg_to_grams(row["available_mg"]),
        }
        if "submitter_name" in row.keys():
            out["submitter_name"] = row["submitter_name"]
        return out

    # ----- ledger -----------------------------------------------------------

    def _post_ledger(self, entry_type: str, batch_id: int, submitter_id: int,
                     amount_mg: int, *, sample_id=None, portion_id=None,
                     production_batch_id=None, destination: str = "",
                     note: str = "") -> None:
        row = self._row("SELECT available_mg FROM raw_batches WHERE id=?", (batch_id,))
        new_balance = row["available_mg"] + amount_mg
        if new_balance < 0:
            raise conflict("raw batch account would go negative")
        self.conn.execute(
            """INSERT INTO ledger_entries(ts, entry_type, batch_id, submitter_id,
                 sample_id, portion_id, production_batch_id, amount_mg,
                 balance_after_mg, destination, note)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (utcnow(), entry_type, batch_id, submitter_id, sample_id, portion_id,
             production_batch_id, amount_mg, new_balance, destination, note),
        )
        self.conn.execute("UPDATE raw_batches SET available_mg=? WHERE id=?",
                          (new_balance, batch_id))

    def ledger(self, user, *, submitter_id: Optional[int] = None,
               batch_id: Optional[int] = None) -> list[dict]:
        require_any(user, "admin", "production", "submitter")
        sql = "SELECT * FROM ledger_entries WHERE 1=1"
        params: list[Any] = []
        if user["roles"] == "submitter" or (
                "submitter" in user["roles"].split(",")
                and not set(user["roles"].split(",")) & {"admin", "production"}):
            if submitter_id and submitter_id != user["submitter_id"]:
                raise forbidden("submitters may only read their own account")
            submitter_id = user["submitter_id"]
        if submitter_id is not None:
            sql += " AND submitter_id=?"
            params.append(submitter_id)
        if batch_id is not None:
            sql += " AND batch_id=?"
            params.append(batch_id)
        sql += " ORDER BY id"
        out = []
        for r in self._all(sql, tuple(params)):
            d = dict(r)
            d["amount_g"] = mg_to_grams(r["amount_mg"])
            d["balance_after_g"] = (
                mg_to_grams(r["balance_after_mg"])
                if r["balance_after_mg"] is not None else None)
            del d["amount_mg"], d["balance_after_mg"]
            out.append(d)
        return out

    # ----- review rounds ----------------------------------------------------

    def create_round(self, user, code: str,
                     kind: str = "initial",
                     parent_round_id: Optional[int] = None,
                     source_correction_id: Optional[int] = None) -> dict:
        require_role(user, "admin")
        if kind not in ("initial", "supplementary"):
            raise bad("kind must be initial or supplementary")
        if self._row("SELECT 1 FROM review_rounds WHERE code=?", (code,)):
            raise conflict(f"round code {code} already exists")
        cur = self.conn.execute(
            """INSERT INTO review_rounds(code, kind, parent_round_id,
                 source_correction_id, status, created_at)
               VALUES (?,?,?,?, 'open', ?)""",
            (code, kind, parent_round_id, source_correction_id, utcnow()),
        )
        return dict(self._get("review_rounds", cur.lastrowid))

    def list_rounds(self, user) -> list[dict]:
        require_any(user, "admin", "production", "reviewer", "submitter")
        rows = self._all("SELECT * FROM review_rounds ORDER BY id")
        return [dict(r) for r in rows]

    # ----- samples: mixing, portioning, recovery ----------------------------

    def _next_blind(self, round_id: int) -> tuple[str, int]:
        n = self._row("SELECT COUNT(*) c FROM samples WHERE round_id=?",
                      (round_id,))["c"]
        order = n + 1
        return f"B{order:03d}", order

    def mix_sample(self, user, round_id: int, recipe: list[dict],
                   drinkable_note: str = "") -> dict:
        """Split weighed amounts from raw batches and blend a blind sample."""
        require_role(user, "admin")
        rnd = self._get("review_rounds", round_id)
        if rnd["status"] != "open":
            raise conflict("round is no longer open for sample preparation")
        if not recipe:
            raise bad("recipe must contain at least one component")
        batch_ids = [c.get("batch_id") for c in recipe]
        if len(set(batch_ids)) != len(batch_ids):
            raise bad("recipe contains duplicate raw batches")
        parsed: list[tuple[int, int]] = []
        for c in recipe:
            batch = self._get("raw_batches", c.get("batch_id"))
            mg = parse_grams_to_mg(c.get("weight_g"), "weight_g")
            if mg > batch["available_mg"]:
                raise conflict(
                    f"raw batch {batch['code']} has only "
                    f"{mg_to_grams(batch['available_mg'])} g available")
            parsed.append((batch["id"], mg))
        blind_code, blind_order = self._next_blind(round_id)
        now = utcnow()
        total = sum(mg for _, mg in parsed)
        try:
            self.conn.execute("BEGIN")
            cur = self.conn.execute(
                """INSERT INTO samples(round_id, blind_code, blind_order,
                     drinkable_note, total_mg, remaining_mg, is_placeholder,
                     status, created_at)
                   VALUES (?,?,?,?,?,?,0,'ready',?)""",
                (round_id, blind_code, blind_order, drinkable_note, total,
                 total, now),
            )
            sample_id = cur.lastrowid
            for batch_id, mg in parsed:
                batch = self._get("raw_batches", batch_id)
                self.conn.execute(
                    """INSERT INTO sample_components(sample_id, batch_id,
                         amount_mg, remaining_mg, is_reference)
                       VALUES (?,?,?,?,0)""",
                    (sample_id, batch_id, mg, mg),
                )
                self._post_ledger(
                    "mix_out", batch_id, batch["submitter_id"], -mg,
                    sample_id=sample_id,
                    destination=f"试样 {blind_code} 混合领用",
                    note=f"评审轮次 {rnd['code']}")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.sample_detail(self._get("samples", sample_id), user)

    def portion_sample(self, user, sample_id: int, ratio_num: int,
                       ratio_den: int, purpose: str = "") -> dict:
        """Re-divide a blended sample proportionally (same recipe ratio)."""
        require_role(user, "admin")
        if ratio_num <= 0 or ratio_den <= 0 or ratio_num > ratio_den:
            raise bad("require 0 < ratio_num <= ratio_den")
        sample = self._get("samples", sample_id)
        rnd = self._get("review_rounds", sample["round_id"])
        if rnd["status"] != "open":
            raise conflict("round is sealed; portions can no longer be made")
        if sample["is_placeholder"]:
            raise bad("placeholder samples of supplementary rounds carry no tea")
        seq = self._row("SELECT COALESCE(MAX(seq),0)+1 AS s FROM sample_portions "
                        "WHERE sample_id=?", (sample_id,))["s"]
        comps = self._all(
            "SELECT * FROM sample_components WHERE sample_id=? ORDER BY id",
            (sample_id,))
        # every component contributes the same fraction of its own share,
        # preserving the recipe ratio; integer mg via largest remainder
        part_amts = allocate_by_ratio(
            sample["remaining_mg"], [c["remaining_mg"] for c in comps],
            ratio_num, ratio_den)
        portion_total = sum(part_amts)
        try:
            self.conn.execute("BEGIN")
            cur = self.conn.execute(
                """INSERT INTO sample_portions(sample_id, seq, ratio_num,
                     ratio_den, amount_mg, purpose, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (sample_id, seq, ratio_num, ratio_den, portion_total,
                 purpose or f"分装{seq}", utcnow()),
            )
            portion_id = cur.lastrowid
            for c, amt in zip(comps, part_amts):
                self.conn.execute(
                    "UPDATE sample_components SET remaining_mg=? WHERE id=?",
                    (c["remaining_mg"] - amt, c["id"]))
                # portioning keeps the tea inside the test sample account:
                # no raw batch ledger movement, only an audit reference row.
                batch = self._get("raw_batches", c["batch_id"])
                self.conn.execute(
                    """INSERT INTO ledger_entries(ts, entry_type, batch_id,
                         submitter_id, sample_id, portion_id,
                         production_batch_id, amount_mg, balance_after_mg,
                         destination, note)
                       VALUES (?,?,?,?,?,?,?,0,?,?,?)""",
                    (utcnow(), "portion_ref", c["batch_id"],
                     batch["submitter_id"], sample_id, portion_id, None,
                     batch["available_mg"],
                     f"试样分装 {purpose or seq}（按比例，未动原批账）",
                     f"按比例 {ratio_num}/{ratio_den}"))
            self.conn.execute(
                "UPDATE samples SET remaining_mg=? WHERE id=?",
                (sample["remaining_mg"] - portion_total, sample_id))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.sample_detail(self._get("samples", sample_id), user)

    def recover_sample(self, user, sample_id: int, grams: float,
                       note: str = "") -> dict:
        """Return leftover tea to the raw batch accounts by the same ratio."""
        require_role(user, "admin")
        sample = self._get("samples", sample_id)
        rnd = self._get("review_rounds", sample["round_id"])
        if rnd["status"] != "open":
            raise conflict("round is sealed; leftovers can no longer be recovered")
        if sample["is_placeholder"]:
            raise bad("placeholder samples carry no physical tea")
        amount = parse_grams_to_mg(grams, "weight_g")
        if amount > sample["remaining_mg"]:
            raise bad(
                f"only {mg_to_grams(sample['remaining_mg'])} g remain in sample")
        comps = self._all(
            "SELECT * FROM sample_components WHERE sample_id=? ORDER BY id",
            (sample_id,))
        back = allocate_largest_remainder(
            amount, [c["remaining_mg"] for c in comps])
        try:
            self.conn.execute("BEGIN")
            for c, amt in zip(comps, back):
                if amt == 0:
                    continue
                if amt > c["remaining_mg"]:
                    raise conflict("recovery would exceed a component's share")
                batch = self._get("raw_batches", c["batch_id"])
                self._post_ledger(
                    "recover", batch["id"], batch["submitter_id"], amt,
                    sample_id=sample_id,
                    destination=f"回收到原批 {batch['code']}",
                    note=note or "试样剩余按同一比例回收")
                self.conn.execute(
                    "UPDATE sample_components SET remaining_mg=? WHERE id=?",
                    (c["remaining_mg"] - amt, c["id"]))
            self.conn.execute(
                "UPDATE samples SET remaining_mg=? WHERE id=?",
                (sample["remaining_mg"] - amount, sample_id))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.sample_detail(self._get("samples", sample_id), user)

    # ----- groups, membership, conflicts ------------------------------------

    def add_group(self, user, round_id: int, name: str) -> dict:
        require_role(user, "admin")
        self._get("review_rounds", round_id)
        if self._row("SELECT 1 FROM review_groups WHERE round_id=? AND name=?",
                     (round_id, name)):
            raise conflict("group name already exists in this round")
        cur = self.conn.execute(
            "INSERT INTO review_groups(round_id, name, created_at) VALUES (?,?,?)",
            (round_id, name, utcnow()))
        return dict(self._get("review_groups", cur.lastrowid))

    def add_group_member(self, user, group_id: int, user_id: int,
                         backfill: bool = False) -> dict:
        require_role(user, "admin")
        group = self._get("review_groups", group_id)
        rnd = self._get("review_rounds", group["round_id"])
        if rnd["status"] != "open":
            raise conflict("round is sealed; membership is frozen")
        member = self._get("users", user_id)
        if "reviewer" not in member["roles"].split(","):
            raise bad("user is not a reviewer")
        # Independence: each person belongs to at most one group of a round.
        existing = self._row(
            """SELECT gm.* FROM group_members gm
               JOIN review_groups g ON g.id = gm.group_id
               WHERE g.round_id=? AND gm.user_id=?""",
            (group["round_id"], user_id))
        if existing is not None:
            raise conflict("reviewer already belongs to a group in this round")
        cur = self.conn.execute(
            """INSERT INTO group_members(group_id, user_id, is_backfill,
                 joined_at) VALUES (?,?,?,?)""",
            (group_id, user_id, 1 if backfill else 0, utcnow()))
        return dict(self._get("group_members", cur.lastrowid))

    def withdraw_member(self, user, member_id: int) -> dict:
        require_role(user, "admin")
        member = self._get("group_members", member_id)
        if member["withdrawn_at"] is not None:
            raise conflict("member already withdrawn")
        group = self._get("review_groups", member["group_id"])
        rnd = self._get("review_rounds", group["round_id"])
        if rnd["status"] != "open":
            raise conflict("round is sealed; withdrawals are no longer allowed")
        self.conn.execute("UPDATE group_members SET withdrawn_at=? WHERE id=?",
                          (utcnow(), member_id))
        return dict(self._get("group_members", member_id))

    def declare_conflict(self, user, user_id: int, batch_id: int,
                         round_id: int) -> dict:
        require_any(user, "admin")
        rnd = self._get("review_rounds", round_id)
        if rnd["status"] != "open":
            raise conflict(
                "the round is already sealed; a conflict discovered now must be "
                "raised as a source/conflict correction after the round")
        self._get("users", user_id)
        self._get("raw_batches", batch_id)
        if self._row(
                "SELECT 1 FROM conflicts WHERE user_id=? AND batch_id=? AND round_id=?",
                (user_id, batch_id, round_id)):
            raise conflict("conflict already declared")
        cur = self.conn.execute(
            """INSERT INTO conflicts(user_id, batch_id, round_id, declared_at)
               VALUES (?,?,?,?)""",
            (user_id, batch_id, round_id, utcnow()))
        # Existing scores are retained; they simply become ineligible for
        # samples containing this batch when the round is sealed.
        return dict(self._get("conflicts", cur.lastrowid))

    # ----- scoring -----------------------------------------------------------

    def submit_score(self, user, sample_id: int, score: int,
                     comment: str = "") -> dict:
        require_role(user, "reviewer")
        if not isinstance(score, int) or isinstance(score, bool):
            raise bad("score must be an integer")
        if not (0 <= score <= 100):
            raise bad("score must be between 0 and 100")
        sample = self._get("samples", sample_id)
        rnd = self._get("review_rounds", sample["round_id"])
        if rnd["status"] != "open":
            raise conflict("round is sealed; scoring is closed")
        membership = self._row(
            """SELECT gm.* FROM group_members gm
               JOIN review_groups g ON g.id = gm.group_id
               WHERE g.round_id=? AND gm.user_id=?""",
            (sample["round_id"], user["id"]))
        if membership is None:
            raise forbidden("you do not belong to a group in this round")
        if membership["withdrawn_at"] is not None:
            raise forbidden("you have withdrawn from the review")
        if self._row("SELECT 1 FROM scores WHERE sample_id=? AND user_id=?",
                     (sample_id, user["id"])):
            raise conflict("you have already scored this sample")
        # Conflict of interest: the opinion is still recorded (the person's
        # scores are retained as a whole) but flagged so it cannot be used
        # for any sample containing the conflicting raw tea.
        conflict_batch = self._row(
            """SELECT c.batch_id FROM conflicts c
               WHERE c.user_id=? AND c.round_id=? AND c.batch_id IN (
                   SELECT batch_id FROM sample_components
                   WHERE sample_id=?)""",
            (user["id"], sample["round_id"], sample_id))
        conflicted = 1 if conflict_batch is not None else 0
        cur = self.conn.execute(
            """INSERT INTO scores(sample_id, group_id, user_id, score, comment,
                 conflicted, created_at) VALUES (?,?,?,?,?,?,?)""",
            (sample_id, membership["group_id"], user["id"], score, comment,
             conflicted, utcnow()))
        result = dict(self._get("scores", cur.lastrowid))
        if conflicted:
            result["warning"] = (
                "conflict of interest with a raw tea in this sample: "
                "the score is retained on record but will not be used "
                "in this sample's ranking")
        return result

    # ----- sealing: ranking --------------------------------------------------

    def _sample_conflict_batches(self, sample_id: int) -> set[int]:
        rows = self._all(
            "SELECT DISTINCT batch_id FROM sample_components WHERE sample_id=?",
            (sample_id,))
        return {r["batch_id"] for r in rows}

    def seal_round(self, user, round_id: int) -> dict:
        require_role(user, "admin")
        rnd = self._get("review_rounds", round_id)
        if rnd["status"] != "open":
            raise conflict(f"round is {rnd['status']}, cannot seal")
        now = utcnow()
        samples = self._all(
            "SELECT * FROM samples WHERE round_id=? ORDER BY blind_order",
            (round_id,))
        try:
            self.conn.execute("BEGIN")
            results = []
            for sample in samples:
                conflict_batches = self._sample_conflict_batches(sample["id"])
                # every score ever given to this sample, earliest first
                scores = self._all(
                    """SELECT s.* FROM scores s WHERE s.sample_id=?
                       ORDER BY s.created_at, s.id""",
                    (sample["id"],))
                # per group: earliest legal score only
                chosen: dict[int, sqlite3.Row] = {}
                for sc in scores:
                    gm = self._row(
                        """SELECT gm.* FROM group_members gm
                           JOIN review_groups g ON g.id = gm.group_id
                           WHERE g.round_id=? AND gm.group_id=?
                             AND gm.user_id=?""",
                        (round_id, sc["group_id"], sc["user_id"]))
                    if gm is None or gm["withdrawn_at"] is not None:
                        continue  # withdrawn reviewers' scores are not used
                    if sc["conflicted"]:
                        continue  # retained on record, excluded from ranking
                    if conflict_batches and self._row(
                            "SELECT 1 FROM conflicts WHERE user_id=? AND round_id=? "
                            "AND batch_id IN (%s)" %
                            ",".join("?" * len(conflict_batches)),
                            (sc["user_id"], round_id, *conflict_batches)):
                        continue  # conflicted score retained, not used
                    if sc["group_id"] not in chosen:
                        chosen[sc["group_id"]] = sc
                group_count = len(chosen)
                qualified = group_count >= 3  # at least three distinct groups
                median = median_int([sc["score"] for sc in chosen.values()]) \
                    if qualified else None
                snap_cur = self.conn.execute(
                    """INSERT INTO rank_snapshots(round_id, sample_id,
                         rank_position, median, group_count, qualified,
                         created_at) VALUES (?,?,?,?,?,?,?)""",
                    (round_id, sample["id"], None, median, group_count,
                     1 if qualified else 0, now))
                snapshot_id = snap_cur.lastrowid
                for sc in chosen.values():
                    self.conn.execute(
                        """INSERT INTO rank_snapshot_entries(snapshot_id,
                             group_id, user_id, score, created_at)
                           VALUES (?,?,?,?,?)""",
                        (snapshot_id, sc["group_id"], sc["user_id"],
                         sc["score"], sc["created_at"]))
                results.append({
                    "sample_id": sample["id"],
                    "blind_order": sample["blind_order"],
                    "qualified": qualified,
                    "median": median,
                    "group_count": group_count,
                    "snapshot_id": snapshot_id,
                })
            # fixed ordering: median desc, blind order asc on ties
            ranked = [r for r in results if r["qualified"]]
            ranked.sort(key=lambda r: (-r["median"], r["blind_order"]))
            for pos, r in enumerate(ranked, start=1):
                self.conn.execute(
                    "UPDATE rank_snapshots SET rank_position=? WHERE id=?",
                    (pos, r["snapshot_id"]))
            self.conn.execute(
                "UPDATE samples SET status='sealed' WHERE round_id=?",
                (round_id,))
            self.conn.execute(
                "UPDATE review_rounds SET status='sealed', sealed_at=? WHERE id=?",
                (now, round_id))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return dict(self._get("review_rounds", round_id))

    # ----- unblinding & authorization ---------------------------------------

    def _ranking_view(self, round_id: int, reveal: bool) -> list[dict]:
        # Once unblinded, the disclosed view is frozen: a later source
        # correction must never silently rewrite the ranking or the sources
        # shown for an already unblinded round.
        if reveal:
            rnd = self._row("SELECT * FROM review_rounds WHERE id=?",
                            (round_id,))
            if rnd and rnd["unblind_freeze_json"]:
                frozen = json.loads(rnd["unblind_freeze_json"])
                return frozen["ranking"]
        snaps = self._all(
            """SELECT rs.*, s.blind_code, s.blind_order, s.drinkable_note,
                      s.is_placeholder
               FROM rank_snapshots rs
               JOIN samples s ON s.id = rs.sample_id
               WHERE rs.round_id=? ORDER BY rs.rank_position IS NULL,
                    rs.rank_position, s.blind_order""",
            (round_id,))
        out = []
        for rs in snaps:
            item = {
                "sample_id": rs["sample_id"],
                "blind_code": rs["blind_code"],
                "blind_order": rs["blind_order"],
                "drinkable_note": rs["drinkable_note"],
                "rank_position": rs["rank_position"],
                "median": rs["median"],
                "qualified_group_count": rs["group_count"],
                "qualified": bool(rs["qualified"]),
            }
            entries = self._all(
                """SELECT e.*, g.name AS group_name FROM rank_snapshot_entries e
                   JOIN review_groups g ON g.id = e.group_id
                   WHERE e.snapshot_id=? ORDER BY e.id""",
                (rs["id"],))
            item["used_scores"] = [
                {"group_id": e["group_id"], "group_name": e["group_name"],
                 "user_id": e["user_id"], "score": e["score"],
                 "created_at": e["created_at"]}
                for e in entries]
            if reveal:
                comps = self._all(
                    """SELECT sc.*, b.code AS batch_code, b.submitter_id,
                              s.name AS submitter_name
                       FROM sample_components sc
                       JOIN raw_batches b ON b.id = sc.batch_id
                       JOIN submitters s ON s.id = b.submitter_id
                       WHERE sc.sample_id=? ORDER BY sc.id""",
                    (rs["sample_id"],))
                item["sources"] = [{
                    "batch_id": c["batch_id"],
                    "batch_code": c["batch_code"],
                    "submitter_id": c["submitter_id"],
                    "submitter_name": c["submitter_name"],
                    "recipe_weight_g": mg_to_grams(c["amount_mg"]),
                    "is_reference": bool(c["is_reference"]),
                } for c in comps]
                sample = self._get("samples", rs["sample_id"])
                item["sample_remaining_g"] = mg_to_grams(sample["remaining_mg"])
            out.append(item)
        return out

    def unblind_round(self, user, round_id: int) -> dict:
        require_role(user, "admin")
        rnd = self._get("review_rounds", round_id)
        if rnd["status"] != "sealed":
            raise conflict("only a sealed round can be unblinded")
        now = utcnow()
        freeze = {
            "round_id": round_id,
            "unblinded_at": now,
            "ranking": self._ranking_view(round_id, reveal=True),
        }
        self.conn.execute(
            """UPDATE review_rounds SET status='unblinded', unblinded_at=?,
                 unblind_freeze_json=? WHERE id=?""",
            (now, json.dumps(freeze, ensure_ascii=False, sort_keys=True), round_id))
        return dict(self._get("review_rounds", round_id))

    def authorize_round(self, user, round_id: int) -> dict:
        """Fix the effective ordering, sources and current available stock."""
        require_role(user, "admin")
        rnd = self._get("review_rounds", round_id)
        if rnd["status"] != "unblinded":
            raise conflict("only an unblinded round can be authorized")
        now = utcnow()
        ranking = self._ranking_view(round_id, reveal=True)
        try:
            self.conn.execute("BEGIN")
            for item in ranking:
                if not item["qualified"] or item["rank_position"] is None:
                    continue
                sample = self._get("samples", item["sample_id"])
                comps = self._all(
                    """SELECT sc.*, b.code AS batch_code, s.name AS submitter_name
                       FROM sample_components sc
                       JOIN raw_batches b ON b.id = sc.batch_id
                       JOIN submitters s ON s.id = b.submitter_id
                       WHERE sc.sample_id=? ORDER BY sc.id""",
                    (sample["id"],))
                freeze = {
                    "round_id": round_id,
                    "sample_id": sample["id"],
                    "blind_code": sample["blind_code"],
                    "blind_order": sample["blind_order"],
                    "rank_position": item["rank_position"],
                    "median": item["median"],
                    "qualified_group_count": item["qualified_group_count"],
                    "used_scores": item["used_scores"],
                    "sources": [{
                        "batch_id": c["batch_id"],
                        "batch_code": c["batch_code"],
                        "submitter_id": self._get("raw_batches", c["batch_id"])["submitter_id"],
                        "submitter_name": c["submitter_name"],
                        "recipe_weight_g": mg_to_grams(c["amount_mg"]),
                    } for c in comps],
                    "available_weights_g_at_authorization": {
                        str(b["id"]): mg_to_grams(b["available_mg"])
                        for b in self._all("SELECT id, available_mg FROM raw_batches")
                    },
                    "authorized_at": now,
                }
                self.conn.execute(
                    """INSERT INTO authorizations(round_id, sample_id, status,
                         freeze_json, authorized_at) VALUES (?,?, 'active', ?, ?)""",
                    (round_id, sample["id"],
                     json.dumps(freeze, ensure_ascii=False, sort_keys=True), now))
            self.conn.execute(
                "UPDATE review_rounds SET status='authorized', authorized_at=? "
                "WHERE id=?", (now, round_id))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return dict(self._get("review_rounds", round_id))

    # ----- production --------------------------------------------------------

    def produce(self, user, authorization_id: int, code: str,
                total_grams: float) -> dict:
        require_role(user, "production")
        auth = self._get("authorizations", authorization_id)
        if auth["status"] != "active":
            raise conflict(f"authorization is {auth['status']}")
        if self._row("SELECT 1 FROM production_batches WHERE code=?", (code,)):
            raise conflict("production batch code already exists")
        sample = self._get("samples", auth["sample_id"])
        total_mg = parse_grams_to_mg(total_grams, "total_weight_g")
        comps = self._all(
            "SELECT * FROM sample_components WHERE sample_id=? ORDER BY id",
            (sample["id"],))
        amounts = allocate_largest_remainder(
            total_mg, [c["amount_mg"] for c in comps])
        try:
            self.conn.execute("BEGIN")
            # stock check
            for c, amt in zip(comps, amounts):
                batch = self._get("raw_batches", c["batch_id"])
                if amt > batch["available_mg"]:
                    raise conflict(
                        f"raw batch {batch['code']} lacks stock: need "
                        f"{mg_to_grams(amt)} g, have "
                        f"{mg_to_grams(batch['available_mg'])} g")
            cur = self.conn.execute(
                """INSERT INTO production_batches(code, authorization_id,
                     sample_id, total_mg, status, produced_at)
                   VALUES (?,?,?,?,'normal',?)""",
                (code, authorization_id, sample["id"], total_mg, utcnow()))
            pb_id = cur.lastrowid
            for c, amt in zip(comps, amounts):
                batch = self._get("raw_batches", c["batch_id"])
                self.conn.execute(
                    """INSERT INTO production_inputs(production_batch_id,
                         batch_id, submitter_id_snapshot, amount_mg)
                       VALUES (?,?,?,?)""",
                    (pb_id, batch["id"], batch["submitter_id"], amt))
                self._post_ledger(
                    "production_out", batch["id"], batch["submitter_id"], -amt,
                    sample_id=sample["id"], production_batch_id=pb_id,
                    destination=f"正式生产批 {code}",
                    note=f"按授权 {auth['id']} 配方比例投料")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.production_batch_view(self._get("production_batches", pb_id))

    def production_batch_view(self, row: sqlite3.Row) -> dict:
        inputs = self._all(
            """SELECT pi.*, b.code AS batch_code FROM production_inputs pi
               JOIN raw_batches b ON b.id=pi.batch_id
               WHERE pi.production_batch_id=? ORDER BY pi.id""",
            (row["id"],))
        return {
            "id": row["id"],
            "code": row["code"],
            "authorization_id": row["authorization_id"],
            "sample_id": row["sample_id"],
            "total_weight_g": mg_to_grams(row["total_mg"]),
            "status": row["status"],
            "produced_at": row["produced_at"],
            "inputs": [{
                "batch_id": i["batch_id"],
                "batch_code": i["batch_code"],
                "submitter_id_snapshot": i["submitter_id_snapshot"],
                "weight_g": mg_to_grams(i["amount_mg"]),
            } for i in inputs],
        }

    def production_list(self, user) -> list[dict]:
        require_any(user, "admin", "production")
        auths = self._all(
            """SELECT a.*, s.blind_code, s.blind_order FROM authorizations a
               JOIN samples s ON s.id = a.sample_id
               ORDER BY a.id""")
        out = []
        for a in auths:
            freeze = json.loads(a["freeze_json"])
            produced = self._all(
                "SELECT * FROM production_batches WHERE authorization_id=?",
                (a["id"],))
            out.append({
                "authorization_id": a["id"],
                "round_id": a["round_id"],
                "status": a["status"],
                "withdraw_reason": a["withdraw_reason"],
                "blind_code": a["blind_code"],
                "blind_order": a["blind_order"],
                "fixed_rank_position": freeze["rank_position"],
                "median": freeze["median"],
                "sources": freeze["sources"],
                "available_weights_g_at_authorization":
                    freeze["available_weights_g_at_authorization"],
                "authorized_at": a["authorized_at"],
                "withdrawn_at": a["withdrawn_at"],
                "production_batches": [
                    self.production_batch_view(p) for p in produced],
            })
        return out

    # ----- source correction -------------------------------------------------

    def correct_source(self, user, batch_id: int, new_submitter_id: int,
                       reason: str = "") -> dict:
        """Correct the origin of a raw batch.

        * no formal投料 yet -> authorization withdrawn, supplementary review
          under the new relationship required;
        * already投入 -> facts retained, finished goods enter recheck;
        * old scores and old rankings are never overwritten.
        """
        require_role(user, "admin")
        batch = self._get("raw_batches", batch_id)
        new_sub = self._get("submitters", new_submitter_id)
        if new_submitter_id == batch["submitter_id"]:
            raise bad("new submitter is identical to the current one")
        now = utcnow()
        # Serialize with the consignment settlement writes (sales/refunds/
        # instructions/receipts/cancellations): the correction and the
        # allocation transfer it triggers must share one total order with
        # every concurrent ledger operation.
        WRITE_LOCK.acquire()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            # Re-read under the write lock so a concurrent correction cannot
            # make the stale pre-lock snapshot the basis of this correction.
            batch = self._get("raw_batches", batch_id)
            if new_submitter_id == batch["submitter_id"]:
                raise bad("new submitter is identical to the current one")
            cur = self.conn.execute(
                """INSERT INTO source_corrections(batch_id, old_submitter_id,
                     new_submitter_id, reason, corrected_at, processed)
                   VALUES (?,?,?,?,?,1)""",
                (batch_id, batch["submitter_id"], new_submitter_id,
                 reason, now))
            correction_id = cur.lastrowid
            self.conn.execute(
                "UPDATE raw_batches SET submitter_id=? WHERE id=?",
                (new_submitter_id, batch_id))
            self.conn.execute(
                """INSERT INTO ledger_entries(ts, entry_type, batch_id,
                     submitter_id, sample_id, portion_id,
                     production_batch_id, amount_mg, balance_after_mg,
                     destination, note)
                   VALUES (?,?,?,?,?,?,?,0,?,?,?)""",
                (now, "correction", batch_id, new_submitter_id, None, None,
                 None, batch["available_mg"],
                 "原料来源纠错（记账主体变更，重量不变）",
                 f"旧提交者 {batch['submitter_id']} -> 新提交者 "
                 f"{new_submitter_id}: {reason}"))

            affected_samples = self._all(
                "SELECT DISTINCT sample_id FROM sample_components WHERE batch_id=?",
                (batch_id,))
            affected_sample_ids = [r["sample_id"] for r in affected_samples]
            affected_round_ids = [r[0] for r in self._all(
                f"""SELECT DISTINCT s.round_id FROM samples s
                    WHERE s.id IN ({','.join('?' * len(affected_sample_ids))})""",
                tuple(affected_sample_ids))] if affected_sample_ids else []

            # 1) authorizations touching this tea
            for sample_id in affected_sample_ids:
                auth = self._row(
                    "SELECT * FROM authorizations WHERE sample_id=?",
                    (sample_id,))
                if auth is None:
                    continue
                produced = self._all(
                    "SELECT * FROM production_batches WHERE authorization_id=?",
                    (auth["id"],))
                if not produced:
                    # not投料 yet: withdraw and demand re-review
                    self.conn.execute(
                        """UPDATE authorizations SET status='withdrawn',
                             withdrawn_at=?, withdraw_reason=? WHERE id=?""",
                        (now, f"原料批 {batch['code']} 来源纠错，授权撤回，"
                               f"需按新关系补评 (correction {correction_id})",
                         auth["id"]))
                else:
                    # already投料: facts kept, finished goods into recheck
                    recheck_batch_ids = []
                    for pb in produced:
                        self.conn.execute(
                            "UPDATE production_batches SET status='in_recheck' "
                            "WHERE id=?", (pb["id"],))
                        self.conn.execute(
                            """INSERT OR IGNORE INTO recheck_items(
                                 source_correction_id, production_batch_id,
                                 status, note, created_at)
                               VALUES (?,?,'open',?,?)""",
                            (correction_id, pb["id"],
                             f"含来源被纠错的原料批 {batch['code']}", now))
                        recheck_batch_ids.append(pb["id"])
                    # 成品复核：散货立即退出配货范围，含该批的已拣包整包
                    # 暂扣，并按当前库存重新判断待拣领用申请。
                    from .requisition import after_recheck_batches_opened
                    after_recheck_batches_opened(self.conn, recheck_batch_ids)

            # 2) supplementary review round for all sealed samples containing
            #    the corrected batch (new relationship, new blind ordering)
            if affected_round_ids:
                sup_cur = self.conn.execute(
                    """INSERT INTO review_rounds(code, kind, parent_round_id,
                         source_correction_id, status, created_at)
                       VALUES (?, 'supplementary', NULL, ?, 'open', ?)""",
                    (f"R-CORR-{correction_id}", correction_id, now))
                sup_round_id = sup_cur.lastrowid
                n = 0
                for old_sample_id in affected_sample_ids:
                    old_sample = self._get("samples", old_sample_id)
                    old_rnd = self._get("review_rounds", old_sample["round_id"])
                    if old_rnd["status"] == "open":
                        continue  # not sealed yet: normal open-round edits apply
                    n += 1
                    self.conn.execute(
                        """INSERT INTO samples(round_id, blind_code, blind_order,
                             drinkable_note, total_mg, remaining_mg,
                             is_placeholder, status, created_at)
                           VALUES (?,?,?,?,?,0,1,'ready',?)""",
                        (sup_round_id, f"B{n:03d}", n,
                         old_sample["drinkable_note"],
                         old_sample["total_mg"], now))
                    new_id = self.conn.execute(
                        "SELECT last_insert_rowid()").fetchone()[0]
                    for c in self._all(
                            "SELECT * FROM sample_components WHERE sample_id=?",
                            (old_sample_id,)):
                        self.conn.execute(
                            """INSERT INTO sample_components(sample_id, batch_id,
                                 amount_mg, remaining_mg, is_reference)
                               VALUES (?,?,?,0,1)""",
                            (new_id, c["batch_id"], c["amount_mg"]))
            # 代销结算：来源更正后，所有含该原茶批的销售按新归属重算分账，
            # 应得款随归属转移（含此前已付过款的销售）。
            from .settlement import recompute_for_correction
            recompute_for_correction(self.conn, correction_id, batch_id)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            WRITE_LOCK.release()
        return dict(self._get("source_corrections", correction_id))

    def list_corrections(self, user) -> list[dict]:
        require_any(user, "admin", "production")
        return [dict(r) for r in self._all(
            "SELECT * FROM source_corrections ORDER BY id")]

    def recheck_list(self, user) -> list[dict]:
        require_any(user, "admin", "production")
        rows = self._all(
            """SELECT r.*, pb.code AS production_code,
                      sc.batch_id AS corrected_batch_id,
                      b.code AS corrected_batch_code
               FROM recheck_items r
               JOIN production_batches pb ON pb.id = r.production_batch_id
               JOIN source_corrections sc ON sc.id = r.source_correction_id
               JOIN raw_batches b ON b.id = sc.batch_id
               ORDER BY r.id""")
        return [dict(r) for r in rows]

    def resolve_recheck(self, user, recheck_id: int, note: str = "") -> dict:
        require_role(user, "admin")
        # Serialize with requisition / settlement writes so the hold release
        # and the re-judgement of waiting requests share one total order.
        WRITE_LOCK.acquire()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            item = self._get("recheck_items", recheck_id)
            if item["status"] != "open":
                raise conflict("recheck item already resolved")
            self.conn.execute(
                """UPDATE recheck_items SET status='resolved', note=?,
                     resolved_at=? WHERE id=?""",
                ((item["note"] or "") + f" | 复核结论: {note}", utcnow(),
                 recheck_id))
            restored_batch_ids: list[int] = []
            remaining = self._row(
                "SELECT COUNT(*) c FROM recheck_items WHERE production_batch_id=? "
                "AND status='open'", (item["production_batch_id"],))["c"]
            if remaining == 0:
                self.conn.execute(
                    "UPDATE production_batches SET status='normal' WHERE id=?",
                    (item["production_batch_id"],))
                restored_batch_ids.append(item["production_batch_id"])
            # 复核结束：暂扣包在其涉及批次全部结束后恢复，按当前库存重判
            # 待拣领用申请。
            from .requisition import after_recheck_batches_resolved
            after_recheck_batches_resolved(self.conn, restored_batch_ids)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            WRITE_LOCK.release()
        return dict(self._get("recheck_items", recheck_id))

    # ----- views --------------------------------------------------------------

    def sample_detail(self, sample: sqlite3.Row, user) -> dict:
        comps = self._all(
            """SELECT sc.*, b.code AS batch_code, s.name AS submitter_name
               FROM sample_components sc
               JOIN raw_batches b ON b.id = sc.batch_id
               JOIN submitters s ON s.id = b.submitter_id
               WHERE sc.sample_id=? ORDER BY sc.id""",
            (sample["id"],))
        portions = self._all(
            "SELECT * FROM sample_portions WHERE sample_id=? ORDER BY seq",
            (sample["id"],))
        return {
            "id": sample["id"],
            "round_id": sample["round_id"],
            "blind_code": sample["blind_code"],
            "blind_order": sample["blind_order"],
            "drinkable_note": sample["drinkable_note"],
            "status": sample["status"],
            "is_placeholder": bool(sample["is_placeholder"]),
            "total_weight_g": mg_to_grams(sample["total_mg"]),
            "remaining_weight_g": mg_to_grams(sample["remaining_mg"]),
            "components": [{
                "batch_id": c["batch_id"],
                "batch_code": c["batch_code"],
                "submitter_name": c["submitter_name"],
                "weight_g": mg_to_grams(c["amount_mg"]),
                "remaining_in_sample_g": mg_to_grams(c["remaining_mg"]),
                "is_reference": bool(c["is_reference"]),
            } for c in comps],
            "portions": [{
                "seq": p["seq"],
                "ratio": f"{p['ratio_num']}/{p['ratio_den']}",
                "amount_g": mg_to_grams(p["amount_mg"]),
                "purpose": p["purpose"],
            } for p in portions],
        }

    def list_samples(self, user, round_id: int) -> list[dict]:
        require_any(user, "admin", "production", "reviewer")
        rnd = self._get("review_rounds", round_id)
        rows = self._all(
            "SELECT * FROM samples WHERE round_id=? ORDER BY blind_order",
            (round_id,))
        reveal = rnd["status"] in ("unblinded", "authorized") and \
            set(user["roles"].split(",")) & {"admin", "production"}
        return [self._sample_view(s, rnd, user, reveal) for s in rows]

    def _sample_view(self, sample: sqlite3.Row, rnd: sqlite3.Row,
                     user: dict, reveal: bool) -> dict:
        base = {
            "sample_id": sample["id"],
            "blind_code": sample["blind_code"],
            "blind_order": sample["blind_order"],
            "drinkable_note": sample["drinkable_note"],
            "is_placeholder": bool(sample["is_placeholder"]),
            "status": sample["status"],
        }
        if reveal:
            detail = self.sample_detail(sample, user)
            base["sources"] = detail["components"]
            base["remaining_weight_g"] = detail["remaining_weight_g"]
        if rnd["status"] != "open":
            snap = self._row(
                "SELECT * FROM rank_snapshots WHERE sample_id=?",
                (sample["id"],))
            base["ranking"] = {
                "rank_position": snap["rank_position"],
                "median": snap["median"],
                "qualified_group_count": snap["group_count"],
                "qualified": bool(snap["qualified"]),
            } if snap else None
        return base

    def blind_view(self, user, round_id: int) -> dict:
        """Reviewer view before unblinding: blind numbers + drink conditions."""
        require_role(user, "reviewer")
        rnd = self._get("review_rounds", round_id)
        samples = self._all(
            "SELECT * FROM samples WHERE round_id=? ORDER BY blind_order",
            (round_id,))
        membership = self._row(
            """SELECT gm.*, g.id AS gid, g.name AS gname FROM group_members gm
               JOIN review_groups g ON g.id = gm.group_id
               WHERE g.round_id=? AND gm.user_id=?""",
            (round_id, user["id"]))
        my_scores = {
            r["sample_id"]: dict(r)
            for r in self._all("SELECT * FROM scores WHERE user_id=?",
                                (user["id"],))}
        conflicts = [r["batch_id"] for r in self._all(
            "SELECT batch_id FROM conflicts WHERE user_id=? AND round_id=?",
            (user["id"], round_id))]
        items = []
        for s in samples:
            sample_conflicts = self._sample_conflict_batches(s["id"])
            item = {
                "sample_id": s["id"],
                "blind_code": s["blind_code"],
                "blind_order": s["blind_order"],
                "drinkable_note": s["drinkable_note"],
                "already_scored": s["id"] in my_scores,
                "has_conflict": bool(sample_conflicts & set(conflicts)),
            }
            items.append(item)
        return {
            "round_id": round_id,
            "round_status": rnd["status"],
            "group": None if membership is None else {
                "group_id": membership["gid"],
                "name": membership["gname"],
                "withdrawn": membership["withdrawn_at"] is not None,
            },
            "note": ("评审人员在封定前只能读取盲号与可饮条件；来源在揭盲前"
                     "不可见") if rnd["status"] == "open" else
                    "本轮已封定，评分关闭；揭盲前来源仍不可见",
            "samples": items,
        }

    def round_detail(self, user, round_id: int) -> dict:
        require_any(user, "admin", "production", "reviewer", "submitter")
        rnd = dict(self._get("review_rounds", round_id))
        reveal = rnd["status"] in ("unblinded", "authorized") and \
            set(user["roles"].split(",")) & {"admin", "production"}
        if rnd["status"] != "open":
            rnd["ranking"] = self._ranking_view(round_id, reveal=reveal)
            if rnd.get("unblind_freeze_json"):
                rnd["unblind_freeze"] = json.loads(rnd["unblind_freeze_json"])
        return rnd

    def groups_view(self, user, round_id: int) -> list[dict]:
        require_any(user, "admin", "production", "reviewer")
        groups = self._all(
            "SELECT * FROM review_groups WHERE round_id=? ORDER BY id",
            (round_id,))
        out = []
        for g in groups:
            members = self._all(
                "SELECT * FROM group_members WHERE group_id=? ORDER BY id",
                (g["id"],))
            out.append({
                "group_id": g["id"],
                "name": g["name"],
                "qualified": bool(g["qualified"]),
                "members": [{
                    "member_id": m["id"],
                    "user_id": m["user_id"],
                    "is_backfill": bool(m["is_backfill"]),
                    "joined_at": m["joined_at"],
                    "withdrawn_at": m["withdrawn_at"],
                } for m in members],
            })
        return out

    def my_conflicts(self, user) -> list[dict]:
        require_role(user, "reviewer")
        rows = self._all(
            """SELECT c.*, b.code AS batch_code FROM conflicts c
               JOIN raw_batches b ON b.id=c.batch_id WHERE c.user_id=?
               ORDER BY c.id""", (user["id"],))
        return [dict(r) for r in rows]
