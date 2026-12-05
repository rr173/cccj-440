"""HTTP layer built on the Python standard library.

Run with:  python -m tea_review.run   (or run.py)

Auth: POST /api/v1/auth/login with {"username","password"} returns a token;
send it later as `Authorization: Bearer <token>` or `X-Auth-Token`.

All weights in JSON payloads/responses are grams (float, milligram precision).
"""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from . import db
from .services import ApiError, Service
from .settlement import SettlementService
from .requisition import RequisitionService
from .stocktake import StocktakeService

Handler = Callable[["ApiHandler", dict, dict], object]


def body_fields(body: dict, *required: str) -> None:
    for f in required:
        if f not in body:
            raise ApiError(400, "bad_request", f"missing field: {f}")


# (method, compiled path pattern, handler name, allowed roles or None)
ROUTES: list[tuple[str, re.Pattern, str, Optional[tuple[str, ...]]]] = [
    ("GET", r"/health$", "health", None),
    ("POST", r"/auth/login$", "login", None),
    ("GET", r"/me$", "me", None),

    ("POST", r"/submitters$", "create_submitter", ("admin",)),
    ("GET", r"/submitters$", "list_submitters", ("admin", "production")),

    ("POST", r"/raw-batches$", "create_raw_batch", ("admin",)),
    ("GET", r"/raw-batches$", "list_raw_batches", ("admin", "production")),

    ("GET", r"/ledger$", "ledger", ("admin", "production", "submitter")),

    ("POST", r"/rounds$", "create_round", ("admin",)),
    ("GET", r"/rounds$", "list_rounds", None),
    ("GET", r"/rounds/(\d+)$", "round_detail", None),
    ("POST", r"/rounds/(\d+)/seal$", "seal_round", ("admin",)),
    ("POST", r"/rounds/(\d+)/unblind$", "unblind_round", ("admin",)),
    ("POST", r"/rounds/(\d+)/authorize$", "authorize_round", ("admin",)),

    ("POST", r"/rounds/(\d+)/samples/mix$", "mix_sample", ("admin",)),
    ("GET", r"/rounds/(\d+)/samples$", "list_samples",
     ("admin", "production", "reviewer")),
    ("GET", r"/samples/(\d+)$", "sample_detail", ("admin", "production")),
    ("POST", r"/samples/(\d+)/portions$", "portion_sample", ("admin",)),
    ("POST", r"/samples/(\d+)/recover$", "recover_sample", ("admin",)),

    ("POST", r"/rounds/(\d+)/groups$", "add_group", ("admin",)),
    ("GET", r"/rounds/(\d+)/groups$", "groups_view",
     ("admin", "production", "reviewer")),
    ("POST", r"/groups/(\d+)/members$", "add_group_member", ("admin",)),
    ("POST", r"/members/(\d+)/withdraw$", "withdraw_member", ("admin",)),
    ("POST", r"/rounds/(\d+)/conflicts$", "declare_conflict", ("admin",)),
    ("GET", r"/my/conflicts$", "my_conflicts", ("reviewer",)),

    ("GET", r"/rounds/(\d+)/blind-view$", "blind_view", ("reviewer",)),
    ("POST", r"/samples/(\d+)/scores$", "submit_score", ("reviewer",)),

    ("GET", r"/production/list$", "production_list",
     ("admin", "production")),
    ("POST", r"/authorizations/(\d+)/produce$", "produce", ("production",)),
    ("POST", r"/raw-batches/(\d+)/correct-source$", "correct_source",
     ("admin",)),
    ("GET", r"/corrections$", "list_corrections", ("admin", "production")),
    ("GET", r"/rechecks$", "recheck_list", ("admin", "production")),
    ("POST", r"/rechecks/(\d+)/resolve$", "resolve_recheck", ("admin",)),

    # ----- consignment settlement (代销结算) -----------------------------
    ("POST", r"/consignment/sales$", "settle_register_sale", ("admin",)),
    ("GET", r"/consignment/sales$", "settle_list_sales", ("admin",)),
    ("GET", r"/consignment/sales/(\d+)$", "settle_sale_detail", ("admin",)),
    ("POST", r"/consignment/refunds$", "settle_register_refund", ("admin",)),
    ("GET", r"/consignment/refunds$", "settle_list_refunds", ("admin",)),

    ("POST", r"/payment-instructions$", "settle_issue_instruction", ("admin",)),
    ("GET", r"/payment-instructions$", "settle_list_instructions", ("admin",)),
    ("GET", r"/payment-instructions/(\d+)$", "settle_instruction_detail",
     ("admin",)),
    ("POST", r"/bank-receipts$", "settle_register_receipt", ("admin",)),
    ("GET", r"/bank-receipts$", "settle_list_receipts", ("admin",)),
    ("POST", r"/payment-instruction-items/(\d+)/cancel$",
     "settle_cancel_item", ("admin",)),

    ("GET", r"/settlement/workshops$", "settle_workshops", ("admin",)),
    ("GET", r"/my/settlement$", "settle_my", ("submitter",)),

    # ----- 门店试饮领用（tea requisition，全部仅 admin） -------------------
    ("POST", r"/requisitions$", "requisition_register", ("admin",)),
    ("GET", r"/requisitions$", "requisition_list", ("admin",)),
    ("GET", r"/requisitions/suggestions$", "requisition_suggestions",
     ("admin",)),
    ("GET", r"/requisitions/(\d+)$", "requisition_detail", ("admin",)),
    ("POST", r"/requisitions/(\d+)/cancel$", "requisition_cancel",
     ("admin",)),
    ("POST", r"/requisitions/(\d+)/picks$", "requisition_pick", ("admin",)),
    ("GET", r"/pick-packages$", "pick_list", ("admin",)),
    ("GET", r"/pick-returns$", "pick_returns", ("admin",)),
    ("GET", r"/shipments$", "shipment_list", ("admin",)),
    ("POST", r"/pick-packages/(\d+)/return$", "pick_return", ("admin",)),
    ("POST", r"/pick-packages/(\d+)/ship$", "pick_ship", ("admin",)),

    # ----- 散茶盘点（stocktake） -----------------------------------------
    # 站务：盘点轮次/批次/两名称量人员、查本轮资料、整轮过账、作废；
    # 称量人员（weigher）：只办理指派给自己的取号与读数，只看本人记录。
    ("GET", r"/weighers$", "st_weigher_list", ("admin",)),
    ("POST", r"/weighers$", "st_weigher_create", ("admin",)),

    ("POST", r"/stocktake-rounds$", "st_round_create", ("admin",)),
    ("GET", r"/stocktake-rounds$", "st_round_list", ("admin",)),
    ("GET", r"/stocktake-rounds/(\d+)$", "st_round_detail", ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/post$", "st_round_post", ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/commit$", "st_round_post", ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/close$", "st_round_post", ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/complete$", "st_round_post",
     ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/cancel$", "st_round_cancel",
     ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/void$", "st_round_cancel",
     ("admin",)),
    ("POST", r"/stocktake-rounds/(\d+)/batches/(\d+)/tickets$",
     "st_nested_ticket", ("weigher",)),
    ("POST", r"/stocktake-rounds/(\d+)/batches/(\d+)/reading$",
     "st_nested_reading", ("weigher",)),
    ("POST", r"/stocktake-rounds/(\d+)/batches/(\d+)/report$",
     "st_nested_reading", ("weigher",)),

    # /stocktakes 作为盘点轮次的同义资源路径
    ("POST", r"/stocktakes$", "st_round_create", ("admin",)),
    ("GET", r"/stocktakes$", "st_round_list", ("admin",)),
    ("GET", r"/stocktakes/(\d+)$", "st_round_detail", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/post$", "st_round_post", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/commit$", "st_round_post", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/close$", "st_round_post", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/complete$", "st_round_post", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/cancel$", "st_round_cancel", ("admin",)),
    ("POST", r"/stocktakes/(\d+)/void$", "st_round_cancel", ("admin",)),

    ("GET", r"/my/stocktake-assignments$", "st_my_assignments",
     ("weigher",)),
    ("GET", r"/my/stocktakes$", "st_my_assignments", ("weigher",)),
    ("GET", r"/stocktake-assignments/(\d+)$", "st_assignment_detail",
     ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/tickets$", "st_ticket",
     ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/tickets/start$",
     "st_start_ticket", ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/tickets/end$",
     "st_end_ticket", ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/start-ticket$",
     "st_start_ticket", ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/end-ticket$",
     "st_end_ticket", ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/reading$", "st_reading",
     ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/readings$", "st_reading",
     ("weigher",)),
    ("POST", r"/stocktake-assignments/(\d+)/report$", "st_reading",
     ("weigher",)),
]


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "TeaReview/1.0"

    # injected by the server factory
    db_path: str = ""

    def log_message(self, fmt, *args):  # quieter logs
        if self.server and getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------------
    def _send(self, status: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False,
                          default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, err: ApiError) -> None:
        body = {"code": err.code, "message": err.message}
        if getattr(err, "details", None) is not None:
            body["details"] = err.details
        self._send(err.status, {"error": body})

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            raise ApiError(400, "bad_request", "invalid JSON body")
        if not isinstance(parsed, dict):
            raise ApiError(400, "bad_request", "JSON body must be an object")
        return parsed

    def _token(self) -> Optional[str]:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return self.headers.get("X-Auth-Token")

    # ------------------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        # Prefer the db path bound to this server instance so that multiple
        # servers (e.g. tests with isolated databases) can coexist in one
        # process; fall back to the class-level injection used by run.py.
        db_path = getattr(self.server, "db_path", "") or self.db_path
        conn = db.connect(db_path)
        try:
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/v1"):
                path = path[len("/api/v1"):] or "/"
            match = None
            for m, pattern, name, roles in ROUTES:
                if m != method:
                    continue
                mm = re.match(pattern, path)
                if mm:
                    match = (name, roles, mm.groups())
                    break
            if match is None:
                raise ApiError(404, "not_found", f"no route for {method} {path}")
            name, roles, groups = match
            svc = Service(conn)
            body = self._read_body() if method == "POST" else {}
            query = self._query_params()

            # Idempotency request number: body field wins, otherwise the
            # standard Idempotency-Key / X-Request-Id header.
            request_id = None
            if isinstance(body, dict):
                request_id = body.get("request_id")
            request_id = (request_id
                          or self.headers.get("Idempotency-Key")
                          or self.headers.get("X-Request-Id"))

            user = None
            if name not in ("login", "health"):
                user = svc.authenticate_token(self._token())
                if user is None:
                    raise ApiError(401, "unauthorized",
                                   "missing or invalid token")
                if roles is not None:
                    have = set(user["roles"].split(","))
                    if not have.intersection(roles):
                        raise ApiError(403, "forbidden",
                                       f"requires one of roles: {', '.join(roles)}")

            result = self._call(svc, name, user, body, query,
                                [int(g) for g in groups], request_id)
            self._send(200, {"data": result})
        except ApiError as err:
            self._send_error(err)
        except Exception as exc:  # last-resort guard, no stack traces leaked
            self._send_error(ApiError(500, "internal_error", str(exc)))
        finally:
            conn.close()

    def _query_params(self) -> dict:
        if "?" not in self.path:
            return {}
        from urllib.parse import parse_qs
        qs = parse_qs(self.path.split("?", 1)[1])
        return {k: v[0] for k, v in qs.items()}

    def _call(self, svc: Service, name: str, user, body: dict,
              query: dict, ids: list[int],
              request_id: Optional[str] = None):
        # ------------------------------------------------------------------
        if name == "health":
            return {"status": "ok", "service": "tea-review"}
        if name == "login":
            body_fields(body, "username", "password")
            u = svc.authenticate_password(body["username"], body["password"])
            return {"token": u["token"], "username": u["username"],
                    "display_name": u["display_name"], "roles": u["roles"]}
        if name == "me":
            return {"username": user["username"],
                    "display_name": user["display_name"],
                    "roles": user["roles"],
                    "submitter_id": user["submitter_id"]}

        # submitters / batches
        if name == "create_submitter":
            body_fields(body, "code", "name")
            return svc.create_submitter(user, body["code"], body["name"])
        if name == "list_submitters":
            return svc.list_submitters(user)
        if name == "create_raw_batch":
            body_fields(body, "code", "submitter_id", "initial_weight_g")
            return svc.create_raw_batch(
                user, body["code"], int(body["submitter_id"]),
                body["initial_weight_g"], body.get("description", ""))
        if name == "list_raw_batches":
            return svc.list_raw_batches(user)
        if name == "ledger":
            return svc.ledger(
                user,
                submitter_id=int(query["submitter_id"])
                if query.get("submitter_id") else None,
                batch_id=int(query["batch_id"]) if query.get("batch_id") else None)

        # rounds
        if name == "create_round":
            body_fields(body, "code")
            return svc.create_round(user, body["code"],
                                    body.get("kind", "initial"),
                                    body.get("parent_round_id"),
                                    body.get("source_correction_id"))
        if name == "list_rounds":
            return svc.list_rounds(user)
        if name == "round_detail":
            return svc.round_detail(user, ids[0])
        if name == "seal_round":
            return svc.seal_round(user, ids[0])
        if name == "unblind_round":
            return svc.unblind_round(user, ids[0])
        if name == "authorize_round":
            return svc.authorize_round(user, ids[0])

        # samples
        if name == "mix_sample":
            body_fields(body, "recipe")
            return svc.mix_sample(user, ids[0], body["recipe"],
                                  body.get("drinkable_note", ""))
        if name == "list_samples":
            return svc.list_samples(user, ids[0])
        if name == "sample_detail":
            return svc.sample_detail(svc._get("samples", ids[0]), user)
        if name == "portion_sample":
            body_fields(body, "ratio_num", "ratio_den")
            return svc.portion_sample(
                user, ids[0], int(body["ratio_num"]),
                int(body["ratio_den"]), body.get("purpose", ""))
        if name == "recover_sample":
            body_fields(body, "weight_g")
            return svc.recover_sample(
                user, ids[0], body["weight_g"], body.get("note", ""))

        # groups / members / conflicts
        if name == "add_group":
            body_fields(body, "name")
            return svc.add_group(user, ids[0], body["name"])
        if name == "groups_view":
            return svc.groups_view(user, ids[0])
        if name == "add_group_member":
            body_fields(body, "user_id")
            return svc.add_group_member(
                user, ids[0], int(body["user_id"]),
                bool(body.get("backfill", False)))
        if name == "withdraw_member":
            return svc.withdraw_member(user, ids[0])
        if name == "declare_conflict":
            body_fields(body, "user_id", "batch_id")
            return svc.declare_conflict(
                user, int(body["user_id"]), int(body["batch_id"]), ids[0])
        if name == "my_conflicts":
            return svc.my_conflicts(user)

        # review
        if name == "blind_view":
            return svc.blind_view(user, ids[0])
        if name == "submit_score":
            body_fields(body, "score")
            return svc.submit_score(
                user, ids[0], int(body["score"]), body.get("comment", ""))

        # production / correction / recheck
        if name == "production_list":
            return svc.production_list(user)
        if name == "produce":
            body_fields(body, "code", "total_weight_g")
            return svc.produce(
                user, ids[0], body["code"], body["total_weight_g"])
        if name == "correct_source":
            body_fields(body, "new_submitter_id")
            return svc.correct_source(
                user, ids[0], int(body["new_submitter_id"]),
                body.get("reason", ""))
        if name == "list_corrections":
            return svc.list_corrections(user)
        if name == "recheck_list":
            return svc.recheck_list(user)
        if name == "resolve_recheck":
            return svc.resolve_recheck(user, ids[0], body.get("note", ""))

        # ----- consignment settlement --------------------------------------
        if name.startswith("settle_"):
            st = SettlementService(svc.conn)
            if name == "settle_register_sale":
                body_fields(body, "sale_no", "production_batch_id",
                            "sold_weight_g", "received_cents")
                return st.register_sale(
                    user,
                    sale_no=body["sale_no"],
                    production_batch_id=int(body["production_batch_id"]),
                    sold_weight_g=body["sold_weight_g"],
                    received_cents=body["received_cents"],
                    request_id=request_id, note=body.get("note", ""))
            if name == "settle_list_sales":
                return st.list_sales(
                    user,
                    production_batch_id=int(query["production_batch_id"])
                    if query.get("production_batch_id") else None)
            if name == "settle_sale_detail":
                return st.sale_detail(user, ids[0])
            if name == "settle_register_refund":
                body_fields(body, "refund_no", "sale_id", "amount_cents")
                return st.register_refund(
                    user,
                    refund_no=body["refund_no"],
                    sale_id=int(body["sale_id"]),
                    amount_cents=body["amount_cents"],
                    request_id=request_id, note=body.get("note", ""))
            if name == "settle_list_refunds":
                return st.list_refunds(
                    user, sale_id=int(query["sale_id"])
                    if query.get("sale_id") else None)
            if name == "settle_issue_instruction":
                body_fields(body, "items")
                return st.issue_instruction(
                    user, items=body["items"],
                    instruction_no=body.get("instruction_no"),
                    request_id=request_id, note=body.get("note", ""))
            if name == "settle_list_instructions":
                return st.list_instructions(user)
            if name == "settle_instruction_detail":
                return st.instruction_detail(user, ids[0])
            if name == "settle_register_receipt":
                body_fields(body, "item_id", "amount_cents")
                return st.register_receipt(
                    user, item_id=int(body["item_id"]),
                    amount_cents=body["amount_cents"],
                    receipt_no=body.get("receipt_no"),
                    request_id=request_id, note=body.get("note", ""),
                    arrived_at=body.get("arrived_at"))
            if name == "settle_list_receipts":
                return st.list_receipts(
                    user,
                    item_id=int(query["item_id"]) if query.get("item_id") else None,
                    submitter_id=int(query["submitter_id"])
                    if query.get("submitter_id") else None)
            if name == "settle_cancel_item":
                return st.cancel_item_remainder(
                    user, item_id=ids[0], request_id=request_id,
                    reason=body.get("reason", ""))
            if name == "settle_workshops":
                return st.workshop_reconciliation(user)
            if name == "settle_my":
                return st.my_settlement(user)

        # ----- 门店试饮领用（tea requisition） ------------------------------
        if name.startswith("requisition_") or name in (
                "pick_list", "pick_returns", "shipment_list",
                "pick_return", "pick_ship"):
            rq = RequisitionService(svc.conn)
            if name == "requisition_register":
                body_fields(body, "request_no", "shop_name",
                            "required_weight_g", "accepted_batch_ids")
                return rq.register_request(
                    user,
                    request_no=body["request_no"],
                    shop_name=body["shop_name"],
                    required_weight_g=body["required_weight_g"],
                    accepted_batch_ids=body["accepted_batch_ids"],
                    request_id=request_id, note=body.get("note", ""))
            if name == "requisition_list":
                return rq.list_requests(user, status=query.get("status"))
            if name == "requisition_suggestions":
                return rq.suggestions(user)
            if name == "requisition_detail":
                return rq.request_detail(user, ids[0])
            if name == "requisition_cancel":
                return rq.cancel_request(
                    user, request_pk=ids[0], request_id=request_id,
                    reason=body.get("reason", ""))
            if name == "requisition_pick":
                body_fields(body, "lines")
                return rq.pick(
                    user, request_pk=ids[0], lines=body["lines"],
                    pick_no=body.get("pick_no"), request_id=request_id)
            if name == "pick_list":
                return rq.list_packages(
                    user,
                    request_pk=int(query["request_id"])
                    if query.get("request_id") else None,
                    status=query.get("status"))
            if name == "pick_returns":
                return rq.list_returns(
                    user,
                    package_id=int(query["package_id"])
                    if query.get("package_id") else None)
            if name == "shipment_list":
                return rq.list_shipments(user)
            if name == "pick_return":
                return rq.return_package(
                    user, package_id=ids[0], request_id=request_id,
                    reason=body.get("reason", ""))
            if name == "pick_ship":
                return rq.ship_package(
                    user, package_id=ids[0], request_id=request_id,
                    note=body.get("note", ""))

        # ----- 散茶盘点（stocktake） ---------------------------------------
        if name.startswith("st_"):
            st = StocktakeService(svc.conn)
            if name == "st_weigher_list":
                return st.list_weighers(user)
            if name == "st_weigher_create":
                body_fields(body, "username")
                return st.create_weigher(
                    user, username=body["username"],
                    display_name=body.get("display_name"),
                    password=body.get("password"),
                    request_id=request_id)
            if name == "st_round_create":
                return st.create_round(
                    user,
                    stocktake_no=body.get("stocktake_no")
                    or body.get("round_no"),
                    note=body.get("note", ""),
                    production_batch_ids=(
                        body.get("production_batch_ids")
                        or body.get("batch_ids") or []),
                    weigher_ids=(body.get("weigher_ids")
                                 or body.get("weigher_user_ids")
                                 or body.get("weighers") or []),
                    request_id=request_id)
            if name == "st_round_list":
                return st.list_rounds(user, status=query.get("status"))
            if name == "st_round_detail":
                return st.round_detail(user, ids[0])
            if name == "st_round_post":
                return st.post_round(user, ids[0], request_id=request_id)
            if name == "st_round_cancel":
                return st.cancel_round(
                    user, ids[0], request_id=request_id,
                    reason=body.get("reason", ""))
            if name == "st_nested_ticket":
                return st.take_ticket(
                    user, round_id=ids[0], batch_id=ids[1],
                    kind=body.get("kind") or body.get("ticket_kind")
                    or body.get("type"),
                    request_id=request_id)
            if name == "st_nested_reading":
                return st.report_reading(
                    user, round_id=ids[0], batch_id=ids[1],
                    weight_mg=body.get("weight_mg"),
                    weight_g=body.get("weight_g"),
                    request_id=request_id)
            if name in ("st_my_assignments", "st_my_stocktakes"):
                return st.my_assignments(user)
            if name == "st_assignment_detail":
                return st.assignment_detail(user, ids[0])
            if name == "st_ticket":
                return st.take_ticket(
                    user, assignment_id=ids[0],
                    kind=body.get("kind") or body.get("ticket_kind")
                    or body.get("type"),
                    request_id=request_id)
            if name == "st_start_ticket":
                return st.take_ticket(user, assignment_id=ids[0],
                                      kind="start", request_id=request_id)
            if name == "st_end_ticket":
                return st.take_ticket(user, assignment_id=ids[0],
                                      kind="end", request_id=request_id)
            if name in ("st_reading", "st_readings"):
                return st.report_reading(
                    user, assignment_id=ids[0],
                    weight_mg=body.get("weight_mg"),
                    weight_g=body.get("weight_g"),
                    request_id=request_id)

        raise ApiError(500, "internal_error", f"unhandled route {name}")


def build_server(host: str, port: int, db_path: str,
                 verbose: bool = False) -> ThreadingHTTPServer:
    db.init_schema(db.connect(db_path))
    db.seed_data(db.connect(db_path))

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    _Server.verbose = verbose
    ApiHandler.db_path = db_path
    server = _Server((host, port), ApiHandler)
    # Instance binding takes precedence over the shared class attribute and
    # keeps each server pointed at its own database when several run in one
    # process (test suites / embedded demos).
    server.db_path = db_path
    return server
