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
        self._send(err.status,
                   {"error": {"code": err.code, "message": err.message}})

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
        conn = db.connect(self.db_path)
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
                                [int(g) for g in groups])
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
              query: dict, ids: list[int]):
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
    return _Server((host, port), ApiHandler)
