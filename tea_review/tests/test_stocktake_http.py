"""HTTP end-to-end tests for the loose-tea stocktake (散茶盘点) API.

Runs against the REAL ThreadingHTTPServer + SQLite (same helper as the
settlement/requisition HTTP suites) and covers:

* role gates: only admin manages rounds; only seeded `weigher` accounts take
  tickets / report readings and see only their own assignment;
* the required headline process over HTTP: two weighers bracket a pick-away
  then whole-package-return with their start/end numbers, report 988 g and
  688 g, and the two candidate sets intersect in exactly one -12 g difference;
  posting corrects the batch to 988 g and turns a previously allocatable
  990 g requisition into a shortage while a 988 g request still picks;
* request-number idempotency over HTTP (replay returns the original receipt;
  changed content / reusing another person's number -> 409);
* a failed whole-round post returns structured per-batch reasons and changes
  nothing; a server restart lets w2 supplement the late reading and the round
  posts with the frozen original evidence;
* contradiction / ambiguity verdicts, cancel-releases-exclusivity and
  concurrent round creation / concurrent ticket replay serialization.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from tea_review.tests.test_settlement_http import (
    HttpClient,
    bootstrap_formal_batch,
    start_server,
)


class StocktakeHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="tea_stock_http_")
        cls.db_path = os.path.join(cls.tmpdir, "stocktake.db")
        cls.base, cls.server, cls.thread = start_server(cls.db_path, 8161)
        cls.h = HttpClient(cls.base)
        cls.admin = cls.h.login("admin", "admin123")
        cls.w1 = cls.h.login("weigh1", "weigh123")
        cls.w2 = cls.h.login("weigh2", "weigh123")
        cls.w3 = cls.h.login("weigh3", "weigh123")
        cls.revs = [cls.h.login(f"rev{i}", "review123") for i in range(1, 5)]
        cls.prod = cls.h.login("prod1", "prod123")
        cls.sub = cls.h.login("sub1", "sub123")
        boot1 = bootstrap_formal_batch(
            cls.h, cls.admin, cls.prod, cls.revs, "STH1",
            spec=[(1, "RA-STH1", 1000.0, 2000.0)])
        boot2 = bootstrap_formal_batch(
            cls.h, cls.admin, cls.prod, cls.revs, "STH2",
            spec=[(2, "RB-STH2", 1000.0, 2000.0)])
        cls.pb1, cls.pb2 = boot1["pb_id"], boot2["pb_id"]
        st, p = cls.h.request("GET", "/weighers", token=cls.admin)
        assert st == 200, p
        cls.wids = {w["username"]: w["id"] for w in p["data"]}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _my_assignment(self, token, batch_id, round_id=None):
        st, p = self.h.request("GET", "/my/stocktake-assignments",
                               token=token)
        self.assertEqual(st, 200, p)
        for a in p["data"]:
            if a["production_batch_id"] == batch_id and (
                    round_id is None or a["round_id"] == round_id):
                return a
        raise AssertionError("assignment not found")

    # ------------------------------------------------------------------
    def test_01_authentication_and_role_gates(self):
        h = self.h
        st, _ = h.request("GET", "/stocktake-rounds")
        self.assertEqual(st, 401)
        st, p = h.request("POST", "/stocktake-rounds", {
            "stocktake_no": "X", "production_batch_ids": [self.pb1],
            "weigher_ids": [self.wids["weigh1"], self.wids["weigh2"]]},
            token=self.revs[0])
        self.assertEqual(st, 403, p)
        st, _ = h.request("GET", "/stocktake-rounds", token=self.w1)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/weighers", token=self.w1)
        self.assertEqual(st, 403)
        st, _ = h.request("POST", "/weighers",
                          {"username": "x", "password": "x"}, token=self.w1)
        self.assertEqual(st, 403)
        st, _ = h.request("GET", "/my/stocktake-assignments", token=self.sub)
        self.assertEqual(st, 403)
        st, p = h.request("GET", "/my/stocktake-assignments", token=self.w1)
        self.assertEqual(st, 200, p)
        self.assertIsInstance(p["data"], list)
        # Unknown / foreign assignment is 404 (no existence leak).
        st, _ = h.request("GET", "/stocktake-assignments/999999",
                          token=self.w1)
        self.assertEqual(st, 404)
        # Admin directory lists the three seeded weighers.
        st, p = h.request("GET", "/weighers", token=self.admin)
        self.assertEqual(st, 200, p)
        names = {w["username"] for w in p["data"]}
        self.assertTrue({"weigh1", "weigh2", "weigh3"} <= names)
        # Bad round payloads are 400.
        st, p = h.request("POST", "/stocktake-rounds", {
            "stocktake_no": "PD-BAD", "production_batch_ids": [self.pb1],
            "weigher_ids": [self.wids["weigh1"]]}, token=self.admin)
        self.assertEqual(st, 400, p)

    def test_02_headline_pick_return_unique_diff_and_downstream(self):
        h, admin = self.h, self.admin

        # A 300 g requisition on PB1 is picked and whole-package returned
        # inside the two weighers' ticket intervals below; cancel it after.
        st, p = h.request("POST", "/requisitions", {
            "request_no": "STH-REQ-PK", "shop_name": "盘点演示门店",
            "required_weight_g": 300, "accepted_batch_ids": [self.pb1],
            "request_id": "sth-req-pk"}, token=admin)
        self.assertEqual(st, 200, p)
        req_pk = p["data"]["id"]

        round_body = {
            "stocktake_no": "PD-STH-HEAD",
            "note": "拣走又退回合出唯一差额",
            "production_batch_ids": [self.pb1],
            "weigher_ids": [self.wids["weigh1"], self.wids["weigh2"]],
            "request_id": "sth-round",
        }
        st, p = h.request("POST", "/stocktake-rounds", round_body,
                           token=admin)
        self.assertEqual(st, 200, p)
        rid = p["data"]["id"]
        # Exact replay returns the same round receipt.
        st, p2 = h.request("POST", "/stocktake-rounds", round_body,
                           token=admin)
        self.assertEqual(st, 200, p2)
        self.assertEqual(p2["data"]["id"], rid)
        # Same request number with changed content -> 409.
        st, p = h.request("POST", "/stocktake-rounds",
                          dict(round_body, note="changed"), token=admin)
        self.assertEqual(st, 409, p)

        a1 = self._my_assignment(self.w1, self.pb1, rid)
        a2 = self._my_assignment(self.w2, self.pb1, rid)
        # The weigher self view never carries book/candidate/counterpart data.
        self.assertNotIn("candidate_diffs_mg", json.dumps(a1))
        self.assertNotIn("book_mg", json.dumps(a1))

        # w1 start ticket via the assignment route.
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a1['assignment_id']}/tickets",
            {"kind": "start", "request_id": "sth-w1-s"}, token=self.w1)
        self.assertEqual(st, 200, p)
        t1s = p["data"]["ticket_no"]
        # Replay of the same ticket request returns the same ticket number.
        st, p_rep = h.request(
            "POST", f"/stocktake-assignments/{a1['assignment_id']}/tickets",
            {"kind": "start", "request_id": "sth-w1-s"}, token=self.w1)
        self.assertEqual(st, 200, p_rep)
        self.assertEqual(p_rep["data"]["ticket_no"], t1s)
        # w2 start via the nested round+batch route (same person/round/batch).
        st, p = h.request(
            "POST", f"/stocktake-rounds/{rid}/batches/{self.pb1}/tickets",
            {"kind": "start", "request_id": "sth-w2-s"}, token=self.w2)
        self.assertEqual(st, 200, p)

        # ---- the non-stop business events bracketed by the tickets ----
        st, p = h.request("POST", f"/requisitions/{req_pk}/picks", {
            "pick_no": "PK-STH", "request_id": "sth-pick",
            "lines": [{"production_batch_id": self.pb1, "weight_g": 300}]},
            token=admin)
        self.assertEqual(st, 200, p)
        pkg_id = p["data"]["package_id"]
        st, p = h.request("POST", f"/pick-packages/{pkg_id}/return", {
            "request_id": "sth-return", "reason": "拣走后整包退回"},
            token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "returned")
        st, p = h.request("POST", f"/requisitions/{req_pk}/cancel", {
            "request_id": "sth-req-cancel", "reason": "拣退演示单作废"},
            token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "canceled")

        # w1 end via the dedicated alias route; w2 end via the generic route.
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a1['assignment_id']}/end-ticket",
            {"request_id": "sth-w1-e"}, token=self.w1)
        self.assertEqual(st, 200, p)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a2['assignment_id']}/tickets",
            {"kind": "end", "request_id": "sth-w2-e"}, token=self.w2)
        self.assertEqual(st, 200, p)

        # Readings: w1 988 g (post-return alignment), w2 688 g (while the
        # 300 g package is out).  w2 uses the grams convenience field.
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a1['assignment_id']}/reading",
            {"weight_mg": 988_000, "request_id": "sth-w1-r"}, token=self.w1)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["weight_mg"], 988_000)
        st, p = h.request(
            "POST",
            f"/stocktake-rounds/{rid}/batches/{self.pb1}/reading",
            {"weight_g": 688.0, "request_id": "sth-w2-r"}, token=self.w2)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["weight_mg"], 688_000)

        # w1's own record must not reveal w2's reading or any theory stock.
        st, p = h.request(
            "GET", f"/stocktake-assignments/{a1['assignment_id']}",
            token=self.w1)
        self.assertEqual(st, 200, p)
        own_blob = json.dumps(p["data"], ensure_ascii=False)
        self.assertNotIn("688000", own_blob)
        self.assertNotIn("candidate", own_blob)

        # Station reviews the round materials: candidates + common + evidence.
        st, p = h.request("GET", f"/stocktake-rounds/{rid}", token=admin)
        self.assertEqual(st, 200, p)
        detail = p["data"]
        self.assertTrue(detail["postable"], detail.get("reasons"))
        self.assertEqual(detail["status"], "open")
        b = detail["batches"][0]
        self.assertEqual(b["production_batch_id"], self.pb1)
        self.assertEqual(b["verdict"], "unique")
        self.assertEqual(b["candidate_common_diffs_mg"], [-12_000])
        by_w = {a["weigher_id"]: a for a in b["assignments"]}
        self.assertEqual(by_w[self.wids["weigh1"]]["candidate_diffs_mg"],
                         [-12_000, 288_000])
        self.assertEqual(by_w[self.wids["weigh2"]]["candidate_diffs_mg"],
                         [-312_000, -12_000])
        evidence = [(c["entry"]["document_no"], c["entry"]["kind"],
                     c["entry"]["delta_mg"])
                    for av in b["assignments"]
                    for c in av["candidate_books"] if c["entry"]]
        self.assertIn(("PK-STH", "pick", -300_000), evidence)
        self.assertIn(("PK-STH", "package_return", 300_000), evidence)

        # A 990 g request is still allocatable while the book is 1000 g.
        st, p = h.request("POST", "/requisitions", {
            "request_no": "STH-REQ-BIG", "shop_name": "大门店",
            "required_weight_g": 990, "accepted_batch_ids": [self.pb1],
            "request_id": "sth-req-big"}, token=admin)
        self.assertEqual(st, 200, p)
        big_id = p["data"]["id"]
        self.assertEqual(p["data"]["status"], "allocatable")

        # Whole-round posting applies the unique -12 g correction atomically.
        st, p = h.request("POST", f"/stocktake-rounds/{rid}/post",
                          {"request_id": "sth-post"}, token=admin)
        self.assertEqual(st, 200, p)
        posted = p["data"]
        self.assertEqual(posted["status"], "posted")
        receipt = posted["posting"][0]
        self.assertEqual(receipt["posted_diff_mg"], -12_000)
        self.assertEqual(receipt["book_before_mg"], 1_000_000)
        self.assertEqual(receipt["book_after_mg"], 988_000)
        # Post replay returns the original receipt.
        st, p2 = h.request("POST", f"/stocktake-rounds/{rid}/post",
                           {"request_id": "sth-post"}, token=admin)
        self.assertEqual(st, 200, p2)
        self.assertEqual(p2["data"]["posting"][0]["adjustment_id"],
                         receipt["adjustment_id"])
        # Posting again with a new number is refused (already closed).
        st, _ = h.request("POST", f"/stocktake-rounds/{rid}/post",
                          {"request_id": "sth-post-again"}, token=admin)
        self.assertEqual(st, 409)

        # The corrected margin drives requisition allocation: the 990 g
        # request becomes waiting (缺货); a 988 g request is still picked.
        st, p = h.request("GET", f"/requisitions/{big_id}", token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "waiting")
        st, p = h.request("GET", "/requisitions/suggestions", token=admin)
        self.assertEqual(st, 200, p)
        self.assertNotIn(big_id, p["data"]["allocatable_request_ids"])
        self.assertEqual(
            [x["available_mg"] for x in p["data"]["bulk_available"]
             if x["production_batch_id"] == self.pb1], [988_000])
        st, p = h.request("POST", "/requisitions", {
            "request_no": "STH-REQ-OK", "shop_name": "准量店",
            "required_weight_g": 988, "accepted_batch_ids": [self.pb1],
            "request_id": "sth-req-ok"}, token=admin)
        self.assertEqual(st, 200, p)
        ok_id = p["data"]["id"]
        self.assertEqual(p["data"]["status"], "allocatable")
        st, p = h.request("POST", f"/requisitions/{ok_id}/picks", {
            "pick_no": "PK-STH-OK", "request_id": "sth-pick-ok",
            "lines": [{"production_batch_id": self.pb1, "weight_g": 988}]},
            token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "picked")

        # Request-number security: w2 reusing w1's ticket number is rejected;
        # w1 reusing its reading number with changed content is rejected.
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a2['assignment_id']}/tickets",
            {"kind": "start", "request_id": "sth-w1-s"}, token=self.w2)
        self.assertEqual(st, 409, p)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{a1['assignment_id']}/reading",
            {"weight_mg": 1, "request_id": "sth-w1-r"}, token=self.w1)
        self.assertEqual(st, 409, p)

        # Closed round remains fully queryable with raw readings and basis.
        st, p = h.request("GET", f"/stocktake-rounds/{rid}", token=admin)
        self.assertEqual(st, 200, p)
        frozen = p["data"]
        self.assertEqual(frozen["status"], "posted")
        raw = sorted(a["reading_mg"] for a in frozen["batches"][0]
                     ["assignments"])
        self.assertEqual(raw, [688_000, 988_000])
        self.assertEqual(frozen["batches"][0]["posted_diff_mg"], -12_000)

    def test_03_restart_then_late_report_and_post(self):
        tmpdir = tempfile.mkdtemp(prefix="tea_stock_restart_")
        db_path = os.path.join(tmpdir, "restart.db")
        base, server, thread = start_server(db_path, 8162)
        h = HttpClient(base)
        try:
            admin = h.login("admin", "admin123")
            w1 = h.login("weigh1", "weigh123")
            w2 = h.login("weigh2", "weigh123")
            revs = [h.login(f"rev{i}", "review123") for i in range(1, 5)]
            prod = h.login("prod1", "prod123")
            boot = bootstrap_formal_batch(
                h, admin, prod, revs, "STH3",
                spec=[(1, "RA-STH3", 1000.0, 2000.0)])
            pb = boot["pb_id"]
            st, p = h.request("GET", "/weighers", token=admin)
            wids = {w["username"]: w["id"] for w in p["data"]}

            st, p = h.request("POST", "/stocktake-rounds", {
                "stocktake_no": "PD-STH3-RS",
                "production_batch_ids": [pb],
                "weigher_ids": [wids["weigh1"], wids["weigh2"]],
                "request_id": "sth3-round"}, token=admin)
            self.assertEqual(st, 200, p)
            rid = p["data"]["id"]
            a1 = next(a for a in h.request(
                "GET", "/my/stocktake-assignments", token=w1)[1]["data"]
                if a["round_id"] == rid and a["production_batch_id"] == pb)
            a2 = next(a for a in h.request(
                "GET", "/my/stocktake-assignments", token=w2)[1]["data"]
                if a["round_id"] == rid and a["production_batch_id"] == pb)
            # w1 completes everything with a zero difference reading.
            for path, body in (
                    (f"/stocktake-assignments/{a1['assignment_id']}/tickets",
                     {"kind": "start", "request_id": "sth3-w1-s"}),
                    (f"/stocktake-assignments/{a1['assignment_id']}/tickets",
                     {"kind": "end", "request_id": "sth3-w1-e"}),
                    (f"/stocktake-assignments/{a1['assignment_id']}/reading",
                     {"weight_mg": 1_000_000, "request_id": "sth3-w1-r"})):
                st, p = h.request("POST", path, body, token=w1)
                self.assertEqual(st, 200, p)
            # w2 takes both numbers but has not reported yet.
            for kind, rid_suffix in (("start", "s"), ("end", "e")):
                st, p = h.request(
                    "POST",
                    f"/stocktake-assignments/{a2['assignment_id']}/tickets",
                    {"kind": kind, "request_id": f"sth3-w2-{rid_suffix}"},
                    token=w2)
                self.assertEqual(st, 200, p)
            # Post is refused with structured reasons and writes nothing.
            st, p = h.request("POST", f"/stocktake-rounds/{rid}/post",
                               {"request_id": "sth3-post-early"}, token=admin)
            self.assertEqual(st, 409, p)
            self.assertEqual(p["error"]["code"], "stocktake_not_postable")
            self.assertTrue(p["error"]["details"]["reasons"])
            st, p = h.request("GET", "/stocktake-rounds?status=open",
                               token=admin)
            self.assertTrue(any(r["id"] == rid for r in p["data"]))

            # ---- simulate process restart on the same database file ----
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

            base2, server2, thread2 = start_server(db_path, 8163)
            h2 = HttpClient(base2)
            try:
                admin2 = h2.login("admin", "admin123")
                w2b = h2.login("weigh2", "weigh123")
                st, p = h2.request("GET", "/my/stocktake-assignments",
                                   token=w2b)
                self.assertEqual(st, 200, p)
                a2b = next(a for a in p["data"]
                           if a["round_id"] == rid
                           and a["production_batch_id"] == pb)
                self.assertIsNotNone(a2b["start_ticket"])
                self.assertIsNotNone(a2b["end_ticket"])
                self.assertIsNone(a2b["reading"])
                # Late supplement report after restart.
                st, p = h2.request(
                    "POST",
                    f"/stocktake-assignments/{a2b['assignment_id']}/reading",
                    {"weight_mg": 1_000_000, "request_id": "sth3-w2-late"},
                    token=w2b)
                self.assertEqual(st, 200, p)
                st, p = h2.request("POST", f"/stocktake-rounds/{rid}/post",
                                    {"request_id": "sth3-post"},
                                    token=admin2)
                self.assertEqual(st, 200, p)
                self.assertEqual(p["data"]["status"], "posted")
                self.assertEqual(p["data"]["posting"][0]["posted_diff_mg"], 0)
                # Original stocktake is queryable after restart with basis.
                st, p = h2.request("GET", f"/stocktake-rounds/{rid}",
                                   token=admin2)
                self.assertEqual(st, 200, p)
                d = p["data"]
                self.assertEqual(d["status"], "posted")
                self.assertEqual(
                    sorted(a["reading_mg"] for a in d["batches"][0]
                           ["assignments"]),
                    [1_000_000, 1_000_000])
                self.assertTrue(
                    all(a["start_ticket"] and a["end_ticket"]
                        for a in d["batches"][0]["assignments"]))
                # The old requisition business still serves after upgrade.
                st, p = h2.request("GET", "/requisitions/suggestions",
                                   token=admin2)
                self.assertEqual(st, 200, p)
            finally:
                server2.shutdown()
                server2.server_close()
                thread2.join(timeout=5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_04_contradiction_ambiguous_cancel_and_concurrency(self):
        h, admin = self.h, self.admin
        w1, w2 = self.w1, self.w2
        pb = self.pb2
        w1id, w2id = self.wids["weigh1"], self.wids["weigh2"]

        # ---- contradiction: disjoint candidate differences ----
        st, p = h.request("POST", "/stocktake-rounds", {
            "stocktake_no": "PD-STH-CONTRA",
            "production_batch_ids": [pb],
            "weigher_ids": [w1id, w2id], "request_id": "sth-c-round"},
            token=admin)
        self.assertEqual(st, 200, p)
        cid = p["data"]["id"]
        ca1 = self._my_assignment(w1, pb, cid)
        ca2 = self._my_assignment(w2, pb, cid)
        for a, w, tag, reading in (
                (ca1, w1, "c1", 990_000), (ca2, w2, "c2", 980_000)):
            aid = a["assignment_id"]
            st, p = h.request(
                "POST", f"/stocktake-assignments/{aid}/tickets",
                {"kind": "start", "request_id": f"sth-{tag}-s"}, token=w)
            self.assertEqual(st, 200, p)
            st, p = h.request(
                "POST", f"/stocktake-assignments/{aid}/tickets",
                {"kind": "end", "request_id": f"sth-{tag}-e"}, token=w)
            self.assertEqual(st, 200, p)
            st, p = h.request(
                "POST", f"/stocktake-assignments/{aid}/reading",
                {"weight_mg": reading, "request_id": f"sth-{tag}-r"}, token=w)
            self.assertEqual(st, 200, p)
        st, p = h.request("GET", f"/stocktake-rounds/{cid}", token=admin)
        cb = p["data"]["batches"][0]
        self.assertEqual(cb["verdict"], "contradiction")
        self.assertEqual(cb["candidate_common_diffs_mg"], [])
        st, p = h.request("POST", f"/stocktake-rounds/{cid}/post",
                          {"request_id": "sth-c-post"}, token=admin)
        self.assertEqual(st, 409, p)
        self.assertEqual(p["error"]["code"], "stocktake_not_postable")
        st, p = h.request("POST", f"/stocktake-rounds/{cid}/cancel",
                          {"request_id": "sth-c-cancel",
                           "reason": "称量矛盾，作废重盘"}, token=admin)
        self.assertEqual(st, 200, p)
        self.assertEqual(p["data"]["status"], "canceled")

        # ---- ambiguous: one active 100 g pick inside both intervals and
        #      both readings equal 950 g -> two common candidates ----
        st, p = h.request("POST", "/requisitions", {
            "request_no": "STH-AMB-REQ", "shop_name": "歧义店",
            "required_weight_g": 100, "accepted_batch_ids": [pb],
            "request_id": "sth-amb-req"}, token=admin)
        self.assertEqual(st, 200, p)
        amb_req = p["data"]["id"]
        st, p = h.request("POST", "/stocktake-rounds", {
            "stocktake_no": "PD-STH-AMB",
            "production_batch_ids": [pb],
            "weigher_ids": [w1id, w2id], "request_id": "sth-a-round"},
            token=admin)
        self.assertEqual(st, 200, p)
        aid_round = p["data"]["id"]
        aa1 = self._my_assignment(w1, pb, aid_round)
        aa2 = self._my_assignment(w2, pb, aid_round)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{aa1['assignment_id']}/tickets",
            {"kind": "start", "request_id": "sth-a1-s"}, token=w1)
        self.assertEqual(st, 200, p)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{aa2['assignment_id']}/tickets",
            {"kind": "start", "request_id": "sth-a2-s"}, token=w2)
        self.assertEqual(st, 200, p)
        st, p = h.request("POST", f"/requisitions/{amb_req}/picks", {
            "pick_no": "PK-STH-AMB", "request_id": "sth-amb-pick",
            "lines": [{"production_batch_id": pb, "weight_g": 100}]},
            token=admin)
        self.assertEqual(st, 200, p)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{aa1['assignment_id']}/tickets",
            {"kind": "end", "request_id": "sth-a1-e"}, token=w1)
        self.assertEqual(st, 200, p)
        st, p = h.request(
            "POST", f"/stocktake-assignments/{aa2['assignment_id']}/tickets",
            {"kind": "end", "request_id": "sth-a2-e"}, token=w2)
        self.assertEqual(st, 200, p)
        for a, w, tag in ((aa1, w1, "a1"), (aa2, w2, "a2")):
            st, p = h.request(
                "POST", f"/stocktake-assignments/{a['assignment_id']}/reading",
                {"weight_mg": 950_000, "request_id": f"sth-{tag}-r"}, token=w)
            self.assertEqual(st, 200, p)
        st, p = h.request("GET", f"/stocktake-rounds/{aid_round}", token=admin)
        ab = p["data"]["batches"][0]
        self.assertEqual(ab["verdict"], "ambiguous")
        self.assertEqual(ab["candidate_common_diffs_mg"], [-50_000, 50_000])
        st, p = h.request("POST", f"/stocktake-rounds/{aid_round}/post",
                          {"request_id": "sth-a-post"}, token=admin)
        self.assertEqual(st, 409, p)
        st, p = h.request("POST", f"/stocktake-rounds/{aid_round}/cancel",
                          {"request_id": "sth-a-cancel"}, token=admin)
        self.assertEqual(st, 200, p)

        # ---- concurrency: 8 parallel opens for the same free batch ----
        def open_race(i):
            body = {
                "stocktake_no": f"PD-STH-RACE-{i:02d}",
                "production_batch_ids": [pb],
                "weigher_ids": [w1id, w2id],
                "request_id": f"sth-race-{i:02d}"}
            return h.request("POST", "/stocktake-rounds", body, token=admin)

        with ThreadPoolExecutor(max_workers=8) as pool:
            race = list(pool.map(open_race, range(8)))
        statuses = [s for s, _ in race]
        self.assertEqual(statuses.count(200), 1, race)
        self.assertEqual(statuses.count(409), 7, race)
        winner = next(p["data"] for s, p in race if s == 200)
        wrid = winner["id"]

        # ---- concurrent identical ticket replays all return one receipt ----
        wa = self._my_assignment(w1, pb, wrid)
        ticket_path = (f"/stocktake-assignments/"
                       f"{wa['assignment_id']}/tickets")

        def ticket_race(_):
            return h.request("POST", ticket_path,
                             {"kind": "start",
                              "request_id": "sth-conc-ticket"}, token=w1)

        with ThreadPoolExecutor(max_workers=10) as pool:
            tresults = list(pool.map(ticket_race, range(10)))
        self.assertTrue(all(s == 200 for s, _ in tresults), tresults)
        nos = {p["data"]["ticket_no"] for _, p in tresults}
        self.assertEqual(len(nos), 1)
        st, p = h.request("GET", f"/stocktake-rounds/{wrid}", token=admin)
        wb = next(b for b in p["data"]["batches"]
                  if b["production_batch_id"] == pb)
        w1_view = next(a for a in wb["assignments"]
                       if a["weigher_id"] == w1id)
        self.assertIsNotNone(w1_view["start_ticket"])
        self.assertEqual(w1_view["start_ticket"]["ticket_no"], next(iter(nos)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
