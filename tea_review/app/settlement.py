"""Consignment settlement (代销结算) domain service.

The station sells the formally produced blended tea on behalf of the raw-tea
workshops and keeps, on the same ledger, the payment instructions issued to
finance and the bank receipts actually arriving.

Rules implemented here
----------------------
* A sale registers a business number, an existing formal production batch,
  the sold weight (positive integer milligrams via the grams HTTP layer) and
  the actually received money (positive integer cents).  Several sales may
  reference one production batch; cumulative sold weight never exceeds the
  batch's total weight.
* Refunds are registered by refund number against one sale (partial or full).
  Cumulative refunds never exceed the received amount and refunds do not
  restore sellable weight.
* A sale is split from its CURRENT net received amount
  (received - refunds) across the ACTUAL production input raw batches
  (``production_inputs`` weights) by weight share: each raw batch is first
  floored to whole cents, then the leftover cents are distributed by largest
  fractional remainder; equal remainders tie-break on the smaller raw batch
  id.  Every line is attributed to the raw batch's CURRENT registered
  submitter, so a source correction transfers the related sales' due money
  (including sales already paid) to the new workshop.
* A payment instruction lists several workshops with positive cent amounts.
  For each workshop the new amount may not exceed
      earned(current allocation) - received(bank receipts)
                            - instruction_open(un-settled items)
  Any line that is short rejects the WHOLE instruction.
* Bank receipts are registered per instruction item, possibly several
  partial arrivals; one receipt cannot exceed the item's currently unsettled
  amount and is always booked to the item's original payee.
* When the station confirms the un-arrived remainder will never be paid it
  can cancel that remainder; cancellation never changes received amounts.
* Negative workshop balances (from refunds, corrections or receipts) remain
  on the workshop account and offset future income.
* Every new write accepts a request number (body ``request_id`` or
  ``Idempotency-Key``/``X-Request-Id`` header).  Re-sending the same number
  with identical content returns the original result; the same number with
  different content is rejected (409).

Persistence is SQLite only; every state change is committed in an
``immediate_transaction`` and survives restart.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

from .db import utcnow
from .services import (
    ApiError,
    bad,
    conflict,
    forbidden,
    mg_to_grams,
    not_found,
    parse_grams_to_mg,
    require_role,
)
from .stocktake import record_movements
from .tx import immediate_transaction

# ---------------------------------------------------------------------------
# arithmetic
# ---------------------------------------------------------------------------


def parse_cents(value: Any, field: str) -> int:
    """Money on the wire is integer cents; reject floats/bools/non-positive."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad(f"{field} must be a positive integer amount in cents (整数分)")
    if value <= 0:
        raise bad(f"{field} must be positive")
    return value


def allocate_cents_by_inputs(
    net_cents: int, inputs: list[tuple[int, int]]
) -> list[int]:
    """Split *net_cents* across inputs ``[(batch_id, weight_mg), ...]``.

    Returns one cent amount per input in the same order.  Floor-to-cent
    first; leftover cents go to the largest fractional remainder
    (``(net * w) mod W`` compared on the common denominator W); ties are
    broken by smaller ``batch_id``.  The returned amounts sum exactly to
    ``net_cents``.
    """
    if not isinstance(net_cents, int) or isinstance(net_cents, bool) or net_cents < 0:
        raise ValueError("net_cents must be a non-negative integer")
    if not inputs:
        raise bad("production batch has no raw-material inputs to split against")
    total_w = sum(w for _, w in inputs)
    if total_w <= 0:
        raise bad("production input weights sum to zero")
    floors = [(net_cents * w) // total_w for _, w in inputs]
    leftover = net_cents - sum(floors)
    frac_num = [(net_cents * w) % total_w for _, w in inputs]
    # fractional remainder desc; exact tie -> smaller batch id first.
    order = sorted(
        range(len(inputs)),
        key=lambda i: (-frac_num[i], inputs[i][0]),
    )
    out = floors[:]
    for i in order[:leftover]:
        out[i] += 1
    if sum(out) != net_cents:  # defensive; cannot happen by construction
        raise RuntimeError("allocation sum mismatch")
    return out


def recompute_sale_allocation(
    conn, sale_id: int, reason: str, ref: Optional[str] = None
) -> int:
    """Create a new allocation run for *sale_id* from its current net amount.

    Reads the production batch's actual inputs and the raw batches' current
    submitters.  Returns the new run id.  Runs inside the caller's
    transaction (the caller owns BEGIN/COMMIT).
    """
    sale = conn.execute(
        "SELECT * FROM consignment_sales WHERE id=?", (sale_id,)
    ).fetchone()
    if sale is None:
        raise not_found(f"sale {sale_id} does not exist")
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM sale_refunds "
        "WHERE sale_id=?",
        (sale_id,),
    ).fetchone()["c"]
    net_cents = sale["received_cents"] - refunded
    if net_cents < 0:
        raise conflict("refund total exceeds the sale received amount")

    input_rows = conn.execute(
        """SELECT pi.batch_id AS batch_id, pi.amount_mg AS amount_mg
           FROM production_inputs pi
           WHERE pi.production_batch_id=?
           ORDER BY pi.id""",
        (sale["production_batch_id"],),
    ).fetchall()
    inputs = [(r["batch_id"], r["amount_mg"]) for r in input_rows]
    amounts = allocate_cents_by_inputs(net_cents, inputs)

    version = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM allocation_runs "
        "WHERE sale_id=?",
        (sale_id,),
    ).fetchone()["v"]
    run_cur = conn.execute(
        """INSERT INTO allocation_runs(sale_id, version, net_cents, reason,
             ref, created_at)
           VALUES (?,?,?,?,?,?)""",
        (sale_id, version, net_cents, reason, ref, utcnow()),
    )
    run_id = run_cur.lastrowid
    for (batch_id, _weight_mg), cents in zip(inputs, amounts):
        batch = conn.execute(
            "SELECT submitter_id FROM raw_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise not_found(f"raw batch {batch_id} referenced by production input")
        conn.execute(
            """INSERT INTO allocation_lines(run_id, sale_id, batch_id,
                 amount_cents, payee_submitter_id)
               VALUES (?,?,?,?,?)""",
            (run_id, sale_id, batch_id, cents, batch["submitter_id"]),
        )
    conn.execute(
        "UPDATE consignment_sales SET current_run_id=? WHERE id=?",
        (run_id, sale_id),
    )
    return run_id


def recompute_for_correction(conn, correction_id: int, batch_id: int) -> list[int]:
    """Re-attribute every sale whose production batch used the corrected raw
    batch.  Amounts stay tied to the current net received; only the payee
    (current submitter) changes via a fresh allocation run."""
    rows = conn.execute(
        """SELECT DISTINCT cs.id AS sale_id
           FROM consignment_sales cs
           JOIN production_inputs pi
             ON pi.production_batch_id = cs.production_batch_id
           WHERE pi.batch_id=?
           ORDER BY cs.id""",
        (batch_id,),
    ).fetchall()
    sale_ids = [r["sale_id"] for r in rows]
    for sale_id in sale_ids:
        recompute_sale_allocation(
            conn, sale_id, "source_correction", ref=f"correction-{correction_id}"
        )
    return sale_ids


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------


class SettlementService:
    def __init__(self, conn):
        self.conn = conn

    # ----- small helpers --------------------------------------------------

    def _row(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchall()

    def _get(self, table: str, obj_id: int):
        row = self._row(f"SELECT * FROM {table} WHERE id=?", (obj_id,))
        if row is None:
            raise not_found(f"{table} {obj_id} does not exist")
        return row

    def _write(self, user: dict, request_id: Optional[str], scope: str,
               payload: dict, action):
        """Run an admin write with idempotency replay inside one serialized
        immediate transaction.  *action* performs validation + writes and
        returns a JSON-serialisable result dict."""
        require_role(user, "admin")
        rid = (request_id or "").strip() or None
        digest = None
        if rid is not None:
            digest = hashlib.sha256(
                json.dumps(
                    {"scope": scope, "payload": payload},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        with immediate_transaction(self.conn):
            if rid is not None:
                rec = self._row(
                    "SELECT request_hash, response_json FROM idempotency_keys "
                    "WHERE request_id=?",
                    (rid,),
                )
                if rec is not None:
                    if rec["request_hash"] != digest:
                        raise conflict(
                            f"请求编号 {rid} 已用于内容不同的写操作，同号改内容被拒绝"
                        )
                    return json.loads(rec["response_json"])
            result = action()
            if rid is not None:
                self.conn.execute(
                    """INSERT INTO idempotency_keys(request_id, scope,
                         request_hash, response_json, created_at)
                       VALUES (?,?,?,?,?)""",
                    (rid, scope, digest,
                     json.dumps(result, ensure_ascii=False, default=str),
                     utcnow()),
                )
            return result

    @staticmethod
    def _next_no(prefix: str, table: str, conn) -> str:
        n = conn.execute(
            f"SELECT COALESCE(MAX(id), 0) + 1 AS n FROM {table}"
        ).fetchone()["n"]
        return f"{prefix}-{n:06d}"

    # ----- workshop account / reconciliation -----------------------------

    def workshop_balance(self, submitter_id: int) -> dict:
        """Current account of one workshop.

        earned_cents            : current allocation lines attributed to the
                                  workshop's CURRENT relationship
        received_cents          : all bank receipts booked to instructions
                                  whose original payee is this workshop
        instruction_open_cents  : instructed cents not yet received and not
                                  canceled (per item amount - canceled - receipts)
        balance_cents           : earned - received - instruction_open; this is
                                  the maximum amount of a NEW instruction the
                                  workshop may receive.  May be negative and
                                  then offsets future income.
        """
        earned = self._row(
            """SELECT COALESCE(SUM(al.amount_cents), 0) AS c
               FROM allocation_lines al
               JOIN consignment_sales cs ON cs.current_run_id = al.run_id
               WHERE al.payee_submitter_id=?""",
            (submitter_id,),
        )["c"]
        received = self._row(
            "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM bank_receipts "
            "WHERE submitter_id=?",
            (submitter_id,),
        )["c"]
        open_cents = self._row(
            """SELECT COALESCE(SUM(pii.amount_cents - pii.canceled_cents -
                   (SELECT COALESCE(SUM(br.amount_cents), 0)
                      FROM bank_receipts br WHERE br.item_id = pii.id)), 0) AS c
               FROM payment_instruction_items pii
               WHERE pii.submitter_id=?""",
            (submitter_id,),
        )["c"]
        canceled = self._row(
            "SELECT COALESCE(SUM(canceled_cents), 0) AS c "
            "FROM payment_instruction_items WHERE submitter_id=?",
            (submitter_id,),
        )["c"]
        return {
            "submitter_id": submitter_id,
            "earned_cents": int(earned),
            "received_cents": int(received),
            "instruction_open_cents": int(open_cents),
            "canceled_cents": int(canceled),
            "balance_cents": int(earned - received - open_cents),
        }

    def workshop_reconciliation(self, user: dict) -> list[dict]:
        require_role(user, "admin")
        subs = self._all("SELECT * FROM submitters ORDER BY code, id")
        out = []
        for s in subs:
            acct = self.workshop_balance(s["id"])
            acct.update({
                "code": s["code"],
                "name": s["name"],
                "created_at": s["created_at"],
                "instruction_count": self._row(
                    """SELECT COUNT(DISTINCT pi.id) AS c
                       FROM payment_instructions pi
                       JOIN payment_instruction_items pii ON pii.instruction_id=pi.id
                       WHERE pii.submitter_id=?""",
                    (s["id"],),
                )["c"],
                "receipt_count": self._row(
                    "SELECT COUNT(*) AS c FROM bank_receipts WHERE submitter_id=?",
                    (s["id"],),
                )["c"],
            })
            out.append(acct)
        return out

    def my_settlement(self, user: dict) -> dict:
        """Submitter-facing view of their own settlement only."""
        require_role(user, "submitter")
        sid = user["submitter_id"]
        if not sid:
            raise forbidden("该账号未关联原茶作坊，无法查看结算")
        sub = self._get("submitters", sid)
        acct = self.workshop_balance(sid)

        line_rows = self._all(
            """SELECT al.id AS line_id, al.sale_id, al.batch_id,
                      al.amount_cents AS my_amount_cents, al.run_id,
                      cs.sale_no, cs.note AS sale_note, cs.created_at AS sale_at,
                      cs.received_cents AS sale_received_cents,
                      pb.code AS production_code, pb.id AS production_batch_id,
                      ar.net_cents AS sale_net_cents, ar.version AS run_version,
                      (SELECT pi.amount_mg FROM production_inputs pi
                         WHERE pi.production_batch_id=cs.production_batch_id
                           AND pi.batch_id=al.batch_id) AS input_mg
               FROM allocation_lines al
               JOIN consignment_sales cs ON cs.current_run_id = al.run_id
               JOIN allocation_runs ar ON ar.id = al.run_id
               JOIN production_batches pb ON pb.id = cs.production_batch_id
               WHERE al.payee_submitter_id=?
               ORDER BY cs.id, al.id""",
            (sid,),
        )
        sales_map: dict[int, dict] = {}
        for r in line_rows:
            item = sales_map.setdefault(r["sale_id"], {
                "sale_id": r["sale_id"],
                "sale_no": r["sale_no"],
                "production_batch_id": r["production_batch_id"],
                "production_code": r["production_code"],
                "sold_at": r["sale_at"],
                "received_cents": r["sale_received_cents"],
                "net_cents": r["sale_net_cents"],
                "allocation_version": r["run_version"],
                "my_lines": [],
            })
            item["my_lines"].append({
                "batch_id": r["batch_id"],
                "batch_code": self._get("raw_batches", r["batch_id"])["code"],
                "input_weight_g": mg_to_grams(r["input_mg"] or 0),
                "amount_cents": r["my_amount_cents"],
            })
        # Refunds of sales currently attributed (in whole or part) to this
        # workshop; historical runs no longer current are not shown as mine.
        refund_rows = self._all(
            """SELECT rf.*, cs.sale_no FROM sale_refunds rf
               JOIN consignment_sales cs ON cs.id=rf.sale_id
               WHERE cs.id IN (
                   SELECT cs2.id FROM consignment_sales cs2
                   JOIN allocation_lines al ON al.run_id = cs2.current_run_id
                   WHERE al.payee_submitter_id=?)
               ORDER BY rf.id""",
            (sid,),
        )
        refunds = [{
            "refund_no": r["refund_no"],
            "sale_id": r["sale_id"],
            "sale_no": r["sale_no"],
            "amount_cents": r["amount_cents"],
            "note": r["note"],
            "created_at": r["created_at"],
        } for r in refund_rows]

        item_rows = self._all(
            """SELECT pii.*, pi.instruction_no, pi.note AS instruction_note,
                      pi.created_at AS instruction_at
               FROM payment_instruction_items pii
               JOIN payment_instructions pi ON pi.id=pii.instruction_id
               WHERE pii.submitter_id=?
               ORDER BY pi.id, pii.id""",
            (sid,),
        )
        instructions = []
        for it in item_rows:
            instructions.append(self._item_view(it, include_instruction_header=True))
        receipts = [{
            "receipt_no": r["receipt_no"],
            "item_id": r["item_id"],
            "amount_cents": r["amount_cents"],
            "arrived_at": r["arrived_at"],
            "note": r["note"],
            "created_at": r["created_at"],
        } for r in self._all(
            "SELECT * FROM bank_receipts WHERE submitter_id=? ORDER BY id", (sid,))]
        cancellations = [{
            "item_id": r["item_id"],
            "amount_cents": r["amount_cents"],
            "reason": r["reason"],
            "created_at": r["created_at"],
        } for r in self._all(
            """SELECT c.* FROM instruction_cancellations c
               JOIN payment_instruction_items pii ON pii.id=c.item_id
               WHERE pii.submitter_id=? ORDER BY c.id""",
            (sid,))]
        return {
            "submitter": {"id": sub["id"], "code": sub["code"], "name": sub["name"]},
            "account": acct,
            "sales": list(sales_map.values()),
            "refunds": refunds,
            "instructions": instructions,
            "receipts": receipts,
            "cancellations": cancellations,
            "note": ("应得款按销售当前净实收与实际投料占比分账，并随原料来源"
                     "更正转移；回单按原指令记给原收款人；负余额抵扣后续收入。"),
        }

    # ----- views ----------------------------------------------------------

    def _refund_views(self, sale_id: int) -> list[dict]:
        rows = self._all(
            "SELECT * FROM sale_refunds WHERE sale_id=? ORDER BY id", (sale_id,))
        return [{
            "id": r["id"],
            "refund_no": r["refund_no"],
            "amount_cents": r["amount_cents"],
            "note": r["note"],
            "created_at": r["created_at"],
        } for r in rows]

    def build_sale_view(self, sale_row, *, history: bool = False) -> dict:
        sale = sale_row
        pb = self._get("production_batches", sale["production_batch_id"])
        refunds = self._refund_views(sale["id"])
        refunded = sum(r["amount_cents"] for r in refunds)
        run = self._row(
            "SELECT * FROM allocation_runs WHERE id=?", (sale["current_run_id"],))
        lines = self._all(
            """SELECT al.*, b.code AS batch_code, b.id AS batch_id_ref,
                      s.code AS submitter_code, s.name AS submitter_name
               FROM allocation_lines al
               JOIN raw_batches b ON b.id=al.batch_id
               JOIN submitters s ON s.id=al.payee_submitter_id
               WHERE al.run_id=? ORDER BY al.id""",
            (sale["current_run_id"],),
        ) if sale["current_run_id"] is not None else []
        allocation = [{
            "batch_id": l["batch_id"],
            "batch_code": l["batch_code"],
            "submitter_id": l["payee_submitter_id"],
            "submitter_code": l["submitter_code"],
            "submitter_name": l["submitter_name"],
            "amount_cents": l["amount_cents"],
        } for l in lines]
        out = {
            "id": sale["id"],
            "sale_no": sale["sale_no"],
            "production_batch_id": sale["production_batch_id"],
            "production_code": pb["code"],
            "production_total_weight_g": mg_to_grams(pb["total_mg"]),
            "sold_weight_mg": sale["sold_mg"],
            "sold_weight_g": mg_to_grams(sale["sold_mg"]),
            "received_cents": sale["received_cents"],
            "refunded_cents": refunded,
            "net_cents": sale["received_cents"] - refunded,
            "note": sale["note"],
            "created_at": sale["created_at"],
            "allocation_run_id": sale["current_run_id"],
            "allocation_version": run["version"] if run else None,
            "allocation_reason": run["reason"] if run else None,
            "allocation": allocation,
            "refunds": refunds,
        }
        if history:
            runs = self._all(
                "SELECT * FROM allocation_runs WHERE sale_id=? ORDER BY version",
                (sale["id"],))
            out["allocation_runs"] = []
            for r in runs:
                rlines = self._all(
                    """SELECT al.*, b.code AS batch_code,
                              s.code AS submitter_code, s.name AS submitter_name
                       FROM allocation_lines al
                       JOIN raw_batches b ON b.id=al.batch_id
                       JOIN submitters s ON s.id=al.payee_submitter_id
                       WHERE al.run_id=? ORDER BY al.id""",
                    (r["id"],))
                out["allocation_runs"].append({
                    "run_id": r["id"],
                    "version": r["version"],
                    "net_cents": r["net_cents"],
                    "reason": r["reason"],
                    "ref": r["ref"],
                    "created_at": r["created_at"],
                    "lines": [{
                        "batch_id": l["batch_id"],
                        "batch_code": l["batch_code"],
                        "amount_cents": l["amount_cents"],
                        "payee_submitter_id": l["payee_submitter_id"],
                        "payee_code": l["submitter_code"],
                        "payee_name": l["submitter_name"],
                    } for l in rlines],
                })
        return out

    def list_sales(self, user: dict,
                   production_batch_id: Optional[int] = None) -> list[dict]:
        require_role(user, "admin")
        sql = "SELECT * FROM consignment_sales WHERE 1=1"
        params: list[Any] = []
        if production_batch_id is not None:
            sql += " AND production_batch_id=?"
            params.append(production_batch_id)
        sql += " ORDER BY id"
        return [self.build_sale_view(r) for r in self._all(sql, tuple(params))]

    def sale_detail(self, user: dict, sale_id: int) -> dict:
        require_role(user, "admin")
        return self.build_sale_view(self._get("consignment_sales", sale_id),
                                    history=True)

    def list_refunds(self, user: dict, sale_id: Optional[int] = None) -> list[dict]:
        require_role(user, "admin")
        sql = """SELECT rf.*, cs.sale_no FROM sale_refunds rf
                 JOIN consignment_sales cs ON cs.id=rf.sale_id WHERE 1=1"""
        params: list[Any] = []
        if sale_id is not None:
            sql += " AND rf.sale_id=?"
            params.append(sale_id)
        sql += " ORDER BY rf.id"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def _item_view(self, item_row, *, include_instruction_header: bool = False) -> dict:
        it = item_row
        sub = self._get("submitters", it["submitter_id"])
        receipts = self._all(
            "SELECT * FROM bank_receipts WHERE item_id=? ORDER BY id", (it["id"],))
        cancellations = self._all(
            "SELECT * FROM instruction_cancellations WHERE item_id=? ORDER BY id",
            (it["id"],))
        received = sum(r["amount_cents"] for r in receipts)
        remaining = it["amount_cents"] - it["canceled_cents"] - received
        if remaining < 0:  # invariant guard
            raise ApiError(500, "internal_error", "item settlement invariant broken")
        if remaining == 0 and received == it["amount_cents"]:
            state = "settled"
        elif remaining == 0:
            state = "canceled"
        elif received > 0:
            state = "partial"
        else:
            state = "open"
        out = {
            "item_id": it["id"],
            "submitter_id": it["submitter_id"],
            "submitter_code": sub["code"],
            "submitter_name": sub["name"],
            "amount_cents": it["amount_cents"],
            "received_cents": received,
            "canceled_cents": it["canceled_cents"],
            "remaining_cents": remaining,
            "state": state,
            "created_at": it["created_at"],
            "receipts": [{
                "receipt_id": r["id"],
                "receipt_no": r["receipt_no"],
                "amount_cents": r["amount_cents"],
                "arrived_at": r["arrived_at"],
                "note": r["note"],
                "created_at": r["created_at"],
            } for r in receipts],
            "cancellations": [{
                "cancellation_id": c["id"],
                "amount_cents": c["amount_cents"],
                "reason": c["reason"],
                "created_at": c["created_at"],
            } for c in cancellations],
        }
        if include_instruction_header and "instruction_no" in it.keys():
            out["instruction_no"] = it["instruction_no"]
            out["instruction_note"] = it["instruction_note"]
            out["instruction_created_at"] = it["instruction_at"]
        return out

    def instruction_view(self, inst_row) -> dict:
        inst = inst_row
        items = self._all(
            "SELECT * FROM payment_instruction_items WHERE instruction_id=? "
            "ORDER BY id", (inst["id"],))
        return {
            "id": inst["id"],
            "instruction_no": inst["instruction_no"],
            "note": inst["note"],
            "created_by": inst["created_by"],
            "created_at": inst["created_at"],
            "items": [self._item_view(it) for it in items],
        }

    def list_instructions(self, user: dict) -> list[dict]:
        require_role(user, "admin")
        rows = self._all("SELECT * FROM payment_instructions ORDER BY id")
        return [self.instruction_view(r) for r in rows]

    def instruction_detail(self, user: dict, instruction_id: int) -> dict:
        require_role(user, "admin")
        return self.instruction_view(
            self._get("payment_instructions", instruction_id))

    def list_receipts(self, user: dict, *, item_id: Optional[int] = None,
                      submitter_id: Optional[int] = None) -> list[dict]:
        require_role(user, "admin")
        sql = """SELECT br.*, pii.instruction_id, pi.instruction_no
                 FROM bank_receipts br
                 JOIN payment_instruction_items pii ON pii.id=br.item_id
                 JOIN payment_instructions pi ON pi.id=pii.instruction_id
                 WHERE 1=1"""
        params: list[Any] = []
        if item_id is not None:
            sql += " AND br.item_id=?"
            params.append(item_id)
        if submitter_id is not None:
            sql += " AND br.submitter_id=?"
            params.append(submitter_id)
        sql += " ORDER BY br.id"
        return [dict(r) for r in self._all(sql, tuple(params))]

    # ----- write operations ----------------------------------------------

    def register_sale(self, user: dict, *, sale_no: str,
                       production_batch_id: int, sold_weight_g: Any,
                       received_cents: Any, request_id: Optional[str] = None,
                       note: str = "") -> dict:
        payload = {
            "sale_no": sale_no,
            "production_batch_id": production_batch_id,
            "sold_weight_g": sold_weight_g,
            "received_cents": received_cents,
            "note": note or "",
        }

        def action() -> dict:
            if not isinstance(sale_no, str) or not sale_no.strip():
                raise bad("sale_no (销售单号) is required")
            sale_no_clean = sale_no.strip()
            pb = self._get("production_batches", int(production_batch_id))
            sold_mg = parse_grams_to_mg(sold_weight_g, "sold_weight_g")
            cents = parse_cents(received_cents, "received_cents")
            if self._row("SELECT 1 FROM consignment_sales WHERE sale_no=?",
                         (sale_no_clean,)):
                raise conflict(f"销售单号 {sale_no_clean} 已登记")
            # Cumulative cap re-checked under the immediate write lock.
            used_mg = self._row(
                "SELECT COALESCE(SUM(sold_mg), 0) AS c FROM consignment_sales "
                "WHERE production_batch_id=?",
                (pb["id"],))["c"]
            if used_mg + sold_mg > pb["total_mg"]:
                raise conflict(
                    f"成品批 {pb['code']} 可售重量不足：累计售出 "
                    f"{mg_to_grams(used_mg + sold_mg)} g 超过批重 "
                    f"{mg_to_grams(pb['total_mg'])} g（退款不恢复可售重量）"
                )
            # 领用与代销共用同一份成品重量：代销登记不得挪用已拣/已交运的
            # 茶，也不得使任何当前可配的领用申请变为缺货（允许改配腾余量）。
            from .requisition import sale_admissibility
            sale_admissibility(self.conn, pb["id"], sold_mg)
            cur = self.conn.execute(
                """INSERT INTO consignment_sales(sale_no, production_batch_id,
                     sold_mg, received_cents, request_id, note, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (sale_no_clean, pb["id"], sold_mg, cents,
                 request_id or None, note or "", utcnow()),
            )
            sale_id = cur.lastrowid
            # Consignment actual sale reduces the batch's loose tea as one
            # complete acceptance-ordered entry (refunds never restore weight).
            record_movements(
                self.conn, "consignment_sale",
                f"consignment_sale:{sale_id}",
                [(pb["id"], -sold_mg)], request_id=request_id,
                detail={"sale_no": sale_no_clean})
            recompute_sale_allocation(
                self.conn, sale_id, "sale_created", ref=request_id)
            return self.build_sale_view(
                self._get("consignment_sales", sale_id))

        return self._write(user, request_id, "consignment.sale", payload, action)

    def register_refund(self, user: dict, *, refund_no: str, sale_id: int,
                        amount_cents: Any, request_id: Optional[str] = None,
                        note: str = "") -> dict:
        payload = {
            "refund_no": refund_no,
            "sale_id": sale_id,
            "amount_cents": amount_cents,
            "note": note or "",
        }

        def action() -> dict:
            if not isinstance(refund_no, str) or not refund_no.strip():
                raise bad("refund_no (退款单号) is required")
            refund_no_clean = refund_no.strip()
            sale = self._get("consignment_sales", int(sale_id))
            cents = parse_cents(amount_cents, "amount_cents")
            if self._row("SELECT 1 FROM sale_refunds WHERE refund_no=?",
                         (refund_no_clean,)):
                raise conflict(f"退款单号 {refund_no_clean} 已登记")
            refunded = self._row(
                "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM sale_refunds "
                "WHERE sale_id=?", (sale["id"],))["c"]
            if refunded + cents > sale["received_cents"]:
                raise conflict(
                    f"退款累计 {refunded + cents} 分超过该销售实收 "
                    f"{sale['received_cents']} 分")
            cur = self.conn.execute(
                """INSERT INTO sale_refunds(refund_no, sale_id, amount_cents,
                     request_id, note, created_at) VALUES (?,?,?,?,?,?)""",
                (refund_no_clean, sale["id"], cents, request_id or None,
                 note or "", utcnow()),
            )
            refund_id = cur.lastrowid
            recompute_sale_allocation(
                self.conn, sale["id"], "refund", ref=refund_no_clean)
            refund_row = self._get("sale_refunds", refund_id)
            return {
                "refund": {
                    "id": refund_row["id"],
                    "refund_no": refund_row["refund_no"],
                    "sale_id": refund_row["sale_id"],
                    "amount_cents": refund_row["amount_cents"],
                    "note": refund_row["note"],
                    "created_at": refund_row["created_at"],
                },
                "sale": self.build_sale_view(
                    self._get("consignment_sales", sale["id"])),
            }

        return self._write(user, request_id, "consignment.refund", payload, action)

    def issue_instruction(self, user: dict, *, items: list[dict],
                           instruction_no: Optional[str] = None,
                           request_id: Optional[str] = None,
                           note: str = "") -> dict:
        payload = {
            "instruction_no": instruction_no,
            "items": items,
            "note": note or "",
        }

        def action() -> dict:
            if not isinstance(items, list) or not items:
                raise bad("items must be a non-empty list of "
                          "{submitter_id, amount_cents}")
            parsed: list[tuple[int, int]] = []
            seen: set[int] = set()
            for idx, it in enumerate(items):
                if not isinstance(it, dict):
                    raise bad(f"items[{idx}] must be an object")
                try:
                    sid = int(it["submitter_id"])
                except (KeyError, TypeError, ValueError):
                    raise bad(f"items[{idx}].submitter_id is required")
                if sid in seen:
                    raise bad(f"同一指令内作坊 {sid} 重复，请合并为一行")
                seen.add(sid)
                self._get("submitters", sid)
                amt = parse_cents(it.get("amount_cents"),
                                  f"items[{idx}].amount_cents")
                parsed.append((sid, amt))
            no = (instruction_no or "").strip() or self._next_no(
                "PI", "payment_instructions", self.conn)
            if self._row("SELECT 1 FROM payment_instructions WHERE instruction_no=?",
                         (no,)):
                raise conflict(f"付款指令单号 {no} 已存在")
            # Whole-order capacity validation against the current account.
            shortages = []
            for sid, amt in parsed:
                acct = self.workshop_balance(sid)
                if amt > acct["balance_cents"]:
                    sub = self._get("submitters", sid)
                    shortages.append(
                        f"{sub['code']}({sub['name']}) 可新增额度 "
                        f"{acct['balance_cents']} 分 < 申请 {amt} 分"
                    )
            if shortages:
                raise conflict("整单拒绝，以下作坊额度不足：" + "；".join(shortages))
            cur = self.conn.execute(
                """INSERT INTO payment_instructions(instruction_no, request_id,
                     note, created_by, created_at) VALUES (?,?,?,?,?)""",
                (no, request_id or None, note or "", user["id"], utcnow()),
            )
            instruction_id = cur.lastrowid
            for sid, amt in parsed:
                self.conn.execute(
                    """INSERT INTO payment_instruction_items(instruction_id,
                         submitter_id, amount_cents, canceled_cents, created_at)
                       VALUES (?,?,?,0,?)""",
                    (instruction_id, sid, amt, utcnow()),
                )
            return self.instruction_view(
                self._get("payment_instructions", instruction_id))

        return self._write(user, request_id, "payment.instruction", payload, action)

    def register_receipt(self, user: dict, *, item_id: int, amount_cents: Any,
                         receipt_no: Optional[str] = None,
                         request_id: Optional[str] = None,
                         note: str = "", arrived_at: Optional[str] = None) -> dict:
        payload = {
            "item_id": item_id,
            "amount_cents": amount_cents,
            "receipt_no": receipt_no,
            "note": note or "",
            "arrived_at": arrived_at,
        }

        def action() -> dict:
            item = self._get("payment_instruction_items", int(item_id))
            cents = parse_cents(amount_cents, "amount_cents")
            no = (receipt_no or "").strip() or self._next_no(
                "BR", "bank_receipts", self.conn)
            if self._row("SELECT 1 FROM bank_receipts WHERE receipt_no=?", (no,)):
                raise conflict(f"银行回单号 {no} 已登记")
            received = self._row(
                "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM bank_receipts "
                "WHERE item_id=?", (item["id"],))["c"]
            remaining = item["amount_cents"] - item["canceled_cents"] - received
            if cents > remaining:
                raise conflict(
                    f"回单金额 {cents} 分超过指令项未结金额 {remaining} 分"
                    f"（指令 {item['amount_cents']}，已到账 {received}，"
                    f"已撤销 {item['canceled_cents']}）")
            cur = self.conn.execute(
                """INSERT INTO bank_receipts(receipt_no, item_id, submitter_id,
                     amount_cents, arrived_at, request_id, note, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (no, item["id"], item["submitter_id"], cents,
                 arrived_at or None, request_id or None, note or "", utcnow()),
            )
            return dict(self._get("bank_receipts", cur.lastrowid))

        return self._write(user, request_id, "payment.receipt", payload, action)

    def cancel_item_remainder(self, user: dict, *, item_id: int,
                              request_id: Optional[str] = None,
                              reason: str = "") -> dict:
        payload = {"item_id": item_id, "reason": reason or ""}

        def action() -> dict:
            item = self._get("payment_instruction_items", int(item_id))
            received = self._row(
                "SELECT COALESCE(SUM(amount_cents), 0) AS c FROM bank_receipts "
                "WHERE item_id=?", (item["id"],))["c"]
            remaining = item["amount_cents"] - item["canceled_cents"] - received
            if remaining <= 0:
                raise conflict("该指令项没有尚未到账的余款，无需撤销")
            cur = self.conn.execute(
                """INSERT INTO instruction_cancellations(item_id, amount_cents,
                     request_id, reason, created_at) VALUES (?,?,?,?,?)""",
                (item["id"], remaining, request_id or None, reason or "",
                 utcnow()),
            )
            cancel_id = cur.lastrowid
            self.conn.execute(
                "UPDATE payment_instruction_items SET canceled_cents="
                "canceled_cents+? WHERE id=?",
                (remaining, item["id"]),
            )
            cancellation = dict(self._get("instruction_cancellations", cancel_id))
            return {
                "cancellation": cancellation,
                "item": self._item_view(
                    self._get("payment_instruction_items", item["id"])),
            }

        return self._write(user, request_id, "payment.cancel", payload, action)
