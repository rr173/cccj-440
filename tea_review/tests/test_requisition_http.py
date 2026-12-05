"""HTTP end-to-end tests for the shop tasting requisition (领用) API.

Covers admin-only role gates, request-number idempotency over HTTP, the full
register -> suggest -> pick -> ship / return lifecycle, and the two required
headline processes against a REAL server (with a restart):

* an earlier requisition switches accepted batches so a later, batch-pinned
  requisition is still filled;
* when product recheck opens, the picked package containing that batch is
  held whole (and can be returned while held) until the recheck resolves.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest

from tea_review.tests.test_settlement_http import (
    HttpClient,
    bootstrap_formal_batch,
    start_server,
)


class RequisitionHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="tea_requisition_http_")
        cls.db_path = os.path.join(cls.tmpdir, "requisition.db")
        cls.base, cls.server, cls.thread = start_server(cls.db_path, 8099)
        cls.h = HttpClient(cls.base)
        cls.admin = cls.h.login("admin", "admin123")
        cls.revs = [cls.h.login(f"rev{i}", "review123") for i in range(1, 5)]
        cls.prod = cls.h.login("prod1", "prod123")
        cls.rev_token = cls.revs[0]
        cls.sub_token = cls.h.login("sub1", "sub123")
        # Two independent 1000 g formal production batches.
        cls.b1 = bootstrap_formal_batch(
            cls.h, cls.admin, cls.prod, cls.revs, "RQH1",
            spec=[(1, "RA-RQH1", 600.0, 1200.0),
                  (2, "RB-RQH1", 400.0, 800.0)])
        cls.b2 = bootstrap_formal_batch(
            cls.h, cls.admin, cls.prod, cls.revs, "RQH2",
            spec=[(1, "RA-RQH2", 600.0, 1200.0),
                  (3, "RB-RQH2", 400.0, 800.0)])
        cls.p1, cls.p2 = cls.b1["pb_id"], cls.b2["pb_id"]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _register(self, no, shop, weight, batches, rid=None):
        body = {"request_no": no, "shop_name": shop,
                "required_weight_g": weight, "accepted_batch_ids": batches}
        if rid:
            body["request_id"] = rid
        st, p = self.h.request("POST", "/requisitions", body,
                               token=self.admin)
        self.assertEqual(st, 200, p)
        return p["data"]

    # ------------------------------------------------------------------
    def test_01_role_gates(self):
        h = self.h
        st, _ = h.request("GET", "/requisitions")
        self.assertEqual(st, 401)
        st, _ = h.request("POST", "/requisitions",
                          {"request_no": "X", "shop_name": "s",
                           "required_weight_g": 1,
                           "accepted_batch_ids": [self.p1]},
                          token=self.rev_token)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/requisitions", token=self.sub_token)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/requisitions/suggestions",
                          token=self.rev_token)
        self.assertEqual(st, 403)

    def test_02_headline_early_order_switches_batch_protects_later(self):
        h, admin = self.h, self.admin
        # R1 accepts both batches; R2 is pinned to P1; each needs 800 g.
        r1 = self._register("HREQ-1", "门店甲", 800, [self.p1, self.p2],
                            rid="hreq-1")
        r2 = self._register("HREQ-2", "门店乙", 800, [self.p1], rid="hreq-2")
        self.assertEqual(r1["status"], "allocatable")
        self.assertEqual(r2["status"], "allocatable")

        # The joint suggestion fills both at once and protects R2's P1.
        st, p = h.request("GET", "/requisitions/suggestions", token=admin)
        self.assertEqual(st, 200, p)
        plan = {x["request_id"]: {
            l["production_batch_id"]: l["amount_mg"]
            for l in x["suggested_lines"]} for x in p["data"]["plan"]}
        self.assertEqual(plan[r2["id"]], {self.p1: 800_000})
        self.assertEqual(sum(plan[r1["id"]].values()), 800_000)
        self.assertLessEqual(plan[r1["id"]].get(self.p1, 0), 200_000)

        # A third P2-pinned request cannot fit and must wait.
        r3 = self._register("HREQ-3", "门店丙", 800, [self.p2], rid="hreq-3")
        self.assertEqual(r3["status"], "waiting")

        # Picking R1 from P1 would starve the P1-only R2 -> rejected.
        st, p = h.request("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "HPK-BAD", "request_id": "hpk-bad",
            "lines": [{"production_batch_id": self.p1, "weight_g": 800}]},
            token=admin)
        self.assertEqual(st, 409, p)

        # An alternative full pick (200 P1 + 600 P2) keeps R2 feasible.
        st, p = h.request("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "HPK-1", "request_id": "hpk-1",
            "lines": [{"production_batch_id": self.p1, "weight_g": 200},
                      {"production_batch_id": self.p2, "weight_g": 600}]},
            token=admin)
        self.assertEqual(st, 200, p)
        pkg1 = p["data"]
        self.assertEqual(pkg1["status"], "picked")
        # R2 remains allocatable; R3 still waiting.
        st, p = h.request("GET", f"/requisitions/{r2['id']}", token=admin)
        self.assertEqual(p["data"]["status"], "allocatable")
        st, p = h.request("GET", f"/requisitions/{r3['id']}", token=admin)
        self.assertEqual(p["data"]["status"], "waiting")

        # Idempotent replay of the pick returns the same package, no dup.
        st, p2 = h.request("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "HPK-1", "request_id": "hpk-1",
            "lines": [{"production_batch_id": self.p1, "weight_g": 200},
                      {"production_batch_id": self.p2, "weight_g": 600}]},
            token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(p2["data"]["package_id"], pkg1["package_id"])
        # Same request number with changed content -> 409.
        st, p = h.request("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "HPK-1", "request_id": "hpk-1",
            "lines": [{"production_batch_id": self.p2, "weight_g": 800}]},
            token=admin)
        self.assertEqual(st, 409)

        # Pick and ship R2 (it gets the remaining 800 g of P1).
        st, p = h.request("POST", f"/requisitions/{r2['id']}/picks", {
            "pick_no": "HPK-2", "request_id": "hpk-2",
            "lines": [{"production_batch_id": self.p1, "weight_g": 800}]},
            token=admin)
        self.assertEqual(st, 200, p)
        pkg2_id = p["data"]["package_id"]
        st, p = h.request("POST", f"/pick-packages/{pkg2_id}/ship", {
            "request_id": "hship-2", "note": "交运门店乙"}, token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["shop_name"], "门店乙")
        # One shipment only.
        st, p = h.request("POST", f"/pick-packages/{pkg2_id}/ship", {
            "request_id": "hship-2x"}, token=admin)
        self.assertEqual(st, 409)

        # Shipments and package history are queryable.
        st, p = h.request("GET", "/shipments", token=admin)
        self.assertEqual(st, 200)
        self.assertTrue(any(s["pick_no"] == "HPK-2" for s in p["data"]))
        st, p = h.request("GET", "/pick-packages?status=shipped",
                          token=admin)
        self.assertTrue(all(x["status"] == "shipped" for x in p["data"]))

    def test_03_headline_recheck_holds_picked_package(self):
        # Isolated database/server so recheck state is exact.
        tmpdir = tempfile.mkdtemp(prefix="tea_recheck_http_")
        db_path = os.path.join(tmpdir, "recheck.db")
        base, server, thread = start_server(db_path, 8101)
        h = HttpClient(base)
        try:
            admin = h.login("admin", "admin123")
            prod = h.login("prod1", "prod123")
            revs = [h.login(f"rev{i}", "review123") for i in range(1, 5)]
            boot = bootstrap_formal_batch(
                h, admin, prod, revs, "RCHK",
                spec=[(1, "RA-RCHK", 600.0, 1200.0),
                      (2, "RB-RCHK", 400.0, 800.0)])
            pb_id, ra_id = boot["pb_id"], boot["batch_ids"]["RA-RCHK"]

            # Requisition picked across the whole batch.
            st, p = h.request("POST", "/requisitions", {
                "request_no": "RCHK-1", "shop_name": "门店复核",
                "required_weight_g": 500,
                "accepted_batch_ids": [pb_id],
                "request_id": "rchk-reg"}, token=admin)
            self.assertEqual(st, 200, p)
            req_id = p["data"]["id"]
            st, p = h.request("POST", f"/requisitions/{req_id}/picks", {
                "pick_no": "RCHK-PK", "request_id": "rchk-pick",
                "lines": [{"production_batch_id": pb_id,
                           "weight_g": 500}]}, token=admin)
            self.assertEqual(st, 200, p)
            pkg_id = p["data"]["package_id"]

            # A second, still-waiting request on the same batch.
            st, p = h.request("POST", "/requisitions", {
                "request_no": "RCHK-2", "shop_name": "门店候补",
                "required_weight_g": 400,
                "accepted_batch_ids": [pb_id],
                "request_id": "rchk-reg2"}, token=admin)
            self.assertEqual(st, 200, p)
            req2_id = p["data"]["id"]
            self.assertEqual(p["data"]["status"], "allocatable")

            # Open recheck by correcting the raw input source.
            st, p = h.request("POST", f"/raw-batches/{ra_id}/correct-source",
                              {"new_submitter_id": 3,
                               "reason": "复核联调"}, token=admin)
            self.assertEqual(st, 200, p)

            # The picked package is held whole and the request is held.
            st, p = h.request("GET", f"/requisitions/{req_id}", token=admin)
            self.assertEqual(st, 200, p)
            self.assertEqual(p["data"]["status"], "held")
            self.assertEqual(p["data"]["active_package"]["status"], "held")
            # The waiting request loses its allocation (bulk exited range).
            st, p = h.request("GET", f"/requisitions/{req2_id}", token=admin)
            self.assertEqual(p["data"]["status"], "waiting")
            # Shipping a held package is refused.
            st, p = h.request("POST", f"/pick-packages/{pkg_id}/ship", {
                "request_id": "rchk-ship-bad"}, token=admin)
            self.assertEqual(st, 409)

            # The held package can be returned whole; the request re-waits.
            st, p = h.request("POST", f"/pick-packages/{pkg_id}/return", {
                "request_id": "rchk-return", "reason": "暂扣期间退回"},
                token=admin)
            self.assertEqual(st, 200, p)
            self.assertEqual(p["data"]["status"], "returned")
            st, p = h.request("GET", "/pick-returns", token=admin)
            self.assertEqual(st, 200)
            self.assertTrue(any(r["pick_no"] == "RCHK-PK"
                                for r in p["data"]))
            st, p = h.request("GET", f"/requisitions/{req_id}", token=admin)
            self.assertEqual(p["data"]["status"], "waiting")

            # Resolve the recheck -> bulk restores, request allocatable again.
            st, p = h.request("GET", "/rechecks", token=admin)
            self.assertEqual(st, 200)
            recheck_id = next(r["id"] for r in p["data"]
                              if r["production_batch_id"] == pb_id
                              and r["status"] == "open")
            st, p = h.request("POST", f"/rechecks/{recheck_id}/resolve",
                              {"note": "复核结束"}, token=admin)
            self.assertEqual(st, 200, p)
            st, p = h.request("GET", f"/requisitions/{req_id}", token=admin)
            self.assertEqual(p["data"]["status"], "allocatable")

            # ---- restart: state and history survive ----
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            base2, server2, thread2 = start_server(db_path, 8102)
            h2 = HttpClient(base2)
            try:
                adm2 = h2.login("admin", "admin123")
                st, p = h2.request("GET", "/pick-returns", token=adm2)
                self.assertEqual(st, 200)
                self.assertEqual(len(p["data"]), 1)
                st, p = h2.request(
                    "GET", "/pick-packages?status=returned", token=adm2)
                self.assertEqual(len(p["data"]), 1)
                st, p = h2.request("GET", "/requisitions/suggestions",
                                   token=adm2)
                ids = set(p["data"]["allocatable_request_ids"])
                self.assertIn(req_id, ids)
                self.assertIn(req2_id, ids)
            finally:
                server2.shutdown()
                server2.server_close()
                thread2.join(timeout=5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_04_cancel_and_sale_share_invariant(self):
        h, admin = self.h, self.admin
        boot = bootstrap_formal_batch(
            h, admin, self.prod, self.revs, "RQH4",
            spec=[(1, "RA-RQH4", 600.0, 1200.0),
                  (2, "RB-RQH4", 400.0, 800.0)])
        pb_id = boot["pb_id"]
        st, p = h.request("POST", "/requisitions", {
            "request_no": "HREQ-4", "shop_name": "门店丁",
            "required_weight_g": 600, "accepted_batch_ids": [pb_id],
            "request_id": "hreq-4"}, token=admin)
        self.assertEqual(st, 200, p)
        req_id = p["data"]["id"]
        # A 500 g sale would leave only 500 g for the 600 g request -> 409.
        st, p = h.request("POST", "/consignment/sales", {
            "sale_no": "HSL-BIG", "production_batch_id": pb_id,
            "sold_weight_g": 500, "received_cents": 5000,
            "request_id": "hsl-big"}, token=admin)
        self.assertEqual(st, 409)
        # Cancel the waiting/open request; afterwards the sale is allowed.
        st, p = h.request("POST", f"/requisitions/{req_id}/cancel", {
            "request_id": "hreq-4-cancel", "reason": "门店撤单"},
            token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "canceled")
        st, p = h.request("POST", "/consignment/sales", {
            "sale_no": "HSL-OK", "production_batch_id": pb_id,
            "sold_weight_g": 500, "received_cents": 5000,
            "request_id": "hsl-ok"}, token=admin)
        self.assertEqual(st, 200, p)
        # The canceled request stays canceled and never returns.
        st, p = h.request("GET", f"/requisitions/{req_id}", token=admin)
        self.assertEqual(p["data"]["status"], "canceled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
