"""HTTP end-to-end tests for the consignment settlement API.

Covers authentication/role gates (reviewers are refused settlement), request
number idempotency over HTTP (body and Idempotency-Key header), the full
settlement flow, the required correction-during-payment + partial-receipt
process against a REAL server with a restart, and concurrent sale
registrations serialized by the server.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from tea_review.app.server import build_server


class HttpClient:
    def __init__(self, base: str):
        self.base = base

    def request(self, method, path, body=None, token=None, headers=None):
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def login(self, username, password):
        status, payload = self.request(
            "POST", "/auth/login",
            {"username": username, "password": password})
        assert status == 200, payload
        return payload["data"]["token"]


def start_server(db_path: str, port: int):
    server = build_server("127.0.0.1", port, db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.15)
    return f"http://127.0.0.1:{port}/api/v1", server, thread


def bootstrap_formal_batch(h: HttpClient, admin: str, prod: str, revs: list[str],
                           tag: str, spec: list[tuple[int, str, float, float]],
                           total_g: float = 1000.0) -> dict:
    """Run the existing review -> seal -> unblind -> authorize -> produce
    workflow over HTTP to create a real formal production batch.

    spec: (submitter_id, raw_batch_code, mixed_weight_g, initial_weight_g).
    """
    batch_ids: dict[str, int] = {}
    for sid, code, mix_g, init_g in spec:
        st, p = h.request("POST", "/raw-batches", {
            "code": code, "submitter_id": sid,
            "initial_weight_g": init_g, "description": f"http {tag}"},
            token=admin)
        assert st == 200, p
        batch_ids[code] = p["data"]["id"]

    st, p = h.request("POST", "/rounds", {"code": f"R-SETTLE-{tag}"},
                      token=admin)
    assert st == 200, p
    rid = p["data"]["id"]

    recipe = [{"batch_id": batch_ids[code], "weight_g": mix_g}
              for _, code, mix_g, _ in spec]
    st, p = h.request("POST", f"/rounds/{rid}/samples/mix",
                      {"recipe": recipe, "drinkable_note": "85度"},
                      token=admin)
    assert st == 200, p
    sid = p["data"]["id"]

    for i in range(1, 5):
        st, p = h.request("POST", f"/rounds/{rid}/groups",
                           {"name": f"G-{tag}-{i}"}, token=admin)
        assert st == 200, p
        gid = p["data"]["id"]
        # seeded users: admin=1, rev1..rev4 = 2..5
        st, p = h.request("POST", f"/groups/{gid}/members",
                           {"user_id": i + 1}, token=admin)
        assert st == 200, p

    for i, score in enumerate([80, 82, 85, 90]):
        st, p = h.request("POST", f"/samples/{sid}/scores",
                           {"score": score}, token=revs[i])
        assert st == 200, p

    for action in ("seal", "unblind", "authorize"):
        st, p = h.request("POST", f"/rounds/{rid}/{action}", token=admin)
        assert st == 200, (action, p)

    st, p = h.request("GET", "/production/list", token=prod)
    assert st == 200, p
    auth = next(a for a in p["data"]
                if a["round_id"] == rid and a["status"] == "active")
    auth_id = auth["authorization_id"]
    pb_code = f"PB-{tag}"
    st, p = h.request("POST", f"/authorizations/{auth_id}/produce",
                       {"code": pb_code, "total_weight_g": total_g},
                       token=prod)
    assert st == 200, p
    return {"pb_id": p["data"]["id"], "pb_code": pb_code,
            "batch_ids": batch_ids}


class SettlementHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="tea_settle_http_")
        cls.db_path = os.path.join(cls.tmpdir, "settle.db")
        cls.base, cls.server, cls.thread = start_server(cls.db_path, 8093)
        cls.h = HttpClient(cls.base)
        cls.admin = cls.h.login("admin", "admin123")
        cls.revs = [cls.h.login(f"rev{i}", "review123") for i in range(1, 5)]
        cls.prod = cls.h.login("prod1", "prod123")
        cls.sub1 = cls.h.login("sub1", "sub123")
        cls.sub2 = cls.h.login("sub2", "sub123")
        cls.sub3 = cls.h.login("sub3", "sub123")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    # ------------------------------------------------------------------
    def test_01_authentication_and_role_gates(self):
        h = self.h
        st, _ = h.request("GET", "/settlement/workshops")
        self.assertEqual(st, 401)
        st, p = h.request("POST", "/consignment/sales",
                         {"sale_no": "X", "production_batch_id": 1,
                          "sold_weight_g": 1, "received_cents": 1},
                         token=self.revs[0])
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/settlement/workshops", token=self.revs[0])
        self.assertEqual(st, 403)
        # reviewers have no settlement view at all
        st, _ = h.request("GET", "/my/settlement", token=self.revs[0])
        self.assertEqual(st, 403)
        # submitters cannot register instructions or read the workshop ledger
        st, _ = h.request("POST", "/payment-instructions",
                          {"items": [{"submitter_id": 1,
                                      "amount_cents": 1}]},
                          token=self.sub1)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/settlement/workshops", token=self.sub1)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/consignment/sales", token=self.sub1)
        self.assertEqual(st, 403)
        # submitter can read their own settlement
        st, p = h.request("GET", "/my/settlement", token=self.sub1)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["submitter"]["code"], "S01")
        self.assertEqual(p["data"]["account"]["earned_cents"], 0)

    def test_02_http_flow_idempotency_receipts_and_cancel(self):
        h, admin = self.h, self.admin
        boot = bootstrap_formal_batch(
            h, admin, self.prod, self.revs, "FLOW",
            spec=[(1, "RA-FLOW", 600.0, 1200.0),
                  (2, "RB-FLOW", 400.0, 800.0)])
        pb_id = boot["pb_id"]

        # register sale with request number in the body
        body = {"sale_no": "SL-HTTP-1", "production_batch_id": pb_id,
                "sold_weight_g": 1000, "received_cents": 10000,
                "request_id": "http-sale-1"}
        st, p = h.request("POST", "/consignment/sales", body, token=admin)
        self.assertEqual(st, 200, p)
        sale = p["data"]
        sale_id = sale["id"]
        self.assertEqual({l["batch_code"]: l["amount_cents"]
                          for l in sale["allocation"]},
                         {"RA-FLOW": 6000, "RB-FLOW": 4000})

        # identical replay returns the original result, no duplicate
        st, p2 = h.request("POST", "/consignment/sales", body, token=admin)
        self.assertEqual(st, 200, p2)
        self.assertEqual(p2["data"]["id"], sale_id)
        st, p = h.request("GET", f"/consignment/sales?production_batch_id={pb_id}",
                          token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(len(p["data"]), 1)

        # same request number, changed content -> 409
        bad = dict(body, received_cents=9999)
        st, p = h.request("POST", "/consignment/sales", bad, token=admin)
        self.assertEqual(st, 409)
        self.assertEqual(p["error"]["code"], "conflict")

        # refund 2000 -> net 8000 -> 4800 / 3200
        st, p = h.request("POST", "/consignment/refunds", {
            "refund_no": "RF-HTTP-1", "sale_id": sale_id,
            "amount_cents": 2000, "request_id": "http-rf-1"}, token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["sale"]["net_cents"], 8000)
        self.assertEqual({l["batch_code"]: l["amount_cents"]
                          for l in p["data"]["sale"]["allocation"]},
                         {"RA-FLOW": 4800, "RB-FLOW": 3200})
        st, p2 = h.request("POST", "/consignment/refunds", {
            "refund_no": "RF-HTTP-1", "sale_id": sale_id,
            "amount_cents": 2000, "request_id": "http-rf-1"}, token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(p2["data"]["refund"]["id"], p["data"]["refund"]["id"])

        # instruction to S01 for 3000 (quota after refund = 4800)
        st, p = h.request("POST", "/payment-instructions", {
            "instruction_no": "PI-HTTP-1",
            "items": [{"submitter_id": 1, "amount_cents": 3000}],
            "request_id": "http-pi-1"}, token=admin)
        self.assertEqual(st, 200, p)
        inst_id = p["data"]["id"]
        item_id = p["data"]["items"][0]["item_id"]

        # header-based idempotency for a second instruction to S02 (3200)
        hdr = {"Idempotency-Key": "http-pi-header-1"}
        ibody = {"instruction_no": "PI-HTTP-2",
                 "items": [{"submitter_id": 2, "amount_cents": 3200}]}
        st, p = h.request("POST", "/payment-instructions", ibody,
                          token=admin, headers=hdr)
        self.assertEqual(st, 200, p)
        pi2_id = p["data"]["id"]
        st, p2 = h.request("POST", "/payment-instructions", ibody,
                            token=admin, headers=hdr)
        self.assertEqual(st, 200)
        self.assertEqual(p2["data"]["id"], pi2_id)
        # same header key with different body is rejected
        st, _ = h.request("POST", "/payment-instructions",
                          {"instruction_no": "PI-HTTP-2X",
                           "items": [{"submitter_id": 2,
                                      "amount_cents": 1}]},
                          token=admin, headers=hdr)
        self.assertEqual(st, 409)

        # partial receipt 1000
        st, p = h.request("POST", "/bank-receipts", {
            "receipt_no": "BR-HTTP-1", "item_id": item_id,
            "amount_cents": 1000, "request_id": "http-br-1"}, token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["submitter_id"], 1)
        # over-receipt against remaining 2000
        st, _ = h.request("POST", "/bank-receipts", {
            "receipt_no": "BR-HTTP-X", "item_id": item_id,
            "amount_cents": 2001, "request_id": "http-br-x"}, token=admin)
        self.assertEqual(st, 409)
        # cancel the remaining 2000
        st, p = h.request("POST",
                          f"/payment-instruction-items/{item_id}/cancel",
                          {"reason": "余款不再打出",
                           "request_id": "http-cx-1"}, token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["cancellation"]["amount_cents"], 2000)

        # workshop reconciliation for S01: earned 4800, received 1000,
        # open 0 (3000 - 1000 - 2000 canceled) -> balance 3800
        st, p = h.request("GET", "/settlement/workshops", token=admin)
        self.assertEqual(st, 200)
        s01 = next(w for w in p["data"] if w["code"] == "S01")
        self.assertEqual(s01["earned_cents"], 4800)
        self.assertEqual(s01["received_cents"], 1000)
        self.assertEqual(s01["instruction_open_cents"], 0)
        self.assertEqual(s01["canceled_cents"], 2000)
        self.assertEqual(s01["balance_cents"], 3800)

        # submitter self view reflects the same account and records
        st, p = h.request("GET", "/my/settlement", token=self.sub1)
        self.assertEqual(st, 200)
        self.assertEqual(p["data"]["account"]["balance_cents"], 3800)
        self.assertTrue(any(r["receipt_no"] == "BR-HTTP-1"
                            for r in p["data"]["receipts"]))

        # sale detail carries the recomputation history
        st, p = h.request("GET", f"/consignment/sales/{sale_id}", token=admin)
        self.assertEqual(st, 200)
        self.assertEqual([r["reason"] for r in p["data"]["allocation_runs"]],
                         ["sale_created", "refund"])

        # instructions list contains both
        st, p = h.request("GET", "/payment-instructions", token=admin)
        nos = {i["instruction_no"] for i in p["data"]}
        self.assertIn("PI-HTTP-1", nos)
        self.assertIn("PI-HTTP-2", nos)
        self.assertEqual(
            next(i for i in p["data"] if i["instruction_no"] == "PI-HTTP-1")
            ["items"][0]["state"], "canceled")

    def test_03_headline_correction_mid_payment_partial_receipt_restart(self):
        # Fully isolated database/server so reconciliation numbers are exact.
        tmpdir = tempfile.mkdtemp(prefix="tea_headline_")
        db_path = os.path.join(tmpdir, "headline.db")
        base, server, thread = start_server(db_path, 8096)
        h = HttpClient(base)
        try:
            admin = h.login("admin", "admin123")
            prod = h.login("prod1", "prod123")
            revs = [h.login(f"rev{i}", "review123") for i in range(1, 5)]
            sub1 = h.login("sub1", "sub123")
            sub3 = h.login("sub3", "sub123")

            boot = bootstrap_formal_batch(
                h, admin, prod, revs, "HEAD",
                spec=[(1, "RA-HEAD", 600.0, 1200.0),
                      (2, "RB-HEAD", 400.0, 800.0)])
            ra_head_id = boot["batch_ids"]["RA-HEAD"]

            st, p = h.request("POST", "/consignment/sales", {
                "sale_no": "SL-HEAD", "production_batch_id": boot["pb_id"],
                "sold_weight_g": 1000, "received_cents": 10000,
                "request_id": "h-sale"}, token=admin)
            self.assertEqual(st, 200, p)
            sale_id = p["data"]["id"]

            st, p = h.request("POST", "/payment-instructions", {
                "instruction_no": "PI-HEAD",
                "items": [{"submitter_id": 1, "amount_cents": 6000},
                          {"submitter_id": 2, "amount_cents": 4000}],
                "request_id": "h-pi"}, token=admin)
            self.assertEqual(st, 200, p)
            items = {i["submitter_id"]: i["item_id"] for i in p["data"]["items"]}
            item_s01, item_s02 = items[1], items[2]

            # correction happens while the instruction is outstanding
            st, p = h.request("POST", f"/raw-batches/{ra_head_id}/correct-source",
                                {"new_submitter_id": 3,
                                 "reason": "付款途中来源更正"}, token=admin)
            self.assertEqual(st, 200, p)

            st, p = h.request("GET", "/settlement/workshops", token=admin)
            self.assertEqual(st, 200)
            recon = {w["code"]: w for w in p["data"]}
            self.assertEqual(recon["S01"]["earned_cents"], 0)
            self.assertEqual(recon["S01"]["instruction_open_cents"], 6000)
            self.assertEqual(recon["S01"]["balance_cents"], -6000)
            self.assertEqual(recon["S03"]["earned_cents"], 6000)
            self.assertEqual(recon["S03"]["balance_cents"], 6000)

            # the new owner sees the transferred settlement
            st, p = h.request("GET", "/my/settlement", token=sub3)
            self.assertEqual(st, 200, p)
            self.assertEqual(p["data"]["account"]["earned_cents"], 6000)
            self.assertTrue(any(s["sale_no"] == "SL-HEAD"
                                for s in p["data"]["sales"]))

            # later: partial receipt against the ORIGINAL S01 payee item
            st, p = h.request("POST", "/bank-receipts", {
                "receipt_no": "BR-HEAD-1", "item_id": item_s01,
                "amount_cents": 2000, "request_id": "h-br1"}, token=admin)
            self.assertEqual(st, 200, p)
            self.assertEqual(p["data"]["submitter_id"], 1)
            # and the S02 line is paid in full
            st, p = h.request("POST", "/bank-receipts", {
                "receipt_no": "BR-HEAD-2", "item_id": item_s02,
                "amount_cents": 4000, "request_id": "h-br2"}, token=admin)
            self.assertEqual(st, 200, p)

            st, p = h.request("GET", "/settlement/workshops", token=admin)
            recon = {w["code"]: w for w in p["data"]}
            self.assertEqual((recon["S01"]["received_cents"],
                              recon["S01"]["instruction_open_cents"],
                              recon["S01"]["balance_cents"]),
                             (2000, 4000, -6000))
            self.assertEqual((recon["S02"]["received_cents"],
                              recon["S02"]["instruction_open_cents"],
                              recon["S02"]["balance_cents"]),
                             (4000, 0, 0))
            self.assertEqual(recon["S03"]["earned_cents"], 6000)

            # submitter S01 sees the negative carried balance after restart too
            # ---- simulate process restart: new server, same db file ----
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            base2, server2, thread2 = start_server(db_path, 8097)
            h.base = base2
            try:
                st, p = h.request("GET", "/settlement/workshops", token=admin)
                self.assertEqual(st, 200, p)
                recon = {w["code"]: w for w in p["data"]}
                self.assertEqual((recon["S01"]["received_cents"],
                                  recon["S01"]["instruction_open_cents"],
                                  recon["S01"]["balance_cents"]),
                                 (2000, 4000, -6000))
                self.assertEqual(recon["S03"]["earned_cents"], 6000)
                st, p = h.request("GET", "/payment-instructions", token=admin)
                self.assertEqual(len(p["data"]), 1)
                pi = p["data"][0]
                self.assertEqual(pi["instruction_no"], "PI-HEAD")
                s01_item = next(i for i in pi["items"]
                                if i["submitter_id"] == 1)
                self.assertEqual(s01_item["received_cents"], 2000)
                self.assertEqual(s01_item["remaining_cents"], 4000)
                st, p = h.request("GET", "/my/settlement", token=sub1)
                self.assertEqual(st, 200)
                self.assertEqual(p["data"]["account"]["balance_cents"], -6000)
                st, p = h.request("GET", f"/consignment/sales/{sale_id}",
                                   token=admin)
                ra = next(l for l in p["data"]["allocation"]
                          if l["batch_code"] == "RA-HEAD")
                self.assertEqual(ra["submitter_id"], 3)
                self.assertEqual(p["data"]["allocation_version"], 2)
            finally:
                server2.shutdown()
                server2.server_close()
                thread2.join(timeout=5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_04_concurrent_sales_over_http_cap(self):
        h, admin = self.h, self.admin
        boot = bootstrap_formal_batch(
            h, admin, self.prod, self.revs, "CAP",
            spec=[(1, "RA-CAP", 1000.0, 3000.0)], total_g=1000.0)
        pb_id = boot["pb_id"]

        def one(i: int):
            st, p = h.request("POST", "/consignment/sales", {
                "sale_no": f"HC-{i:02d}", "production_batch_id": pb_id,
                "sold_weight_g": 100, "received_cents": 100,
                "request_id": f"HREQ-CAP-{i:02d}"}, token=admin)
            return st

        with ThreadPoolExecutor(max_workers=20) as pool:
            statuses = list(pool.map(one, range(20)))
        self.assertEqual(sorted(statuses).count(200), 10)
        self.assertEqual(sorted(statuses).count(409), 10)

        st, p = h.request(
            "GET", f"/consignment/sales?production_batch_id={pb_id}",
            token=admin)
        self.assertEqual(st, 200)
        sales = p["data"]
        self.assertEqual(len(sales), 10)
        self.assertEqual(sum(s["sold_weight_mg"] for s in sales), 1_000_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
