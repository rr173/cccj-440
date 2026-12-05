"""散茶盘点（loose-tea stocktake）domain service.

不停业盘点模型
--------------
站务（admin）用一个盘点号选定若干**已生产批次**和恰好两名**不同的称量
人员**；同一批可先后参加多轮，但不能同时处于两个未结（open）轮次。

每名称量人员对轮次内每个指定批次各有一条指派（assignment），并在线亲自
办理两次取号：

* ``start`` 开始号 —— 称量操作之前向服务取号；
* ``end``   结束号 —— 称量操作之后向服务取号。

两次取号在全局受理顺序日志 ``op_journal`` 中各有一个单调 ``seq``。称量
本身落在哪一笔出入账前后是未知的：对该秤，候选账面散茶量是

    开始号受理时的账面量  B0
    以及开始/结束号之间每一笔**完整出入账**受理后的账面量 B1..Bk

每一笔候选量都用该次实称读数 ``W`` 相减得到一个候选差额 ``W - B_i``。
两名称量人员各自得到一份候选差额集合；盘点成立的前提是两人面对**同一个
差额**且区间内已记账出入量准确，因此每批的共同候选 = 两个集合的交集：

* 交集为空            -> ``contradiction`` 称量矛盾，不能过账；
* 交集多于一个        -> ``ambiguous`` 无法定量，不能过账；
* 恰好一个 ``d``      -> 唯一差额；还要求 ``当前账面散茶 + d >= 0``，
                          否则 ``negative``（盘亏超过现存散茶）。

整轮所有批次都为唯一且修正后非负时，站务才能一次过账：每批写一条
``stocktake_adjustments``（只调整该批散茶）并在 ``op_journal`` 留痕，
随后按改后余量重判待拣配货；任何一批不满足都整轮拒绝、任何账都不改。
站务可作废（cancel）未结轮次后重新盘点。过账后原始读数、取号、候选差额、
共同候选、区间出入账依据与实际过账差额全部冻结可查。

并发与幂等
----------
所有写操作都在 ``tx.immediate_transaction``（进程写锁 + ``BEGIN
IMMEDIATE``）内串行；取号/出入账/过账的先后由 ``op_journal.seq`` 这一
全局自增受理序号还原。新写入口按请求编号防重：同编号 + 同一办理人 +
同一规范化内容重放返回原回执；同号改内容或冒用他人编号一律 409。
"""
from __future__ import annotations

import hashlib
import json
import secrets
from collections import OrderedDict
from typing import Any, Optional

from .db import hash_password, utcnow
from .services import (
    ApiError,
    bad,
    conflict,
    forbidden,
    mg_to_grams,
    not_found,
    require_role,
)
from .tx import immediate_transaction

ROLE_WEIGHER = "weigher"

ROUND_OPEN = "open"
ROUND_POSTED = "posted"
ROUND_CANCELED = "canceled"
ROUND_STATUSES = (ROUND_OPEN, ROUND_POSTED, ROUND_CANCELED)

TICKET_START = "start"
TICKET_END = "end"
TICKET_KINDS = (TICKET_START, TICKET_END)

# Verdict codes for one round-batch.
VERDICT_INCOMPLETE = "incomplete"      # 取号/读数不齐
VERDICT_CONTRADICTION = "contradiction"  # 共同候选为空
VERDICT_AMBIGUOUS = "ambiguous"       # 共同候选多于一个
VERDICT_UNIQUE = "unique"            # 唯一共同候选且修正后非负
VERDICT_NEGATIVE = "negative"         # 唯一但修正后当前散茶为负

LOOSE_OP_KINDS = (
    "pick", "package_return", "consignment_sale", "stocktake_adjust",
)
KIND_LABELS = {
    "pick": "拣走（拣货出库，散茶减少）",
    "package_return": "整包退回（回到散货，散茶增加）",
    "consignment_sale": "代销实销（散茶减少；退款不恢复）",
    "stocktake_adjust": "盘点过账差额（只调该批散茶）",
    "stocktake_ticket_start": "开始取号",
    "stocktake_ticket_end": "结束取号",
    "stocktake_reading": "称量读数上报",
    "stocktake_round_create": "盘点轮次建立",
    "stocktake_round_post": "盘点整轮过账",
    "stocktake_round_cancel": "盘点轮次作废",
}


# ---------------------------------------------------------------------------
# global acceptance journal helpers (also used by the existing ledgers)
# ---------------------------------------------------------------------------

def record_op(conn, *, kind: str, op_ref: Optional[str] = None,
              batch_id: Optional[int] = None, delta_mg: int = 0,
              request_id: Optional[str] = None,
              detail: Optional[dict] = None,
              created_at: Optional[str] = None) -> int:
    """Append one acceptance-ordered journal row; return its global seq."""
    cur = conn.execute(
        """INSERT INTO op_journal(op_kind, op_ref, batch_id, delta_mg,
                                  request_id, detail_json, created_at)
               VALUES (?,?,?,?,?,?,?)""",
        (kind, op_ref, batch_id, int(delta_mg), request_id,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None,
         created_at or utcnow()),
    )
    return int(cur.lastrowid)


def record_movements(conn, kind: str, op_ref: str,
                     movements: list[tuple[int, int]],
                     *, request_id: Optional[str] = None,
                     detail: Optional[dict] = None) -> list[int]:
    """Record one complete business operation touching one or more batches.

    *movements* is a list of ``(production_batch_id, signed_delta_mg)`` rows;
    all rows share *op_ref* so the candidate engine treats them as one entry.
    """
    seqs = []
    for batch_id, delta in movements:
        seqs.append(record_op(
            conn, kind=kind, op_ref=op_ref, batch_id=int(batch_id),
            delta_mg=int(delta), request_id=request_id, detail=detail))
    return seqs


def stocktake_adjustment_map(conn) -> dict[int, int]:
    """Posted stocktake deltas per production batch (current book includes it)."""
    try:
        rows = conn.execute(
            """SELECT production_batch_id, COALESCE(SUM(delta_mg), 0) AS c
               FROM stocktake_adjustments GROUP BY production_batch_id""")
        return {int(r["production_batch_id"]): int(r["c"]) for r in rows}
    except Exception:  # table absent only if schema was never initialised
        return {}


def loose_book_mg(conn, production_batch_id: int) -> int:
    """Current book loose-tea quantity of a production batch in integer mg.

    Anchored at the produced batch weight and applying the same movement
    conventions as requisition/consignment: consignment actual sales and
    picked/held/shipped package lines reduce bulk; whole-package returns add
    back; posted stocktake adjustments shift only this batch's loose account.
    Shipping / refunds / recheck toggles never move loose weight.
    """
    pb = conn.execute(
        "SELECT total_mg, code FROM production_batches WHERE id=?",
        (production_batch_id,)).fetchone()
    if pb is None:
        raise not_found(f"production_batches {production_batch_id} does not exist")
    sold = conn.execute(
        "SELECT COALESCE(SUM(sold_mg),0) AS c FROM consignment_sales "
        "WHERE production_batch_id=?", (production_batch_id,)).fetchone()["c"]
    active = conn.execute(
        """SELECT COALESCE(SUM(ppl.amount_mg),0) AS c
           FROM pick_package_lines ppl
           JOIN pick_packages pp ON pp.id = ppl.package_id
           WHERE ppl.production_batch_id=? AND pp.status IN ('picked','held')""",
        (production_batch_id,)).fetchone()["c"]
    shipped = conn.execute(
        """SELECT COALESCE(SUM(ppl.amount_mg),0) AS c
           FROM pick_package_lines ppl
           JOIN pick_packages pp ON pp.id = ppl.package_id
           WHERE ppl.production_batch_id=? AND pp.status='shipped'""",
        (production_batch_id,)).fetchone()["c"]
    adjusted = stocktake_adjustment_map(conn).get(production_batch_id, 0)
    return int(pb["total_mg"] - sold - active - shipped + adjusted)


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------

class StocktakeService:
    def __init__(self, conn):
        self.conn = conn

    # ----- row helpers ----------------------------------------------------

    def _row(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple = ()):
        return self.conn.execute(sql, params).fetchall()

    def _get(self, table: str, obj_id: int):
        row = self._row(f"SELECT * FROM {table} WHERE id=?", (obj_id,))
        if row is None:
            raise not_found(f"{table} {obj_id} does not exist")
        return row

    def _user(self, user_id: int):
        row = self._row("SELECT * FROM users WHERE id=?", (user_id,))
        if row is None:
            raise not_found(f"users {user_id} does not exist")
        return dict(row)

    def _weigher_name(self, user_id: int) -> str:
        row = self._row("SELECT display_name, username FROM users WHERE id=?",
                        (user_id,))
        return row["display_name"] if row else f"用户{user_id}"

    # ----- idempotent write wrapper (request number bound to the person) --

    def _write(self, user: dict, request_id: Optional[str], scope: str,
               payload: dict, action):
        rid = (request_id or "").strip() or None
        digest = None
        if rid is not None:
            envelope = {"scope": scope, "user_id": user["id"],
                        "payload": payload}
            digest = hashlib.sha256(
                json.dumps(envelope, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        with immediate_transaction(self.conn):
            if rid is not None:
                rec = self._row(
                    "SELECT request_hash, response_json, owner_user_id "
                    "FROM idempotency_keys WHERE request_id=?", (rid,))
                if rec is not None:
                    owner = rec["owner_user_id"]
                    if owner is not None and int(owner) != int(user["id"]):
                        raise conflict(
                            f"请求编号 {rid} 属于其他办理人：冒用他人请求编号"
                            "重送被拒绝")
                    if rec["request_hash"] != digest:
                        raise conflict(
                            f"请求编号 {rid} 已用于内容不同的写操作，"
                            "同号改内容或更换办理人被拒绝")
                    return json.loads(rec["response_json"])
            result = action()
            if rid is not None:
                self.conn.execute(
                    """INSERT INTO idempotency_keys(request_id, scope,
                         request_hash, response_json, created_at, owner_user_id)
                       VALUES (?,?,?,?,?,?)""",
                    (rid, scope, digest,
                     json.dumps(result, ensure_ascii=False, default=str),
                     utcnow(), user["id"]))
            return result

    # ----- weigher directory ---------------------------------------------

    def list_weighers(self, user: dict) -> list[dict]:
        require_role(user, "admin")
        rows = self._all(
            "SELECT id, username, display_name, roles, created_at "
            "FROM users WHERE roles LIKE ? ORDER BY id", ("%weigher%",))
        return [dict(r) for r in rows]

    def create_weigher(self, user: dict, *, username: str,
                       display_name: Optional[str] = None,
                       password: Optional[str] = None,
                       request_id: Optional[str] = None) -> dict:
        require_role(user, "admin")
        if not isinstance(username, str) or not username.strip():
            raise bad("username（称量人员账号）必填")
        username = username.strip()
        pw = password if isinstance(password, str) and password else "weigh123"
        payload = {"username": username,
                   "display_name": display_name or username,
                   "password": pw}

        def action() -> dict:
            # State-dependent uniqueness check stays inside the serialized
            # action so an idempotent replay returns the original receipt
            # instead of tripping the duplicate check.
            if self._row("SELECT 1 FROM users WHERE username=?",
                         (username,)):
                raise conflict(f"账号 {username} 已存在")
            salt, digest = hash_password(pw)
            cur = self.conn.execute(
                """INSERT INTO users(username, display_name, roles,
                     submitter_id, password_salt, password_hash, token,
                     created_at) VALUES (?, ?, 'weigher', NULL, ?, ?, ?, ?)""",
                (username, (display_name or username).strip(), salt, digest,
                 secrets.token_hex(24), utcnow()))
            wid = cur.lastrowid
            record_op(self.conn, kind="stocktake_weigher_create",
                      op_ref=f"weigher:{wid}", detail={"username": username})
            return {"id": wid, "username": username,
                    "display_name": (display_name or username).strip(),
                    "roles": "weigher", "login_password": pw}

        return self._write(user, request_id, "stocktake.weigher_create",
                           payload, action)

    # ----- round management (admin) --------------------------------------

    def create_round(self, user: dict, *,
                     stocktake_no: Optional[str] = None,
                     note: str = "",
                     production_batch_ids: Optional[list] = None,
                     weigher_ids: Optional[list] = None,
                     request_id: Optional[str] = None) -> dict:
        require_role(user, "admin")
        no_raw = stocktake_no
        payload = {
            "stocktake_no": no_raw, "note": note or "",
            "production_batch_ids": list(production_batch_ids or []),
            "weigher_ids": list(weigher_ids or []),
        }

        def action() -> dict:
            no = (str(no_raw).strip() if no_raw is not None else "")
            if production_batch_ids is None or not isinstance(
                    production_batch_ids, list) or not production_batch_ids:
                raise bad("production_batch_ids 必须是非空的已生产批次 id 列表")
            batch_ids: list[int] = []
            for x in production_batch_ids:
                if isinstance(x, bool) or not isinstance(x, int):
                    raise bad("production_batch_ids 必须是整数 id")
                if x not in batch_ids:
                    batch_ids.append(x)
            for bid in batch_ids:
                self._get("production_batches", bid)

            if not isinstance(weigher_ids, list) or len(weigher_ids) != 2:
                raise bad("必须指定恰好两名不同的称量人员 weigher_ids:[id,id]")
            wids: list[int] = []
            for x in weigher_ids:
                if isinstance(x, bool) or not isinstance(x, int):
                    raise bad("weigher_ids 必须是整数用户 id")
                if x not in wids:
                    wids.append(x)
            if len(wids) != 2:
                raise bad("两名称量人员必须不同")
            for wid in wids:
                w = self._user(wid)
                if "weigher" not in set(w["roles"].split(",")):
                    raise bad(
                        f"用户 {w['username']}（{w['display_name']}）"
                        "不是称量人员角色（weigher）")

            if no:
                if self._row("SELECT 1 FROM stocktake_rounds WHERE round_no=?",
                             (no,)):
                    raise conflict(f"盘点号 {no} 已存在")
            else:
                n = self._row(
                    "SELECT COALESCE(MAX(id),0)+1 AS n FROM stocktake_rounds"
                )["n"]
                no = f"PD-{n:06d}"
                while self._row(
                        "SELECT 1 FROM stocktake_rounds WHERE round_no=?",
                        (no,)):
                    n += 1
                    no = f"PD-{n:06d}"

            # Exclusivity: a batch may not belong to two open rounds.  The
            # check runs inside the serialized immediate transaction, so the
            # winner of a concurrent create is visible here.
            for bid in batch_ids:
                clash = self._row(
                    """SELECT sr.round_no, sr.status
                       FROM stocktake_round_batches srb
                       JOIN stocktake_rounds sr ON sr.id = srb.round_id
                       WHERE srb.production_batch_id=? AND sr.status=?
                       LIMIT 1""",
                    (bid, ROUND_OPEN))
                if clash is not None:
                    pb = self._get("production_batches", bid)
                    raise conflict(
                        f"批次 {pb['code']} 已参加未结盘点 {clash['round_no']}，"
                        "同一批不能同时参加两轮未结盘点；请先过账或作废该轮")

            now = utcnow()
            cur = self.conn.execute(
                """INSERT INTO stocktake_rounds(round_no, status, note,
                     created_by, request_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (no, ROUND_OPEN, note or "", user["id"],
                 request_id or None, now))
            round_id = cur.lastrowid
            for bid in batch_ids:
                rbcur = self.conn.execute(
                    """INSERT INTO stocktake_round_batches(round_id,
                         production_batch_id, created_at) VALUES (?,?,?)""",
                    (round_id, bid, now))
                rb_id = rbcur.lastrowid
                record_op(
                    self.conn, kind="stocktake_round_create",
                    op_ref=f"stocktake_round:{round_id}:batch:{rb_id}",
                    batch_id=bid, detail={"round_no": no})
                for wid in wids:
                    self.conn.execute(
                        """INSERT INTO stocktake_assignments(round_id,
                             round_batch_id, production_batch_id, weigher_id,
                             created_at) VALUES (?,?,?,?,?)""",
                        (round_id, rb_id, bid, wid, now))
            record_op(
                self.conn, kind="stocktake_round_create",
                op_ref=f"stocktake_round:{round_id}",
                detail={"round_no": no, "batches": batch_ids,
                        "weighers": wids})
            return self.round_detail(user, round_id)

        return self._write(user, request_id, "stocktake.round_create",
                           payload, action)

    def list_rounds(self, user: dict, status: Optional[str] = None) -> list[dict]:
        require_role(user, "admin")
        sql = "SELECT * FROM stocktake_rounds WHERE 1=1"
        params: list[Any] = []
        if status:
            if status not in ROUND_STATUSES:
                raise bad(f"unknown stocktake status filter: {status}")
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id DESC"
        out = []
        for r in self._all(sql, tuple(params)):
            item = {
                "id": r["id"], "round_no": r["round_no"],
                "stocktake_no": r["round_no"], "status": r["status"],
                "note": r["note"], "created_at": r["created_at"],
                "posted_at": r["posted_at"], "canceled_at": r["canceled_at"],
                "cancel_reason": r["cancel_reason"],
                "batch_count": self._row(
                    "SELECT COUNT(*) AS c FROM stocktake_round_batches "
                    "WHERE round_id=?", (r["id"],))["c"],
                "assignment_count": self._row(
                    "SELECT COUNT(*) AS c FROM stocktake_assignments "
                    "WHERE round_id=?", (r["id"],))["c"],
                "reading_count": self._row(
                    "SELECT COUNT(*) AS c FROM stocktake_assignments "
                    "WHERE round_id=? AND reading_mg IS NOT NULL",
                    (r["id"],))["c"],
            }
            if r["status"] == ROUND_OPEN:
                ev = self.evaluate_round(r)
                item["postable"] = ev["postable"]
                item["reasons"] = ev["reasons"]
                item["verdict_counts"] = self._verdict_counts(ev)
            else:
                item["postable"] = False
                item["verdict_counts"] = None
            out.append(item)
        return out

    @staticmethod
    def _verdict_counts(ev: dict) -> dict:
        counts: dict[str, int] = {}
        for b in ev["batches"]:
            counts[b["verdict"]] = counts.get(b["verdict"], 0) + 1
        return counts

    # ----- weigher self service ------------------------------------------

    def my_assignments(self, user: dict) -> list[dict]:
        require_role(user, ROLE_WEIGHER)
        rows = self._all(
            """SELECT a.*, sr.round_no, sr.status AS round_status,
                      sr.note AS round_note, pb.code AS batch_code,
                      pb.status AS batch_status
               FROM stocktake_assignments a
               JOIN stocktake_rounds sr ON sr.id = a.round_id
               JOIN production_batches pb ON pb.id = a.production_batch_id
               WHERE a.weigher_id=? ORDER BY a.id DESC""",
            (user["id"],))
        return [self._assignment_self_view(dict(r)) for r in rows]

    def assignment_detail(self, user: dict, assignment_id: int) -> dict:
        require_role(user, ROLE_WEIGHER)
        row = self._row(
            """SELECT a.*, sr.round_no, sr.status AS round_status,
                      sr.note AS round_note, pb.code AS batch_code,
                      pb.status AS batch_status
               FROM stocktake_assignments a
               JOIN stocktake_rounds sr ON sr.id = a.round_id
               JOIN production_batches pb ON pb.id = a.production_batch_id
               WHERE a.id=?""",
            (assignment_id,))
        if row is None or row["weigher_id"] != user["id"]:
            # Do not reveal that another weigher's assignment exists.
            raise not_found("盘点指派记录不存在或不属于当前称量人员")
        return self._assignment_self_view(dict(row))

    def _ticket_view(self, row=None) -> dict:
        r = row
        return {
            "ticket_id": r["id"],
            "ticket_no": r["ticket_no"],
            "kind": r["kind"],
            "kind_label": "开始号" if r["kind"] == TICKET_START else "结束号",
            "assignment_id": r["assignment_id"],
            "round_id": r["round_id"],
            "production_batch_id": r["production_batch_id"],
            "weigher_id": r["weigher_id"],
            "order_seq": r["op_seq"],
            "seq": r["op_seq"],
            "accepted_at": r["created_at"],
            "request_id": r["request_id"],
        }

    def _assignment_self_view(self, a: dict) -> dict:
        """Weigher-facing view: ONLY their own tickets/reading.

        Deliberately omits book balances, candidate diffs and the other
        weigher's records or readings.
        """
        start = self._row("SELECT * FROM stocktake_tickets WHERE id=?",
                           (a["start_ticket_id"],)) if a["start_ticket_id"] else None
        end = self._row("SELECT * FROM stocktake_tickets WHERE id=?",
                         (a["end_ticket_id"],)) if a["end_ticket_id"] else None
        reading = None
        if a["reading_mg"] is not None:
            reading = {
                "weight_mg": int(a["reading_mg"]),
                "weight_g": mg_to_grams(int(a["reading_mg"])),
                "reported_at": a["reading_at"],
                "request_id": a["reading_request_id"],
            }
        return {
            "assignment_id": a["id"],
            "round_id": a["round_id"],
            "round_no": a["round_no"],
            "stocktake_no": a["round_no"],
            "round_status": a["round_status"],
            "round_note": a["round_note"],
            "production_batch_id": a["production_batch_id"],
            "production_batch_code": a["batch_code"],
            "batch_in_recheck": a["batch_status"] == "in_recheck",
            "weigher_id": a["weigher_id"],
            "weigher_display_name": user_display(self.conn, a["weigher_id"]),
            "start_ticket": self._ticket_view(row=start) if start else None,
            "end_ticket": self._ticket_view(row=end) if end else None,
            "reading": reading,
            "can_report": a["round_status"] == ROUND_OPEN
                            and a["reading_mg"] is None,
            "created_at": a["created_at"],
        }

    # ----- tickets & readings (weigher writes) ---------------------------

    def _resolve_assignment(self, user: dict, *, assignment_id: Optional[int],
                            round_id: Optional[int],
                            batch_id: Optional[int]):
        if assignment_id is not None:
            a = self._get("stocktake_assignments", int(assignment_id))
        else:
            if round_id is None or batch_id is None:
                raise bad("需要 assignment_id，或 round_id + batch_id")
            a = self._row(
                "SELECT * FROM stocktake_assignments WHERE round_id=? "
                "AND production_batch_id=? AND weigher_id=?",
                (int(round_id), int(batch_id), user["id"]))
            if a is None:
                raise not_found(
                    "当前称量人员在该盘点轮次/批次下没有指派记录")
        if a["weigher_id"] != user["id"]:
            raise not_found("盘点指派记录不存在或不属于当前称量人员")
        return a

    def take_ticket(self, user: dict, *, assignment_id: Optional[int] = None,
                    round_id: Optional[int] = None,
                    batch_id: Optional[int] = None,
                    kind: Optional[str] = None,
                    request_id: Optional[str] = None) -> dict:
        require_role(user, ROLE_WEIGHER)
        kind = (kind or "").strip() if isinstance(kind, str) else kind
        if kind not in TICKET_KINDS:
            raise bad("kind 必须是 'start'（开始号）或 'end'（结束号）")
        # Resolve ownership OUTSIDE the idempotency envelope? The payload must
        # identify the assignment; resolve a first time for validation of the
        # request shape, then the serialized action re-resolves under lock.
        payload = {
            "assignment_id": assignment_id, "round_id": round_id,
            "batch_id": batch_id, "kind": kind,
        }

        def action() -> dict:
            a = self._resolve_assignment(
                user, assignment_id=assignment_id, round_id=round_id,
                batch_id=batch_id)
            rnd = self._get("stocktake_rounds", a["round_id"])
            if rnd["status"] != ROUND_OPEN:
                raise conflict(
                    f"盘点 {rnd['round_no']} 已{rnd['status']}，不能再取号")
            existing = self._row(
                "SELECT * FROM stocktake_tickets WHERE assignment_id=? "
                "AND kind=?", (a["id"], kind))
            if existing is not None:
                raise conflict(
                    f"该指派的{'开始号' if kind == TICKET_START else '结束号'}"
                    f"已取（票号 {existing['ticket_no']}），每人每批每类号"
                    "只能取一次；原样重送请使用原请求编号")
            if kind == TICKET_END:
                start = self._row(
                    "SELECT * FROM stocktake_tickets WHERE assignment_id=? "
                    "AND kind=?", (a["id"], TICKET_START))
                if start is None:
                    raise conflict("须先取开始号，再取结束号")
            now = utcnow()
            seq = record_op(
                self.conn,
                kind=f"stocktake_ticket_{kind}",
                op_ref=f"stocktake_ticket_assignment:{a['id']}:{kind}",
                batch_id=a["production_batch_id"], delta_mg=0,
                request_id=request_id,
                detail={"assignment_id": a["id"], "kind": kind,
                        "round_no": rnd["round_no"]})
            ticket_no = f"Q-{seq:08d}"
            cur = self.conn.execute(
                """INSERT INTO stocktake_tickets(assignment_id, round_id,
                     production_batch_id, weigher_id, kind, ticket_no, op_seq,
                     request_id, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (a["id"], a["round_id"], a["production_batch_id"],
                 user["id"], kind, ticket_no, seq, request_id or None, now))
            ticket_id = cur.lastrowid
            col = "start_ticket_id" if kind == TICKET_START else "end_ticket_id"
            self.conn.execute(
                f"UPDATE stocktake_assignments SET {col}=? WHERE id=?",
                (ticket_id, a["id"]))
            t = self._get("stocktake_tickets", ticket_id)
            view = self._ticket_view(row=t)
            view["assignment"] = self._assignment_self_view(
                dict(self._row(
                    """SELECT a.*, sr.round_no, sr.status AS round_status,
                              sr.note AS round_note, pb.code AS batch_code,
                              pb.status AS batch_status
                       FROM stocktake_assignments a
                       JOIN stocktake_rounds sr ON sr.id=a.round_id
                       JOIN production_batches pb ON pb.id=a.production_batch_id
                       WHERE a.id=?""", (a["id"],))))
            return view

        return self._write(user, request_id, "stocktake.ticket", payload, action)

    def report_reading(self, user: dict, *,
                       assignment_id: Optional[int] = None,
                       round_id: Optional[int] = None,
                       batch_id: Optional[int] = None,
                       weight_mg: Any = None,
                       weight_g: Any = None,
                       request_id: Optional[str] = None) -> dict:
        require_role(user, ROLE_WEIGHER)
        mg = parse_report_weight(weight_mg, weight_g)
        payload = {
            "assignment_id": assignment_id, "round_id": round_id,
            "batch_id": batch_id, "weight_mg": mg,
        }

        def action() -> dict:
            a = self._resolve_assignment(
                user, assignment_id=assignment_id, round_id=round_id,
                batch_id=batch_id)
            rnd = self._get("stocktake_rounds", a["round_id"])
            if rnd["status"] != ROUND_OPEN:
                raise conflict(
                    f"盘点 {rnd['round_no']} 已{rnd['status']}，不能再补报读数")
            if a["reading_mg"] is not None:
                raise conflict(
                    "该指派已报过一次实称重量（每人每批仅报一次）；"
                    "如需更正请作废本轮重新盘点")
            now = utcnow()
            self.conn.execute(
                """UPDATE stocktake_assignments SET reading_mg=?, reading_at=?,
                     reading_request_id=? WHERE id=?""",
                (mg, now, request_id or None, a["id"]))
            record_op(
                self.conn, kind="stocktake_reading",
                op_ref=f"stocktake_reading_assignment:{a['id']}",
                batch_id=a["production_batch_id"], delta_mg=0,
                request_id=request_id,
                detail={"assignment_id": a["id"], "weight_mg": mg})
            fresh = dict(self._row(
                """SELECT a.*, sr.round_no, sr.status AS round_status,
                          sr.note AS round_note, pb.code AS batch_code,
                          pb.status AS batch_status
                   FROM stocktake_assignments a
                   JOIN stocktake_rounds sr ON sr.id=a.round_id
                   JOIN production_batches pb ON pb.id=a.production_batch_id
                   WHERE a.id=?""", (a["id"],)))
            return {"assignment_id": a["id"], "round_id": a["round_id"],
                    "round_no": rnd["round_no"],
                    "production_batch_id": a["production_batch_id"],
                    "production_batch_code": fresh["batch_code"],
                    "weight_mg": mg, "weight_g": mg_to_grams(mg),
                    "reported_at": now,
                    "assignment": self._assignment_self_view(fresh)}

        return self._write(user, request_id, "stocktake.reading", payload, action)

    # ----- admin round detail / evaluation -------------------------------

    def round_detail(self, user: dict, round_id: int) -> dict:
        require_role(user, "admin")
        rnd = self._get("stocktake_rounds", int(round_id))
        return self._build_round_view(rnd)

    def _round_header(self, rnd) -> dict:
        creator = self._row("SELECT id, username, display_name FROM users "
                            "WHERE id=?", (rnd["created_by"],)) if rnd["created_by"] else None
        weigher_rows = self._all(
            """SELECT DISTINCT u.id, u.username, u.display_name
               FROM stocktake_assignments a JOIN users u ON u.id=a.weigher_id
               WHERE a.round_id=? ORDER BY u.id""", (rnd["id"],))
        return {
            "id": rnd["id"],
            "round_no": rnd["round_no"],
            "stocktake_no": rnd["round_no"],
            "status": rnd["status"],
            "note": rnd["note"],
            "created_by": dict(creator) if creator else None,
            "created_at": rnd["created_at"],
            "posted_at": rnd["posted_at"],
            "canceled_at": rnd["canceled_at"],
            "cancel_reason": rnd["cancel_reason"],
            "weighers": [dict(w) for w in weigher_rows],
        }

    def _build_round_view(self, rnd) -> dict:
        header = self._round_header(rnd)
        if rnd["status"] == ROUND_POSTED and rnd["post_json"]:
            frozen = json.loads(rnd["post_json"])
            header["batches"] = frozen.get("batches", [])
            header["postable"] = True
            header["reasons"] = []
            header["posting"] = frozen.get("posting")
            return header
        evaluation = self.evaluate_round(rnd)
        header["batches"] = evaluation["batches"]
        header["postable"] = evaluation["postable"]
        header["reasons"] = evaluation["reasons"]
        header["posting"] = None
        return header

    # ----- candidate engine ----------------------------------------------

    def _loose_events(self, batch_id: int):
        return self._all(
            "SELECT seq, op_kind, op_ref, batch_id, delta_mg, request_id, "
            "detail_json, created_at FROM op_journal "
            "WHERE batch_id=? AND delta_mg <> 0 ORDER BY seq", (batch_id,))

    def _entry_evidence(self, evs: list) -> dict:
        """Human-readable evidence for one complete interval operation."""
        kind = evs[0]["op_kind"]
        ref = evs[0]["op_ref"]
        detail: dict[str, Any] = {}
        for e in evs:
            if e["detail_json"]:
                try:
                    detail.update(json.loads(e["detail_json"]))
                except (ValueError, TypeError):
                    pass
        lines: list[dict] = []
        document_no = detail.get("pick_no") or detail.get("sale_no") \
            or detail.get("return_no")
        if kind == "pick":
            pid = _ref_id(ref, "pick_package:")
            if pid is not None:
                pkg = self._row("SELECT * FROM pick_packages WHERE id=?", (pid,))
                if pkg:
                    document_no = pkg["pick_no"]
                    req = self._row(
                        "SELECT request_no, shop_name FROM requisition_requests "
                        "WHERE id=?", (pkg["request_id"],))
                    if req:
                        detail["request_no"] = req["request_no"]
                        detail["shop_name"] = req["shop_name"]
                    for ln in self._all(
                            """SELECT ppl.production_batch_id, ppl.amount_mg,
                                      pb.code AS batch_code
                               FROM pick_package_lines ppl
                               JOIN production_batches pb
                                 ON pb.id=ppl.production_batch_id
                               WHERE ppl.package_id=? ORDER BY ppl.id""",
                            (pid,)):
                        lines.append({
                            "production_batch_id": ln["production_batch_id"],
                            "production_batch_code": ln["batch_code"],
                            "amount_mg": ln["amount_mg"],
                            "weight_g": mg_to_grams(ln["amount_mg"]),
                        })
        elif kind == "package_return":
            rid = _ref_id(ref, "pick_return:")
            if rid is not None:
                ret = self._row("SELECT * FROM pick_returns WHERE id=?", (rid,))
                if ret:
                    document_no = ret["pick_no"]
                    detail["reason"] = ret["reason"]
                pkg_id = ret["package_id"] if ret else None
                if pkg_id is not None:
                    for ln in self._all(
                            """SELECT ppl.production_batch_id, ppl.amount_mg,
                                      pb.code AS batch_code
                               FROM pick_package_lines ppl
                               JOIN production_batches pb
                                 ON pb.id=ppl.production_batch_id
                               WHERE ppl.package_id=? ORDER BY ppl.id""",
                            (pkg_id,)):
                        lines.append({
                            "production_batch_id": ln["production_batch_id"],
                            "production_batch_code": ln["batch_code"],
                            "amount_mg": ln["amount_mg"],
                            "weight_g": mg_to_grams(ln["amount_mg"]),
                        })
        elif kind == "consignment_sale":
            sid = _ref_id(ref, "consignment_sale:")
            sale_delta = -sum(int(e["delta_mg"]) for e in evs)
            if sid is not None:
                sale = self._row(
                    "SELECT sale_no, sold_mg, production_batch_id "
                    "FROM consignment_sales WHERE id=?", (sid,))
                if sale:
                    document_no = sale["sale_no"]
                    lines.append({
                        "production_batch_id": sale["production_batch_id"],
                        "amount_mg": int(sale["sold_mg"]),
                        "weight_g": mg_to_grams(int(sale["sold_mg"])),
                    })
            else:
                lines.append({
                    "production_batch_id": evs[0]["batch_id"],
                    "amount_mg": sale_delta,
                    "weight_g": mg_to_grams(sale_delta),
                })
        elif kind == "stocktake_adjust":
            aid = _ref_id(ref, "stocktake_adjustment:")
            if aid is not None:
                adj = self._row(
                    "SELECT delta_mg FROM stocktake_adjustments WHERE id=?",
                    (aid,))
                if adj:
                    document_no = f"ADJ-{aid}"
        # Legacy backfilled refs carry no business doc resolution beyond the
        # journal delta itself.
        total_delta = sum(int(e["delta_mg"]) for e in evs)
        return {
            "kind": kind,
            "kind_label": KIND_LABELS.get(kind, kind),
            "op_ref": ref,
            "document_no": document_no,
            "seq_from": int(evs[0]["seq"]),
            "seq_to": int(evs[-1]["seq"]),
            "accepted_at": evs[-1]["created_at"],
            "delta_mg": total_delta,
            "delta_g": mg_to_grams(total_delta),
            "detail": detail,
            "lines": lines,
        }

    def evaluate_assignment(self, a: dict, pb_row) -> tuple[dict, Optional[str]]:
        """Compute one weigher's candidate book amounts / candidate diffs."""
        wid = a["weigher_id"]
        name = self._weigher_name(wid)
        start = self._row("SELECT * FROM stocktake_tickets WHERE id=?",
                          (a["start_ticket_id"],)) if a["start_ticket_id"] else None
        end = self._row("SELECT * FROM stocktake_tickets WHERE id=?",
                        (a["end_ticket_id"],)) if a["end_ticket_id"] else None
        base = {
            "assignment_id": a["id"],
            "weigher_id": wid,
            "weigher_display_name": name,
            "start_ticket": self._ticket_view(row=start) if start else None,
            "end_ticket": self._ticket_view(row=end) if end else None,
            "reading_mg": int(a["reading_mg"]) if a["reading_mg"] is not None else None,
            "reading_g": mg_to_grams(int(a["reading_mg"]))
            if a["reading_mg"] is not None else None,
            "reading_at": a["reading_at"],
            "candidate_books": [],
            "candidate_diffs_mg": [],
            "complete": False,
        }
        missing = []
        if start is None:
            missing.append("未取开始号")
        if end is None:
            missing.append("未取结束号")
        if a["reading_mg"] is None:
            missing.append("未报称量读数")
        if missing:
            return base, f"称量员 {name}（指派 {a['id']}）：{'、'.join(missing)}"
        if int(end["op_seq"]) <= int(start["op_seq"]):
            return base, f"称量员 {name}：结束号受理顺序早于开始号，区间无法还原"

        batch_id = a["production_batch_id"]
        total_mg = int(pb_row["total_mg"])
        events = self._loose_events(batch_id)
        s_seq, e_seq = int(start["op_seq"]), int(end["op_seq"])

        # Book quantity at the start ticket's acceptance point.
        book = total_mg + sum(int(e["delta_mg"]) for e in events
                              if int(e["seq"]) <= s_seq)
        candidates: list[dict] = [{
            "point": "start_ticket",
            "point_label": "开始取号受理时的账面散茶量",
            "seq": s_seq,
            "book_mg": book,
            "book_g": mg_to_grams(book),
            "entry": None,
        }]
        # Each COMPLETE operation inside the interval contributes one more
        # candidate quantity (rows of one logical op share op_ref).
        groups: "OrderedDict[str, list]" = OrderedDict()
        for ev in events:
            if s_seq < int(ev["seq"]) < e_seq:
                groups.setdefault(ev["op_ref"] or f"seq:{ev['seq']}",
                                  []).append(ev)
        for ref, evs in groups.items():
            book += sum(int(e["delta_mg"]) for e in evs)
            evidence = self._entry_evidence(evs)
            candidates.append({
                "point": "after_entry",
                "point_label": f"完整出入账「{evidence['kind_label']}」受理后的账面量",
                "seq": evidence["seq_to"],
                "book_mg": book,
                "book_g": mg_to_grams(book),
                "entry": evidence,
            })
        reading = int(a["reading_mg"])
        diffs = []
        for c in candidates:
            d = reading - int(c["book_mg"])
            c["diff_mg"] = d
            c["diff_g"] = mg_to_grams(d)
            if d not in diffs:
                diffs.append(d)
        base["candidate_books"] = candidates
        base["candidate_diffs_mg"] = sorted(diffs)
        base["candidate_diffs_g"] = [mg_to_grams(d) for d in sorted(diffs)]
        base["complete"] = True
        return base, None

    def evaluate_round(self, rnd) -> dict:
        """Full per-batch candidate intersection and postability analysis."""
        rb_rows = self._all(
            "SELECT * FROM stocktake_round_batches WHERE round_id=? ORDER BY id",
            (rnd["id"],))
        batches: list[dict] = []
        reasons: list[str] = []
        postable = True
        for rb in rb_rows:
            bid = rb["production_batch_id"]
            pb = self._get("production_batches", bid)
            assigns = self._all(
                "SELECT * FROM stocktake_assignments WHERE round_batch_id=? "
                "ORDER BY id", (rb["id"],))
            a_views = []
            diff_sets: list[set[int]] = []
            batch_reasons: list[str] = []
            for a in assigns:
                av, err = self.evaluate_assignment(dict(a), pb)
                a_views.append(av)
                if err:
                    batch_reasons.append(err)
                else:
                    diff_sets.append(set(av["candidate_diffs_mg"]))

            common: list[int] = []
            matches: dict[str, Any] = {}
            verdict = VERDICT_INCOMPLETE
            unique_diff = None
            corrected_current = None
            current_book = loose_book_mg(self.conn, bid)
            if batch_reasons:
                reasons.extend(f"批次 {pb['code']}：{r}" for r in batch_reasons)
                postable = False
            else:
                common = sorted(set.intersection(*diff_sets)) \
                    if diff_sets else []
                # For every common candidate record exactly which book quantity
                # (and which interval entry) each reading aligned with, so the
                # judgment basis is fully auditable.
                for d in common:
                    matches[str(d)] = []
                    for av in a_views:
                        matched = [c for c in av["candidate_books"]
                                   if c["diff_mg"] == d]
                        matches[str(d)].append({
                            "weigher_id": av["weigher_id"],
                            "weigher_display_name": av["weigher_display_name"],
                            "reading_mg": av["reading_mg"],
                            "matched_books": [{
                                "book_mg": c["book_mg"],
                                "book_g": c["book_g"],
                                "point": c["point"],
                                "point_label": c["point_label"],
                                "seq": c["seq"],
                                "entry": c["entry"],
                            } for c in matched],
                        })
                if not common:
                    verdict = VERDICT_CONTRADICTION
                    reasons.append(
                        f"批次 {pb['code']}：两份读数的候选差额交集为空，"
                        "称量矛盾，无法推出共同差额")
                    postable = False
                elif len(common) > 1:
                    verdict = VERDICT_AMBIGUOUS
                    reasons.append(
                        f"批次 {pb['code']}：存在 {len(common)} 个共同候选"
                        f"（{[mg_to_grams(d) for d in common]} g），"
                        "两次称量无法唯一定量")
                    postable = False
                else:
                    unique_diff = common[0]
                    corrected_current = current_book + unique_diff
                    if corrected_current < 0:
                        verdict = VERDICT_NEGATIVE
                        reasons.append(
                            f"批次 {pb['code']}：唯一共同差额 "
                            f"{mg_to_grams(unique_diff)} g（"
                            f"{'盘亏' if unique_diff < 0 else '盘盈'}），"
                            f"修正后当前散茶 {mg_to_grams(corrected_current)} g "
                            "为负，不能过账")
                        postable = False
                    else:
                        verdict = VERDICT_UNIQUE
            batches.append({
                "round_batch_id": rb["id"],
                "production_batch_id": bid,
                "production_batch_code": pb["code"],
                "batch_status": pb["status"],
                "batch_total_mg": int(pb["total_mg"]),
                "current_book_mg": current_book,
                "current_book_g": mg_to_grams(current_book),
                "assignments": a_views,
                "candidate_common_diffs_mg": common,
                "candidate_common_diffs_g": [mg_to_grams(d) for d in common],
                "common_matches": matches,
                "verdict": verdict,
                "unique_diff_mg": unique_diff,
                "unique_diff_g": mg_to_grams(unique_diff)
                if unique_diff is not None else None,
                "corrected_current_mg": corrected_current,
                "corrected_current_g": mg_to_grams(corrected_current)
                if corrected_current is not None else None,
                "stored_posted_diff_mg": rb["posted_diff_mg"],
            })
        return {"batches": batches, "postable": postable,
                "reasons": reasons}

    # ----- post / cancel (admin whole-round decisions) -------------------

    def post_round(self, user: dict, round_id: int,
                  request_id: Optional[str] = None) -> dict:
        require_role(user, "admin")
        payload = {"round_id": int(round_id)}

        def action() -> dict:
            rnd = self._get("stocktake_rounds", int(round_id))
            if rnd["status"] == ROUND_POSTED:
                raise conflict(f"盘点 {rnd['round_no']} 已过账结案，不能重复过账")
            if rnd["status"] == ROUND_CANCELED:
                raise conflict(f"盘点 {rnd['round_no']} 已作废，不能过账；"
                                "请新建盘点轮次重盘")
            evaluation = self.evaluate_round(rnd)
            if not evaluation["postable"]:
                raise ApiError(
                    409, "stocktake_not_postable",
                    "盘点轮次不能整轮过账：" + "；".join(evaluation["reasons"]),
                    details=evaluation)
            now = utcnow()
            postings = []
            for b in evaluation["batches"]:
                d = int(b["unique_diff_mg"])
                bid = b["production_batch_id"]
                rb_id = b["round_batch_id"]
                # Freeze the ACTUAL posted diff into the judgment basis so
                # closed-round views expose it directly alongside candidates.
                b["posted_diff_mg"] = d
                cur = self.conn.execute(
                    """INSERT INTO stocktake_adjustments(round_id,
                         round_batch_id, production_batch_id, delta_mg,
                         request_id, created_at) VALUES (?,?,?,?,?,?)""",
                    (rnd["id"], rb_id, bid, d, request_id or None, now))
                adj_id = cur.lastrowid
                record_op(
                    self.conn, kind="stocktake_adjust",
                    op_ref=f"stocktake_adjustment:{adj_id}",
                    batch_id=bid, delta_mg=d, request_id=request_id,
                    detail={"round_no": rnd["round_no"], "round_batch_id": rb_id})
                self.conn.execute(
                    """UPDATE stocktake_round_batches
                       SET verdict=?, common_diff_mg=?, judgment_json=?,
                           posted_diff_mg=?, posted_at=?
                       WHERE id=?""",
                    (b["verdict"], d,
                     json.dumps(b, ensure_ascii=False, default=str),
                     d, now, rb_id))
                before = int(b["current_book_mg"])
                postings.append({
                    "round_batch_id": rb_id,
                    "production_batch_id": bid,
                    "production_batch_code": b["production_batch_code"],
                    "posted_diff_mg": d,
                    "posted_diff_g": mg_to_grams(d),
                    "book_before_mg": before,
                    "book_before_g": mg_to_grams(before),
                    "book_after_mg": before + d,
                    "book_after_g": mg_to_grams(before + d),
                    "adjustment_id": adj_id,
                })
            record_op(
                self.conn, kind="stocktake_round_post",
                op_ref=f"stocktake_round:{rnd['id']}:post",
                detail={"round_no": rnd["round_no"],
                        "diffs": [{"batch": p["production_batch_id"],
                                   "delta_mg": p["posted_diff_mg"]}
                                  for p in postings]})
            post_snapshot = {
                "posted_at": now,
                "posting": postings,
                "batches": evaluation["batches"],
            }
            self.conn.execute(
                "UPDATE stocktake_rounds SET status=?, posted_at=?, "
                "post_json=? WHERE id=?",
                (ROUND_POSTED, now,
                 json.dumps(post_snapshot, ensure_ascii=False, default=str),
                 rnd["id"]))
            # Corrected loose quantities now drive consignment checks and the
            # waiting-picking max-flow re-judgement (a shortage may appear).
            from .requisition import RequisitionService
            RequisitionService(self.conn).refresh_open_requests()
            return self.round_detail(user, rnd["id"])

        return self._write(user, request_id, "stocktake.round_post",
                           payload, action)

    def cancel_round(self, user: dict, round_id: int,
                     request_id: Optional[str] = None,
                     reason: str = "") -> dict:
        require_role(user, "admin")
        payload = {"round_id": int(round_id), "reason": reason or ""}

        def action() -> dict:
            rnd = self._get("stocktake_rounds", int(round_id))
            if rnd["status"] == ROUND_POSTED:
                raise conflict(f"盘点 {rnd['round_no']} 已过账结案，不能作废")
            if rnd["status"] == ROUND_CANCELED:
                raise conflict(f"盘点 {rnd['round_no']} 已作废")
            now = utcnow()
            self.conn.execute(
                "UPDATE stocktake_rounds SET status=?, canceled_at=?, "
                "cancel_reason=? WHERE id=?",
                (ROUND_CANCELED, now, reason or "", rnd["id"]))
            record_op(
                self.conn, kind="stocktake_round_cancel",
                op_ref=f"stocktake_round:{rnd['id']}:cancel",
                detail={"round_no": rnd["round_no"], "reason": reason or ""})
            return self.round_detail(user, rnd["id"])

        return self._write(user, request_id, "stocktake.round_cancel",
                           payload, action)


# ---------------------------------------------------------------------------
# module-level helpers
# ---------------------------------------------------------------------------

def user_display(conn, user_id: int) -> str:
    row = conn.execute(
        "SELECT display_name, username FROM users WHERE id=?",
        (user_id,)).fetchone()
    if row is None:
        return f"用户{user_id}"
    return row["display_name"] or row["username"]


def _ref_id(ref: Optional[str], prefix: str) -> Optional[int]:
    if not ref or not ref.startswith(prefix):
        return None
    try:
        return int(ref.split(":", 1)[1])
    except (ValueError, IndexError):
        return None


def parse_report_weight(weight_mg: Any, weight_g: Any) -> int:
    """Report weight is integer milligrams and may be zero.

    ``weight_mg`` is the canonical wire field (plain non-negative integer);
    ``weight_g`` is accepted as a convenience in the project's grams convention
    (integer/float, zero allowed).  Booleans are rejected.
    """
    if weight_mg is not None:
        if isinstance(weight_mg, bool) or not isinstance(weight_mg, int):
            raise bad("weight_mg 必须是非负整数（单位：毫克），可以为 0")
        if weight_mg < 0:
            raise bad("weight_mg 不能为负")
        return weight_mg
    if weight_g is not None:
        if isinstance(weight_g, bool) or not isinstance(weight_g, (int, float)):
            raise bad("weight_g 必须是数字克重（毫克精度），可以为 0")
        if weight_g < 0:
            raise bad("称量重量不能为负")
        return int(round(float(weight_g) * 1000))
    raise bad("必须提供 weight_mg（整数毫克，可为 0）或 weight_g")
