"""门店试饮领用（tea requisition）domain service.

The station registers a shop's tasting requisition by application number: the
shop name, a required weight and the set of formal production batches the shop
accepts.  One requisition may be made whole from several accepted batches.

Allocation model
----------------
The requisitions that are still waiting (``waiting``/``allocatable``) are
considered strictly in registration order.  A requisition is *allocatable*
only if every requisition chosen earlier can still be satisfied at the same
time; otherwise it waits.  An earlier requisition may be re-assigned to
different accepted batches so that a specific batch can be freed for a later
one.  Feasibility of a set of requisitions against the currently available
bulk stock is a bipartite max-flow problem, solved by
:func:`max_flow_suggestion` (deterministic Edmonds-Karp).

Shared finished-goods weight
----------------------------
Requisitioning and consignment sales draw on the SAME production-batch
weight.  For one production batch the bulk weight still free for allocation
is

    total_mg
      - SUM(consignment sold_mg)                 (refunds do not restore it)
      - SUM(amount_mg in active pick lines)      (in-package, awaiting ship)
      - SUM(amount_mg in shipped pick lines)     (already delivered)

A batch under product recheck (``production_batches.status='in_recheck'``)
leaves the bulk allocation range immediately, and any picked package
containing it is held as a whole until every involved batch finishes recheck.
Held packages keep their weight reserved (the tea has left bulk), but they
may be returned to bulk while held; each returned line is then judged by the
recheck state of its own batch before it can be allocated again.

Picking / returning / shipping
------------------------------
The warehouse reports a pick number and the actual per-batch weights for an
allocatable requisition.  The pick must sum to the full required weight, use
only accepted batches, and leave every other currently allocatable
requisition still simultaneously satisfiable (a different composition than
the suggestion is allowed).  A picked package can be returned whole (the
requisition re-enters the waiting queue in its original order) or confirmed
for shipping, at most once per requisition.

Consignment sale registration additionally refuses to take tea that would
make any currently allocatable requisition fall short (re-allocation of the
requisitions may free headroom first).

Every write runs inside an ``immediate_transaction`` (process write lock +
``BEGIN IMMEDIATE``) and accepts a request number for idempotent replay, so
any interleaving of picks, returns, ships, rechecks and sales is equivalent
to some complete serial order.  All state lives in SQLite and survives
restart.
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any, Optional

from .db import utcnow
from .services import (
    ApiError,
    bad,
    conflict,
    mg_to_grams,
    not_found,
    parse_grams_to_mg,
    require_role,
)
from .stocktake import record_movements, stocktake_adjustment_map
from .tx import immediate_transaction

# Requisition lifecycle.
STATUS_WAITING = "waiting"          # 缺货等待
STATUS_ALLOCATABLE = "allocatable"  # 可配
STATUS_PICKED = "picked"            # 已拣，待交运
STATUS_HELD = "held"                # 复核暂扣
STATUS_SHIPPED = "shipped"          # 已交运
STATUS_CANCELED = "canceled"        # 已取消
OPEN_STATUSES = (STATUS_WAITING, STATUS_ALLOCATABLE)

# Package lifecycle.
PKG_PICKED = "picked"
PKG_HELD = "held"
PKG_RETURNED = "returned"
PKG_SHIPPED = "shipped"
ACTIVE_PKG_STATUSES = (PKG_PICKED, PKG_HELD)


# ---------------------------------------------------------------------------
# max-flow allocation engine
# ---------------------------------------------------------------------------

def max_flow_suggestion(
    requests: list[dict], avail: dict[int, int]
) -> Optional[dict[int, dict[int, int]]]:
    """Check feasibility and return a deterministic batch-weight suggestion.

    *requests*: ``[{"id", "required_mg", "accepted": [batch_id, ...]}]`` in
    the order they must be considered (all of them must fit together).
    *avail*: bulk milligrams available per production batch id (batches in
    recheck are simply absent / zero).

    Returns a mapping ``request_id -> {batch_id: allocated_mg}`` whose lines
    sum to each request's required weight, or ``None`` when the set cannot be
    satisfied.  The graph is built in fixed id order and Edmonds-Karp walks
    adjacency in insertion order, so the returned suggestion is stable.
    """
    if not requests:
        return {}
    batch_ids = sorted({b for r in requests for b in r["accepted"]
                        if avail.get(b, 0) > 0})
    # Nodes: source=0, one node per request, one per usable batch, sink last.
    req_nodes = {r["id"]: 1 + i for i, r in enumerate(requests)}
    batch_nodes = {b: 1 + len(requests) + i for i, b in enumerate(batch_ids)}
    sink = 1 + len(requests) + len(batch_ids)
    n_nodes = sink + 1
    # Residual graph: graph[u][v] is the residual capacity of the u->v edge;
    # reverse edges are created with zero capacity and grow as flow is pushed.
    graph: list[dict[int, int]] = [dict() for _ in range(n_nodes)]

    def add_edge(u: int, v: int, cap: int) -> None:
        graph[u][v] = graph[u].get(v, 0) + cap
        graph[v].setdefault(u, 0)

    total_need = 0
    for r in requests:
        u = req_nodes[r["id"]]
        add_edge(0, u, r["required_mg"])
        total_need += r["required_mg"]
        for b in sorted(b for b in r["accepted"] if avail.get(b, 0) > 0):
            add_edge(u, batch_nodes[b], r["required_mg"])
    for b in batch_ids:
        add_edge(batch_nodes[b], sink, avail[b])

    flow = 0
    while True:
        parents = [-1] * n_nodes
        parents[0] = 0
        q = deque([0])
        while q and parents[sink] == -1:
            u = q.popleft()
            for v, residual in graph[u].items():
                if parents[v] == -1 and residual > 0:
                    parents[v] = u
                    q.append(v)
        if parents[sink] == -1:
            break
        # bottleneck along the augmenting path
        aug = total_need
        v = sink
        while v != 0:
            u = parents[v]
            aug = min(aug, graph[u][v])
            v = u
        v = sink
        while v != 0:
            u = parents[v]
            graph[u][v] -= aug
            graph[v][u] = graph[v].get(u, 0) + aug
            v = u
        flow += aug

    if flow < total_need:
        return None

    suggestion: dict[int, dict[int, int]] = {}
    for r in requests:
        u = req_nodes[r["id"]]
        lines: dict[int, int] = {}
        for b in sorted(b for b in r["accepted"] if avail.get(b, 0) > 0):
            # forward edge u->v had capacity required_mg; its flow is the
            # amount now sitting on the reverse edge.
            used = r["required_mg"] - graph[u][batch_nodes[b]]
            if used > 0:
                lines[b] = used
        if sum(lines.values()) != r["required_mg"]:
            return None  # defensive; max-flow guarantees this when feasible
        suggestion[r["id"]] = lines
    return suggestion


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------

class RequisitionService:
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
        """Admin write with idempotent replay inside one serialized tx."""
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

    def _next_pick_no(self) -> str:
        n = self._row(
            "SELECT COALESCE(MAX(id), 0) + 1 AS n FROM pick_packages"
        )["n"]
        return f"PK-{n:06d}"

    # ----- shared stock ----------------------------------------------------

    def bulk_available(self, apply_recheck: bool = True) -> dict[int, int]:
        """Free bulk mg per production batch under the CURRENT state.

        total - consignment sold - weight inside active (picked/held)
        packages - weight already shipped.  With ``apply_recheck`` (the
        requisition view) batches in recheck report zero bulk availability,
        because their bulk has left the requisition allocation range; the
        consignment-sale view keeps the physical free weight since the
        shared-weight formula only deducts sold / in-package / shipped tea.
        Returned lines are bulk again (but a rechecking batch still reports
        zero to the requisition view).
        """
        rows = self._all("SELECT id, total_mg, status FROM production_batches")
        sold = {
            r["production_batch_id"]: r["c"]
            for r in self._all(
                "SELECT production_batch_id, COALESCE(SUM(sold_mg),0) AS c "
                "FROM consignment_sales GROUP BY production_batch_id")
        }
        held = {
            r["production_batch_id"]: r["c"]
            for r in self._all(
                """SELECT ppl.production_batch_id,
                          COALESCE(SUM(ppl.amount_mg),0) AS c
                   FROM pick_package_lines ppl
                   JOIN pick_packages pp ON pp.id = ppl.package_id
                   WHERE pp.status IN (?, ?)
                   GROUP BY ppl.production_batch_id""",
                (PKG_PICKED, PKG_HELD))
        }
        shipped = {
            r["production_batch_id"]: r["c"]
            for r in self._all(
                """SELECT ppl.production_batch_id,
                          COALESCE(SUM(ppl.amount_mg),0) AS c
                   FROM pick_package_lines ppl
                   JOIN pick_packages pp ON pp.id = ppl.package_id
                   WHERE pp.status=?
                   GROUP BY ppl.production_batch_id""",
                (PKG_SHIPPED,))
        }
        # Posted stocktake differences shift only the batch's loose account and
        # therefore feed every allocation / consignment availability check.
        adjustments = stocktake_adjustment_map(self.conn)
        avail: dict[int, int] = {}
        for r in rows:
            if apply_recheck and r["status"] == "in_recheck":
                avail[r["id"]] = 0
                continue
            free = (r["total_mg"]
                    - sold.get(r["id"], 0)
                    - held.get(r["id"], 0)
                    - shipped.get(r["id"], 0)
                    + adjustments.get(r["id"], 0))
            if free < 0:
                raise ApiError(500, "internal_error",
                               f"成品批 {r['id']} 重量账出现负数")
            avail[r["id"]] = free
        return avail

    def _open_requests(self) -> list[dict]:
        out = []
        for r in self._all(
                "SELECT * FROM requisition_requests "
                "WHERE status IN (?, ?) ORDER BY id",
                (STATUS_WAITING, STATUS_ALLOCATABLE)):
            accepted = [x["production_batch_id"] for x in self._all(
                "SELECT production_batch_id FROM requisition_accepted_batches "
                "WHERE request_id=? ORDER BY production_batch_id", (r["id"],))]
            out.append({
                "id": r["id"],
                "required_mg": r["required_mg"],
                "accepted": accepted,
            })
        return out

    def refresh_open_requests(self) -> set[int]:
        """Re-judge every waiting/allocatable request in registration order.

        Greedy priority with simultaneous feasibility via max-flow: a
        request is allocatable only when it and every earlier open request
        can all be satisfied at once.  Returns the set of allocatable
        request ids.  Persists status changes (waiting <-> allocatable).
        """
        avail = self.bulk_available()
        chosen: list[dict] = []
        allocatable_ids: set[int] = set()
        for r in self._open_requests():
            trial = chosen + [r]
            if max_flow_suggestion(trial, avail) is not None:
                chosen.append(r)
                allocatable_ids.add(r["id"])
        for r in self._all(
                "SELECT id, status FROM requisition_requests "
                "WHERE status IN (?, ?)", (STATUS_WAITING, STATUS_ALLOCATABLE)):
            target = (STATUS_ALLOCATABLE if r["id"] in allocatable_ids
                      else STATUS_WAITING)
            if r["status"] != target:
                self.conn.execute(
                    "UPDATE requisition_requests SET status=? WHERE id=?",
                    (target, r["id"]))
        return allocatable_ids

    # ----- views -----------------------------------------------------------

    def _accepted_view(self, request_id: int) -> list[dict]:
        rows = self._all(
            """SELECT rab.production_batch_id AS id, pb.code, pb.status,
                      pb.total_mg
               FROM requisition_accepted_batches rab
               JOIN production_batches pb ON pb.id = rab.production_batch_id
               WHERE rab.request_id=? ORDER BY rab.production_batch_id""",
            (request_id,))
        return [{
            "production_batch_id": r["id"],
            "code": r["code"],
            "recheck": r["status"] == "in_recheck",
            "total_weight_g": mg_to_grams(r["total_mg"]),
        } for r in rows]

    def _package_lines(self, package_id: int) -> list[dict]:
        rows = self._all(
            """SELECT ppl.*, pb.code AS batch_code
               FROM pick_package_lines ppl
               JOIN production_batches pb ON pb.id = ppl.production_batch_id
               WHERE ppl.package_id=? ORDER BY ppl.id""", (package_id,))
        return [{
            "production_batch_id": r["production_batch_id"],
            "production_batch_code": r["batch_code"],
            "amount_mg": r["amount_mg"],
            "weight_g": mg_to_grams(r["amount_mg"]),
        } for r in rows]

    def _active_package(self, request_id: int):
        return self._row(
            "SELECT * FROM pick_packages WHERE request_id=? "
            "AND status IN (?, ?) ORDER BY id",
            (request_id, PKG_PICKED, PKG_HELD))

    def build_request_view(self, row) -> dict:
        out = {
            "id": row["id"],
            "request_no": row["request_no"],
            "shop_name": row["shop_name"],
            "required_weight_g": mg_to_grams(row["required_mg"]),
            "required_mg": row["required_mg"],
            "status": row["status"],
            "note": row["note"],
            "created_at": row["created_at"],
            "canceled_at": row["canceled_at"],
            "accepted_batches": self._accepted_view(row["id"]),
        }
        pkg = self._active_package(row["id"])
        if pkg is not None:
            out["active_package"] = {
                "package_id": pkg["id"],
                "pick_no": pkg["pick_no"],
                "status": pkg["status"],
                "lines": self._package_lines(pkg["id"]),
                "created_at": pkg["created_at"],
            }
        ship = self._row("SELECT * FROM ship_records WHERE request_id=?",
                         (row["id"],))
        if ship is not None:
            shipped_pkg = self._get("pick_packages", ship["package_id"])
            out["shipment"] = {
                "ship_id": ship["id"],
                "pick_no": ship["pick_no"],
                "shop_name": ship["shop_name"],
                "shipped_at": ship["shipped_at"],
                "lines": self._package_lines(ship["package_id"]),
                "package_status": shipped_pkg["status"],
            }
        return out

    def list_requests(self, user: dict,
                      status: Optional[str] = None) -> list[dict]:
        require_role(user, "admin")
        sql = "SELECT * FROM requisition_requests WHERE 1=1"
        params: list[Any] = []
        if status:
            if status not in (STATUS_WAITING, STATUS_ALLOCATABLE, STATUS_PICKED,
                              STATUS_HELD, STATUS_SHIPPED, STATUS_CANCELED):
                raise bad(f"unknown status filter: {status}")
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id"
        return [self.build_request_view(r) for r in self._all(sql, tuple(params))]

    def request_detail(self, user: dict, request_id: int) -> dict:
        require_role(user, "admin")
        return self.build_request_view(
            self._get("requisition_requests", request_id))

    def suggestions(self, user: dict) -> dict:
        """One batch-weight plan that fills every currently allocatable
        request simultaneously."""
        require_role(user, "admin")
        with immediate_transaction(self.conn):
            avail = self.bulk_available()
            open_reqs = {r["id"]: r for r in self._open_requests()}
            ids = self.refresh_open_requests()
            reqs = [open_reqs[i] for i in sorted(ids)]
            joint = max_flow_suggestion(reqs, avail) if reqs else {}
            plan = []
            for r in reqs:
                row = self._get("requisition_requests", r["id"])
                lines = [{
                    "production_batch_id": b,
                    "production_batch_code":
                        self._get("production_batches", b)["code"],
                    "weight_g": mg_to_grams(w),
                    "amount_mg": w,
                } for b, w in sorted((joint or {}).get(r["id"], {}).items())]
                plan.append({
                    "request_id": r["id"],
                    "request_no": row["request_no"],
                    "shop_name": row["shop_name"],
                    "required_weight_g": mg_to_grams(r["required_mg"]),
                    "suggested_lines": lines,
                })
            return {
                "allocatable_request_ids": sorted(ids),
                "bulk_available": [
                    {"production_batch_id": b,
                     "production_batch_code":
                         self._get("production_batches", b)["code"],
                     "available_weight_g": mg_to_grams(w),
                     "available_mg": w}
                    for b, w in sorted(avail.items())],
                "plan": plan,
            }

    # ----- writes ----------------------------------------------------------

    def register_request(self, user: dict, *, request_no: str,
                         shop_name: str, required_weight_g: Any,
                         accepted_batch_ids: list[int],
                         request_id: Optional[str] = None,
                         note: str = "") -> dict:
        payload = {
            "request_no": request_no,
            "shop_name": shop_name,
            "required_weight_g": required_weight_g,
            "accepted_batch_ids": list(accepted_batch_ids),
            "note": note or "",
        }

        def action() -> dict:
            if not isinstance(request_no, str) or not request_no.strip():
                raise bad("request_no (申请号) is required")
            no = request_no.strip()
            if not isinstance(shop_name, str) or not shop_name.strip():
                raise bad("shop_name (门店) is required")
            if self._row("SELECT 1 FROM requisition_requests WHERE request_no=?",
                         (no,)):
                raise conflict(f"申请号 {no} 已登记")
            required_mg = parse_grams_to_mg(
                required_weight_g, "required_weight_g")
            if not isinstance(accepted_batch_ids, list) \
                    or not accepted_batch_ids:
                raise bad("accepted_batch_ids 必须是非空的正式生产批 id 列表")
            clean_ids: list[int] = []
            for x in accepted_batch_ids:
                if isinstance(x, bool) or not isinstance(x, int):
                    raise bad("accepted_batch_ids 必须是整数 id")
                if x not in clean_ids:
                    clean_ids.append(x)
            for bid in clean_ids:
                self._get("production_batches", bid)
            now = utcnow()
            cur = self.conn.execute(
                """INSERT INTO requisition_requests(request_no, shop_name,
                     required_mg, status, note, created_at)
                   VALUES (?,?,?, ?, ?, ?)""",
                (no, shop_name.strip(), required_mg, STATUS_WAITING,
                 note or "", now))
            req_pk = cur.lastrowid
            for bid in clean_ids:
                self.conn.execute(
                    """INSERT INTO requisition_accepted_batches(request_id,
                         production_batch_id) VALUES (?,?)""",
                    (req_pk, bid))
            self.refresh_open_requests()
            return self.build_request_view(
                self._get("requisition_requests", req_pk))

        return self._write(user, request_id, "requisition.request",
                           payload, action)

    def cancel_request(self, user: dict, *, request_pk: int,
                       request_id: Optional[str] = None,
                       reason: str = "") -> dict:
        payload = {"request_pk": request_pk, "reason": reason or ""}

        def action() -> dict:
            row = self._get("requisition_requests", int(request_pk))
            if row["status"] not in OPEN_STATUSES:
                raise conflict(
                    f"申请 {row['request_no']} 当前状态 {row['status']}，"
                    "只有仍在待拣（可配/缺货等待）的申请可以取消；"
                    "已拣包须先整包退回")
            self.conn.execute(
                "UPDATE requisition_requests SET status=?, canceled_at=? "
                "WHERE id=?",
                (STATUS_CANCELED, utcnow(), row["id"]))
            self.refresh_open_requests()
            out = self.build_request_view(
                self._get("requisition_requests", row["id"]))
            out["cancel_reason"] = reason or ""
            return out

        return self._write(user, request_id, "requisition.cancel",
                           payload, action)

    def pick(self, user: dict, *, request_pk: int,
             lines: list[dict], pick_no: Optional[str] = None,
             request_id: Optional[str] = None) -> dict:
        payload = {
            "request_pk": request_pk,
            "pick_no": pick_no,
            "lines": lines,
        }

        def action() -> dict:
            row = self._get("requisition_requests", int(request_pk))
            if row["status"] not in OPEN_STATUSES:
                raise conflict(
                    f"申请 {row['request_no']} 当前状态 {row['status']}，"
                    "只能为待拣申请拣货")
            if not isinstance(lines, list) or not lines:
                raise bad("lines 必须是非空的 {production_batch_id, weight_g} "
                          "拣货明细列表")
            accepted = {b for b in self._open_requests_accepted(row["id"])}
            parsed: list[tuple[int, int]] = []
            seen: set[int] = set()
            for idx, ln in enumerate(lines):
                if not isinstance(ln, dict):
                    raise bad(f"lines[{idx}] 必须是对象")
                bid = ln.get("production_batch_id")
                if isinstance(bid, bool) or not isinstance(bid, int):
                    raise bad(f"lines[{idx}].production_batch_id 必须是整数")
                if bid in seen:
                    raise bad(f"成品批 {bid} 在拣货明细中重复，请合并为一行")
                seen.add(bid)
                mg = parse_grams_to_mg(ln.get("weight_g"),
                                       f"lines[{idx}].weight_g")
                if bid not in accepted:
                    pb = self._get("production_batches", bid)
                    raise conflict(
                        f"成品批 {pb['code']} 不在申请 {row['request_no']} "
                        "接受的批次范围内")
                pb = self._get("production_batches", bid)
                if pb["status"] == "in_recheck":
                    raise conflict(
                        f"成品批 {pb['code']} 正在复核，散货已退出配货范围，"
                        "不能拣出")
                parsed.append((bid, mg))
            total = sum(mg for _, mg in parsed)
            if total != row["required_mg"]:
                raise conflict(
                    f"拣货合计 {mg_to_grams(total)} g 与申请所需 "
                    f"{mg_to_grams(row['required_mg'])} g 不符，必须足额拣货")

            # Reserve the pick tentatively, then prove that every OTHER
            # currently allocatable request remains satisfiable.
            before_ids = self.refresh_open_requests()
            if row["id"] not in before_ids:
                raise conflict(
                    f"申请 {row['request_no']} 当前缺货等待，尚不能拣货")
            other_ids = before_ids - {row["id"]}
            avail = self.bulk_available()
            for bid, mg in parsed:
                if mg > avail.get(bid, 0):
                    pb = self._get("production_batches", bid)
                    raise conflict(
                        f"成品批 {pb['code']} 散货不足：需 {mg_to_grams(mg)} g，"
                        f"可用 {mg_to_grams(avail.get(bid, 0))} g")
                avail[bid] -= mg
            others = [r for r in self._open_requests()
                      if r["id"] in other_ids]
            if max_flow_suggestion(others, avail) is None:
                raise conflict(
                    "该拣货配法会使其余当前可配申请无法同时配齐，已拒绝；"
                    "请调整批次重量或改配其他待拣申请腾出余量")

            no = (pick_no or "").strip() or self._next_pick_no()
            if self._row("SELECT 1 FROM pick_packages WHERE pick_no=?", (no,)):
                raise conflict(f"拣货号 {no} 已存在")
            now = utcnow()
            pkg_cur = self.conn.execute(
                """INSERT INTO pick_packages(pick_no, request_id, shop_name,
                     status, request_id_ref, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (no, row["id"], row["shop_name"], PKG_PICKED,
                 request_id or None, now))
            package_id = pkg_cur.lastrowid
            for bid, mg in parsed:
                self.conn.execute(
                    """INSERT INTO pick_package_lines(package_id,
                         production_batch_id, amount_mg) VALUES (?,?,?)""",
                    (package_id, bid, mg))
            # Acceptance-order journal: picking moves the line weights out of
            # bulk as one complete entry (used by stocktake intervals).
            record_movements(
                self.conn, "pick", f"pick_package:{package_id}",
                [(bid, -mg) for bid, mg in parsed],
                request_id=request_id,
                detail={"pick_no": no, "request_no": row["request_no"],
                        "shop_name": row["shop_name"]})
            self.conn.execute(
                "UPDATE requisition_requests SET status=? WHERE id=?",
                (STATUS_PICKED, row["id"]))
            self.refresh_open_requests()
            return self._package_view(
                self._get("pick_packages", package_id))

        return self._write(user, request_id, "requisition.pick",
                           payload, action)

    def _open_requests_accepted(self, request_id: int) -> list[int]:
        return [r["production_batch_id"] for r in self._all(
            "SELECT production_batch_id FROM requisition_accepted_batches "
            "WHERE request_id=? ORDER BY production_batch_id", (request_id,))]

    def return_package(self, user: dict, *, package_id: int,
                       request_id: Optional[str] = None,
                       reason: str = "") -> dict:
        payload = {"package_id": package_id, "reason": reason or ""}

        def action() -> dict:
            pkg = self._get("pick_packages", int(package_id))
            if pkg["status"] not in ACTIVE_PKG_STATUSES:
                raise conflict(
                    f"拣货包 {pkg['pick_no']} 当前状态 {pkg['status']}，"
                    "只有在途（待交运/暂扣）包可以整包退回")
            req = self._get("requisition_requests", pkg["request_id"])
            self.conn.execute(
                "UPDATE pick_packages SET status=?, returned_at=? WHERE id=?",
                (PKG_RETURNED, utcnow(), pkg["id"]))
            ret_cur = self.conn.execute(
                """INSERT INTO pick_returns(package_id, request_id, pick_no,
                     reason, request_id_ref, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (pkg["id"], req["id"], pkg["pick_no"], reason or "",
                 request_id or None, utcnow()))
            return_id = ret_cur.lastrowid
            # Whole-package return restores every line to bulk as one entry.
            record_movements(
                self.conn, "package_return", f"pick_return:{return_id}",
                [(ln["production_batch_id"], ln["amount_mg"])
                 for ln in self._package_lines(pkg["id"])],
                request_id=request_id,
                detail={"pick_no": pkg["pick_no"], "reason": reason or ""})
            # The request re-enters the waiting queue in its ORIGINAL order
            # (its id never changes); each returned line's batch is bulk
            # again subject to that batch's own recheck state.
            self.conn.execute(
                "UPDATE requisition_requests SET status=? WHERE id=?",
                (STATUS_WAITING, req["id"]))
            allocatable = self.refresh_open_requests()
            out = self._package_view(self._get("pick_packages", pkg["id"]))
            out["return"] = {
                "request_id": req["id"],
                "request_no": req["request_no"],
                "reason": reason or "",
                "request_now_allocatable": req["id"] in allocatable,
            }
            return out

        return self._write(user, request_id, "requisition.return",
                           payload, action)

    def ship_package(self, user: dict, *, package_id: int,
                     request_id: Optional[str] = None,
                     note: str = "") -> dict:
        payload = {"package_id": package_id, "note": note or ""}

        def action() -> dict:
            pkg = self._get("pick_packages", int(package_id))
            if pkg["status"] == PKG_SHIPPED:
                raise conflict(f"拣货包 {pkg['pick_no']} 已交运，不能重复交运")
            if pkg["status"] == PKG_RETURNED:
                raise conflict(f"拣货包 {pkg['pick_no']} 已退回散货，不能交运")
            if pkg["status"] == PKG_HELD:
                raise conflict(
                    f"拣货包 {pkg['pick_no']} 涉及的成品批仍在复核暂扣，"
                    "须等全部涉及批次结束复核后才能交运")
            req = self._get("requisition_requests", pkg["request_id"])
            if self._row("SELECT 1 FROM ship_records WHERE request_id=?",
                         (req["id"],)):
                raise conflict(
                    f"申请 {req['request_no']} 已交运过，一单只交运一次")
            now = utcnow()
            self.conn.execute(
                "UPDATE pick_packages SET status=?, shipped_at=? WHERE id=?",
                (PKG_SHIPPED, now, pkg["id"]))
            cur = self.conn.execute(
                """INSERT INTO ship_records(package_id, request_id, pick_no,
                     shop_name, request_id_ref, shipped_at)
                   VALUES (?,?,?,?,?,?)""",
                (pkg["id"], req["id"], pkg["pick_no"], req["shop_name"],
                 request_id or None, now))
            self.conn.execute(
                "UPDATE requisition_requests SET status=? WHERE id=?",
                (STATUS_SHIPPED, req["id"]))
            self.refresh_open_requests()
            ship_id = cur.lastrowid
            return {
                "ship_id": ship_id,
                "request_id": req["id"],
                "request_no": req["request_no"],
                "package_id": pkg["id"],
                "pick_no": pkg["pick_no"],
                "shop_name": req["shop_name"],
                "shipped_at": now,
                "note": note or "",
                "lines": self._package_lines(pkg["id"]),
            }

        return self._write(user, request_id, "requisition.ship",
                           payload, action)

    # ----- history ----------------------------------------------------------

    def _package_view(self, row) -> dict:
        return {
            "package_id": row["id"],
            "pick_no": row["pick_no"],
            "request_id": row["request_id"],
            "shop_name": row["shop_name"],
            "status": row["status"],
            "created_at": row["created_at"],
            "returned_at": row["returned_at"],
            "shipped_at": row["shipped_at"],
            "lines": self._package_lines(row["id"]),
        }

    def list_packages(self, user: dict,
                      request_pk: Optional[int] = None,
                      status: Optional[str] = None) -> list[dict]:
        require_role(user, "admin")
        sql = "SELECT * FROM pick_packages WHERE 1=1"
        params: list[Any] = []
        if request_pk is not None:
            sql += " AND request_id=?"
            params.append(int(request_pk))
        if status:
            if status not in (PKG_PICKED, PKG_HELD, PKG_RETURNED, PKG_SHIPPED):
                raise bad(f"unknown package status filter: {status}")
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY id"
        return [self._package_view(r) for r in self._all(sql, tuple(params))]

    def list_returns(self, user: dict,
                     package_id: Optional[int] = None) -> list[dict]:
        require_role(user, "admin")
        sql = "SELECT * FROM pick_returns WHERE 1=1"
        params: list[Any] = []
        if package_id is not None:
            sql += " AND package_id=?"
            params.append(int(package_id))
        sql += " ORDER BY id"
        return [dict(r) for r in self._all(sql, tuple(params))]

    def list_shipments(self, user: dict) -> list[dict]:
        require_role(user, "admin")
        out = []
        for s in self._all("SELECT * FROM ship_records ORDER BY id"):
            out.append({
                "ship_id": s["id"],
                "request_id": s["request_id"],
                "package_id": s["package_id"],
                "pick_no": s["pick_no"],
                "shop_name": s["shop_name"],
                "shipped_at": s["shipped_at"],
                "lines": self._package_lines(s["package_id"]),
            })
        return out


# ---------------------------------------------------------------------------
# hooks reused by the existing recheck workflow and consignment sales
# ---------------------------------------------------------------------------

def after_recheck_batches_opened(conn, batch_ids: list[int]) -> None:
    """Run inside the recheck-opening transaction (correct_source).

    The batches' bulk weight has already left the allocation range (bulk
    availability treats in_recheck as zero).  Hold every active picked
    package that contains any of these batches, then re-judge the waiting
    requests against the current stock.
    """
    svc = RequisitionService(conn)
    if batch_ids:
        placeholders = ",".join("?" * len(batch_ids))
        conn.execute(
            f"""UPDATE pick_packages SET status=?
                WHERE status=? AND id IN (
                    SELECT DISTINCT ppl.package_id
                    FROM pick_package_lines ppl
                    WHERE ppl.production_batch_id IN ({placeholders}))""",
            (PKG_HELD, PKG_PICKED, *batch_ids))
        held_requests = [r["request_id"] for r in conn.execute(
            f"""SELECT DISTINCT pp.request_id FROM pick_packages pp
                WHERE pp.status=? AND pp.id IN (
                    SELECT DISTINCT ppl.package_id FROM pick_package_lines ppl
                    WHERE ppl.production_batch_id IN ({placeholders}))""",
            (PKG_HELD, *batch_ids))]
        for rid in held_requests:
            conn.execute(
                "UPDATE requisition_requests SET status=? WHERE id=? "
                "AND status=?",
                (STATUS_HELD, rid, STATUS_PICKED))
    svc.refresh_open_requests()


def after_recheck_batches_resolved(conn, batch_ids: list[int]) -> None:
    """Run inside the recheck-resolution transaction when a production batch
    returns to normal (all its recheck items resolved).

    A held package resumes only when ALL batches it touches are out of
    recheck.  Waiting requests are then re-judged with the restored stock.
    """
    svc = RequisitionService(conn)
    held_pkgs = conn.execute(
        "SELECT * FROM pick_packages WHERE status=?", (PKG_HELD,)).fetchall()
    for pkg in held_pkgs:
        touching = [r["production_batch_id"] for r in conn.execute(
            "SELECT DISTINCT production_batch_id FROM pick_package_lines "
            "WHERE package_id=?", (pkg["id"],))]
        still_open = [b for b in touching
                      if conn.execute(
                          "SELECT status FROM production_batches WHERE id=?",
                          (b,)).fetchone()["status"] == "in_recheck"]
        if not still_open:
            conn.execute(
                "UPDATE pick_packages SET status=? WHERE id=?",
                (PKG_PICKED, pkg["id"]))
            conn.execute(
                "UPDATE requisition_requests SET status=? WHERE id=?",
                (STATUS_PICKED, pkg["request_id"]))
    svc.refresh_open_requests()


def sale_admissibility(conn, production_batch_id: int,
                       extra_sold_mg: int) -> None:
    """Guard consignment sale registration against the requisition stock.

    A new consignment sale must neither take already-picked tea nor make any
    currently allocatable requisition fall short.  Re-allocation (re-running
    the max-flow over the remaining bulk) may free headroom; if the
    allocatable set no longer fits, the sale is rejected.
    """
    svc = RequisitionService(conn)
    # Physical over-pick check: a sale never takes already-picked / shipped
    # tea.  Recheck does not destroy weight, so this view ignores recheck.
    physical = svc.bulk_available(apply_recheck=False)
    if physical.get(production_batch_id, 0) < extra_sold_mg:
        pb = conn.execute(
            "SELECT code FROM production_batches WHERE id=?",
            (production_batch_id,)).fetchone()
        raise conflict(
            f"成品批 {pb['code'] if pb else production_batch_id} 散货重量不足："
            "代销登记不得挪用已拣/已交运的茶")
    # Feasibility view: rechecking batches have left the requisition
    # allocation range, so the allocatable requests cannot draw on them.
    avail = svc.bulk_available(apply_recheck=True)
    avail[production_batch_id] = avail.get(production_batch_id, 0) \
        - extra_sold_mg
    allocatable_ids = svc.refresh_open_requests()
    reqs = [r for r in svc._open_requests()
            if r["id"] in allocatable_ids]
    if max_flow_suggestion(reqs, avail) is None:
        raise conflict(
            "该代销登记会使当前可配的领用申请缺货，已拒绝；"
            "可先改配待拣申请腾出余量后再登记")
