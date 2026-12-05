"""Service-layer tests for the loose-tea stocktake (散茶盘点) feature.

Covers the rules from the station specification:

* admin creates a round with a 盘点号, existing production batches and two
  distinct seeded weighers; a batch cannot join two open rounds;
* weighers take their own start/end tickets online (same person/round/batch),
  report one non-negative integer-mg reading (zero allowed, late reports OK),
  and see only their own assignment;
* candidate book quantities are the start balance plus the balance after every
  complete loose movement inside the ticket interval; the unique intersection
  of the two weighers' candidate-difference sets is the only posted diff;
* empty intersection = contradiction, several = ambiguous, negative corrected
  current loose = blocked; the whole round posts atomically (no batch changes
  on any failure); cancel releases exclusivity;
* posted adjustments move the shared loose balance used by requisition
  allocation / consignment checks (a 990 g request becomes short after a
  12 g shortage), rechecking batches are still weighed but stay out of
  allocation, rounds survive reopen and concurrent round creation serializes.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from tea_review.app import db
from tea_review.app.services import ApiError, Service
from tea_review.app.requisition import RequisitionService
from tea_review.app.stocktake import (
    ROUND_OPEN,
    StocktakeService,
    loose_book_mg,
)
from tea_review.tests.helpers import fresh_service, user
from tea_review.tests.test_requisition import build_formal_batch


class StocktakeFixture(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        self.conn = self.svc.conn
        self.st = StocktakeService(self.conn)
        self.rq = RequisitionService(self.conn)
        self.admin = user(self.svc, "admin")
        self.w1 = user(self.svc, "weigh1")
        self.w2 = user(self.svc, "weigh2")
        self.w3 = user(self.svc, "weigh3")
        self.rev = user(self.svc, "rev1")
        self.pb = build_formal_batch(
            self.svc, self.admin, "PB-ST-1",
            [("S01", "RA-ST-1", 1000.0, 2000.0)], total_g=1000.0)
        self.bid = self.pb["id"]

    # ----- helpers -------------------------------------------------------

    def build_second_batch(self, code="PB-ST-2", raw="RA-ST-2"):
        pb = build_formal_batch(
            self.svc, self.admin, code,
            [("S02", raw, 1000.0, 2000.0)], total_g=1000.0)
        return pb["id"]

    def create_round(self, no="PD-T", bids=None, wids=None, rid=None):
        return self.st.create_round(
            self.admin, stocktake_no=no,
            production_batch_ids=bids if bids is not None else [self.bid],
            weigher_ids=wids if wids is not None
            else [self.w1["id"], self.w2["id"]],
            request_id=rid or f"rd-{no}")

    def assignment(self, w: dict, bid: int | None = None,
                  round_id: int | None = None) -> dict:
        rows = self.st.my_assignments(w)
        for a in rows:
            if bid is not None and a["production_batch_id"] != bid:
                continue
            if round_id is not None and a["round_id"] != round_id:
                continue
            return a
        raise AssertionError(f"no assignment for weigher {w['username']}")

    def drive_tickets_and_reading(self, w: dict, a: dict, *,
                                  start_rid: str, end_rid: str,
                                  reading_mg: int, reading_rid: str,
                                  start_kind_seq=None):
        self.st.take_ticket(w, assignment_id=a["assignment_id"],
                            kind="start", request_id=start_rid)
        self.st.take_ticket(w, assignment_id=a["assignment_id"],
                            kind="end", request_id=end_rid)
        return self.st.report_reading(
            w, assignment_id=a["assignment_id"], weight_mg=reading_mg,
            request_id=reading_rid)

    def open_round_detail(self, rid: int) -> dict:
        return self.st.round_detail(self.admin, rid)

    def assert_api(self, fn, status: int, code: str | None = None):
        try:
            fn()
        except ApiError as e:
            self.assertEqual(e.status, status, e.message)
            if code:
                self.assertEqual(e.code, code)
            return e
        raise AssertionError(f"expected ApiError {status}, call succeeded")


# ---------------------------------------------------------------------------
# directory / role gates / creation validation
# ---------------------------------------------------------------------------

class DirectoryAndCreationTests(StocktakeFixture):
    def test_01_weighers_seeded_and_directory_admin_only(self):
        ws = self.st.list_weighers(self.admin)
        self.assertEqual({w["username"] for w in ws},
                         {"weigh1", "weigh2", "weigh3"})
        self.assertTrue(all("weigher" in w["roles"] for w in ws))
        # Weighers / reviewers cannot list the directory.
        self.assert_api(lambda: self.st.list_weighers(self.w1), 403)
        self.assert_api(lambda: self.st.list_weighers(self.rev), 403)
        # Admin can provision an extra weigher and log in with the default pw.
        created = self.st.create_weigher(
            self.admin, username="weigh4", display_name="称量员·孙秤",
            request_id="create-w4")
        self.assertEqual(created["roles"], "weigher")
        self.assertEqual(created["login_password"], "weigh123")
        login = self.svc.authenticate_password("weigh4", "weigh123")
        self.assertIn("weigher", login["roles"])
        # Idempotent replay returns the same account.
        again = self.st.create_weigher(
            self.admin, username="weigh4", display_name="称量员·孙秤",
            request_id="create-w4")
        self.assertEqual(again["id"], created["id"])
        self.assert_api(
            lambda: self.st.create_weigher(
                self.admin, username="weigh4",
                request_id="create-w4"), 409)

    def test_02_weigher_cannot_admin_rounds(self):
        self.assert_api(lambda: self.st.create_round(
            self.w1, stocktake_no="PD-X",
            production_batch_ids=[self.bid],
            weigher_ids=[self.w1["id"], self.w2["id"]],
            request_id="w1-try-admin"), 403)
        self.assert_api(lambda: self.st.list_rounds(self.w1), 403)
        self.assert_api(lambda: self.st.list_weighers(self.w2), 403)

    def test_03_create_round_validation(self):
        self.assert_api(lambda: self.st.create_round(
            self.admin, stocktake_no="PD-BAD1",
            production_batch_ids=[], weigher_ids=[self.w1["id"], self.w2["id"]],
            request_id="bad1"), 400)
        self.assert_api(lambda: self.st.create_round(
            self.admin, stocktake_no="PD-BAD2",
            production_batch_ids=[self.bid], weigher_ids=[self.w1["id"]],
            request_id="bad2"), 400)
        self.assert_api(lambda: self.st.create_round(
            self.admin, stocktake_no="PD-BAD3",
            production_batch_ids=[self.bid],
            weigher_ids=[self.w1["id"], self.w1["id"]],
            request_id="bad3"), 400)
        # The station admin account itself is not a weigher.
        self.assert_api(lambda: self.st.create_round(
            self.admin, stocktake_no="PD-BAD4",
            production_batch_ids=[self.bid],
            weigher_ids=[self.w1["id"], self.admin["id"]],
            request_id="bad4"), 400)
        self.assert_api(lambda: self.st.create_round(
            self.admin, stocktake_no="PD-BAD5",
            production_batch_ids=[999999],
            weigher_ids=[self.w1["id"], self.w2["id"]],
            request_id="bad5"), 404)
        self.create_round(no="PD-DUP", rid="dup-1")
        self.assert_api(lambda: self.create_round(no="PD-DUP", rid="dup-2"),
                        409)

    def test_04_batch_exclusivity_across_open_rounds(self):
        r1 = self.create_round(no="PD-OPEN-1", rid="open-1")
        self.assert_api(
            lambda: self.create_round(no="PD-OPEN-2", rid="open-2"), 409)
        # A different batch is fine in parallel.
        b2 = self.build_second_batch()
        r_other = self.create_round(
            no="PD-OTHER", bids=[b2], rid="other-1")
        self.assertEqual(r_other["status"], ROUND_OPEN)
        # Cancelling the first round releases the batch.
        self.st.cancel_round(self.admin, r1["id"], request_id="cancel-1",
                             reason="作废重盘")
        r3 = self.create_round(no="PD-OPEN-3", rid="open-3")
        self.assertEqual(r3["status"], ROUND_OPEN)
        # The canceled round can no longer be posted.
        self.assert_api(
            lambda: self.st.post_round(self.admin, r1["id"],
                                       request_id="post-canceled"), 409)


# ---------------------------------------------------------------------------
# tickets / readings / personal views / idempotency security
# ---------------------------------------------------------------------------

class TicketReadingTests(StocktakeFixture):
    def test_05_ownership_sequence_and_idempotency(self):
        rnd = self.create_round(no="PD-TK", rid="tk-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)

        # Another weigher cannot read or touch w1's assignment.
        self.assert_api(
            lambda: self.st.assignment_detail(self.w2, a1["assignment_id"]),
            404)
        self.assert_api(
            lambda: self.st.take_ticket(
                self.w2, assignment_id=a1["assignment_id"], kind="start",
                request_id="steal"), 404)

        # End ticket without start is refused.
        self.assert_api(
            lambda: self.st.take_ticket(
                self.w2, assignment_id=a2["assignment_id"], kind="end",
                request_id="w2-end-early"), 409)

        t1s = self.st.take_ticket(
            self.w1, assignment_id=a1["assignment_id"], kind="start",
            request_id="w1-start-1")
        self.assertTrue(t1s["ticket_no"].startswith("Q-"))
        self.assertGreater(t1s["order_seq"], 0)
        # One start ticket only; a fresh request number is a duplicate op.
        self.assert_api(
            lambda: self.st.take_ticket(
                self.w1, assignment_id=a1["assignment_id"], kind="start",
                request_id="w1-start-2"), 409)
        # Exact replay with the original request number returns the receipt.
        replay = self.st.take_ticket(
            self.w1, assignment_id=a1["assignment_id"], kind="start",
            request_id="w1-start-1")
        self.assertEqual(replay["ticket_id"], t1s["ticket_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) c FROM stocktake_tickets "
                "WHERE assignment_id=? AND kind='start'",
                (a1["assignment_id"],)).fetchone()["c"], 1)
        # Same request number with changed content (kind=end) is rejected.
        self.assert_api(
            lambda: self.st.take_ticket(
                self.w1, assignment_id=a1["assignment_id"], kind="end",
                request_id="w1-start-1"), 409)
        # Reusing w1's request number as w2 (even on w2's own assignment) is
        # treated as impersonation / number theft and rejected.
        self.assert_api(
            lambda: self.st.take_ticket(
                self.w2, assignment_id=a2["assignment_id"], kind="start",
                request_id="w1-start-1"), 409)

        # Complete w2's tickets and a zero reading (zero mg is legal).
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="start", request_id="w2-start-1")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="end", request_id="w2-end-1")
        zero = self.st.report_reading(
            self.w2, assignment_id=a2["assignment_id"], weight_mg=0,
            request_id="w2-read-zero")
        self.assertEqual(zero["weight_mg"], 0)
        self.assertEqual(zero["weight_g"], 0.0)
        # Readings are exactly once; replay returns the original.
        self.assert_api(
            lambda: self.st.report_reading(
                self.w2, assignment_id=a2["assignment_id"], weight_mg=1,
                request_id="w2-read-2"), 409)
        replay_r = self.st.report_reading(
            self.w2, assignment_id=a2["assignment_id"], weight_mg=0,
            request_id="w2-read-zero")
        self.assertEqual(replay_r["weight_mg"], 0)

    def test_06_reading_weight_validation(self):
        rnd = self.create_round(no="PD-RD", rid="rd-rd")
        a1 = self.assignment(self.w1, self.bid, rnd["id"])
        self.assert_api(lambda: self.st.report_reading(
            self.w1, assignment_id=a1["assignment_id"], weight_mg=-1,
            request_id="neg"), 400)
        self.assert_api(lambda: self.st.report_reading(
            self.w1, assignment_id=a1["assignment_id"], weight_mg=True,
            request_id="bool"), 400)
        self.assert_api(lambda: self.st.report_reading(
            self.w1, assignment_id=a1["assignment_id"], weight_g=-0.1,
            request_id="neg-g"), 400)
        self.assert_api(lambda: self.st.report_reading(
            self.w1, assignment_id=a1["assignment_id"],
            request_id="missing"), 400)
        # grams convenience field with milligram precision, zero allowed.
        out = self.st.report_reading(
            self.w1, assignment_id=a1["assignment_id"], weight_g=12.345,
            request_id="g-ok")
        self.assertEqual(out["weight_mg"], 12_345)

    def test_07_weigher_view_hides_counterpart_and_book(self):
        rnd = self.create_round(no="PD-PRIV", rid="priv-rd")
        a1 = self.assignment(self.w1, self.bid, rnd["id"])
        a2 = self.assignment(self.w2, self.bid, rnd["id"])
        self.drive_tickets_and_reading(
            self.w2, a2, start_rid="p-w2-s", end_rid="p-w2-e",
            reading_mg=688_000, reading_rid="p-w2-r")
        view = self.st.assignment_detail(self.w1, a1["assignment_id"])
        # w1 has not acted yet; the view carries no theory stock or candidates
        # and absolutely no trace of w2's 688 g reading.
        import json
        blob = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("688000", blob)
        self.assertNotIn("candidate", blob)
        self.assertNotIn("book_mg", blob)
        self.assertEqual(view["production_batch_code"], self.pb["code"])
        mine = self.st.my_assignments(self.w1)
        self.assertTrue(all(a["weigher_id"] == self.w1["id"] for a in mine))


# ---------------------------------------------------------------------------
# candidate intersection engine + whole-round posting
# ---------------------------------------------------------------------------

class CandidateEngineTests(StocktakeFixture):
    def test_08_headline_interleaved_pick_return_unique_and_downstream(self):
        req = self.rq.register_request(
            self.admin, request_no="REQ-HEAD2", shop_name="演示门店",
            required_weight_g=300, accepted_batch_ids=[self.bid],
            request_id="req-head2")
        rnd = self.create_round(no="PD-HEAD2", rid="head2-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)

        # Both start numbers are taken before the movement pair.
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="start", request_id="h2-w1-s")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="start", request_id="h2-w2-s")
        pk = self.rq.pick(
            self.admin, request_pk=req["id"],
            lines=[{"production_batch_id": self.bid, "weight_g": 300}],
            pick_no="PK-HEAD2", request_id="pick-head2")
        self.rq.return_package(
            self.admin, package_id=pk["package_id"],
            request_id="ret-head2", reason="拣走又退回")
        self.rq.cancel_request(
            self.admin, request_pk=req["id"],
            request_id="cancel-head2", reason="拣退演示单作废")
        # Both end numbers after the return.
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="end", request_id="h2-w1-e")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="end", request_id="h2-w2-e")
        # w1's scale reads 988 g (aligned with the 1000 g book); w2's 688 g
        # (aligned with the 700 g book while the package was out).
        self.st.report_reading(self.w1, assignment_id=a1["assignment_id"],
                               weight_mg=988_000, request_id="h2-w1-r")
        self.st.report_reading(self.w2, assignment_id=a2["assignment_id"],
                               weight_mg=688_000, request_id="h2-w2-r")

        view = self.st.round_detail(self.admin, rid)
        self.assertTrue(view["postable"], view["reasons"])
        b = view["batches"][0]
        self.assertEqual(b["verdict"], "unique")
        self.assertEqual(b["candidate_common_diffs_mg"], [-12_000])
        d1 = next(a for a in b["assignments"]
                  if a["weigher_id"] == self.w1["id"])
        d2 = next(a for a in b["assignments"]
                  if a["weigher_id"] == self.w2["id"])
        self.assertEqual(d1["candidate_diffs_mg"], [-12_000, 288_000])
        self.assertEqual(d2["candidate_diffs_mg"], [-312_000, -12_000])
        # Interval evidence lists the complete pick and return with deltas.
        ev_docs = [(c["entry"]["document_no"], c["entry"]["kind_label"],
                    c["entry"]["delta_mg"])
                   for av in b["assignments"]
                   for c in av["candidate_books"] if c["entry"]]
        self.assertIn(("PK-HEAD2", "拣走（拣货出库，散茶减少）", -300_000),
                      ev_docs)
        self.assertIn(("PK-HEAD2", "整包退回（回到散货，散茶增加）", 300_000),
                      ev_docs)
        # The common candidate explains each reading's matched book point.
        # w1's 988 g aligns with BOTH the start balance and the post-return
        # balance (both 1000 g); w2's 688 g aligns only with the after-pick
        # balance (700 g) -- the pick-then-return ambiguity is exactly resolved
        # by the shared -12 g difference.
        matches = b["common_matches"]["-12000"]
        by_w = {m["weigher_id"]: m for m in matches}
        w1_matches = by_w[self.w1["id"]]["matched_books"]
        self.assertEqual([m["book_mg"] for m in w1_matches],
                         [1_000_000, 1_000_000])
        self.assertEqual([m["point"] for m in w1_matches],
                         ["start_ticket", "after_entry"])
        self.assertEqual(w1_matches[1]["entry"]["kind"], "package_return")
        w2_matches = by_w[self.w2["id"]]["matched_books"]
        self.assertEqual([m["book_mg"] for m in w2_matches], [700_000])
        self.assertEqual(w2_matches[0]["point"], "after_entry")
        self.assertEqual(w2_matches[0]["entry"]["kind"], "pick")

        # A 990 g requisition is still allocatable against the 1000 g book
        # BEFORE posting; the -12 g correction must make it short afterwards.
        big = self.rq.register_request(
            self.admin, request_no="REQ-BIG-HEAD2", shop_name="大门店",
            required_weight_g=990, accepted_batch_ids=[self.bid],
            request_id="req-big-head2")
        self.assertEqual(big["status"], "allocatable")
        self.assertEqual(loose_book_mg(self.conn, self.bid), 1_000_000)

        posted = self.st.post_round(self.admin, rid, request_id="post-head2")
        pb = posted["batches"][0]
        self.assertEqual(pb["verdict"], "unique")
        self.assertEqual(pb["unique_diff_mg"], -12_000)
        receipt = posted["posting"][0]
        self.assertEqual(receipt["book_before_mg"], 1_000_000)
        self.assertEqual(receipt["book_after_mg"], 988_000)
        self.assertEqual(loose_book_mg(self.conn, self.bid), 988_000)
        self.assertEqual(
            self.rq._get("requisition_requests", big["id"])["status"],
            "waiting")
        avail = self.rq.bulk_available(apply_recheck=False)[self.bid]
        self.assertEqual(avail, 988_000)
        sug = self.rq.suggestions(self.admin)
        self.assertNotIn(big["id"], sug["allocatable_request_ids"])
        self.assertEqual(
            [x["available_mg"] for x in sug["bulk_available"]
             if x["production_batch_id"] == self.bid], [988_000])
        # A 988 g request still fits and can be picked in full.
        ok = self.rq.register_request(
            self.admin, request_no="REQ-OK-HEAD2", shop_name="准量店",
            required_weight_g=988, accepted_batch_ids=[self.bid],
            request_id="req-ok-head2")
        self.assertEqual(ok["status"], "allocatable")
        pick_ok = self.rq.pick(
            self.admin, request_pk=ok["id"],
            lines=[{"production_batch_id": self.bid, "weight_g": 988}],
            pick_no="PK-OK-HEAD2", request_id="pick-ok-head2")
        self.assertEqual(pick_ok["status"], "picked")
        self.assertEqual(
            loose_book_mg(self.conn, self.bid), 0)  # 988 corrected - 988 picked

        # The same batch can join a later round; its start book already
        # includes the posted -12 g adjustment (journal stream + adjustment).
        r2 = self.create_round(no="PD-ROUND2", rid="round2-rd")
        a1b = self.assignment(self.w1, self.bid, r2["id"])
        a2b = self.assignment(self.w2, self.bid, r2["id"])
        self.drive_tickets_and_reading(
            self.w1, a1b, start_rid="r2-w1-s", end_rid="r2-w1-e",
            reading_mg=0, reading_rid="r2-w1-r0")  # package holds 988 now...
        # NOTE: the active 988 g package means current book is 0; a zero
        # reading matches the zero book -> diff 0 for both weighers.
        self.drive_tickets_and_reading(
            self.w2, a2b, start_rid="r2-w2-s", end_rid="r2-w2-e",
            reading_mg=0, reading_rid="r2-w2-r0")
        v2 = self.st.round_detail(self.admin, r2["id"])
        self.assertTrue(v2["postable"], v2["reasons"])
        self.assertEqual(v2["batches"][0]["candidate_common_diffs_mg"], [0])
        p2 = self.st.post_round(self.admin, r2["id"], request_id="post-r2")
        self.assertEqual(p2["posting"][0]["posted_diff_mg"], 0)
        adj = self.conn.execute(
            "SELECT COALESCE(SUM(delta_mg),0) c FROM stocktake_adjustments "
            "WHERE production_batch_id=?", (self.bid,)).fetchone()["c"]
        self.assertEqual(adj, -12_000)

    def test_10_empty_common_is_contradiction_and_blocks_post(self):
        rnd = self.create_round(no="PD-CONTRA", rid="contra-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)
        # No movements between any tickets: each candidate book is 1000 g.
        self.drive_tickets_and_reading(
            self.w1, a1, start_rid="c-s1", end_rid="c-e1",
            reading_mg=990_000, reading_rid="c-r1")
        self.drive_tickets_and_reading(
            self.w2, a2, start_rid="c-s2", end_rid="c-e2",
            reading_mg=980_000, reading_rid="c-r2")
        view = self.st.round_detail(self.admin, rid)
        b = view["batches"][0]
        self.assertEqual(b["verdict"], "contradiction")
        self.assertEqual(b["candidate_common_diffs_mg"], [])
        self.assertFalse(view["postable"])
        err = self.assert_api(
            lambda: self.st.post_round(self.admin, rid,
                                       request_id="post-contra"), 409,
            "stocktake_not_postable")
        self.assertTrue(err.details["reasons"])
        # Nothing was posted and the round stays open for cancellation.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM stocktake_adjustments").fetchone()["c"], 0)
        self.assertEqual(
            self.conn.execute("SELECT status FROM stocktake_rounds WHERE id=?",
                              (rid,)).fetchone()["status"], ROUND_OPEN)
        self.st.cancel_round(self.admin, rid, request_id="cancel-contra")
        self.assertEqual(
            self.conn.execute("SELECT status FROM stocktake_rounds WHERE id=?",
                              (rid,)).fetchone()["status"], "canceled")

    def test_11_multiple_common_is_ambiguous(self):
        req = self.rq.register_request(
            self.admin, request_no="REQ-AMB", shop_name="店",
            required_weight_g=100, accepted_batch_ids=[self.bid],
            request_id="req-amb")
        rnd = self.create_round(no="PD-AMB", rid="amb-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="start", request_id="a-s1")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="start", request_id="a-s2")
        self.rq.pick(self.admin, request_pk=req["id"],
                     lines=[{"production_batch_id": self.bid, "weight_g": 100}],
                     pick_no="PK-AMB", request_id="pick-amb")
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="end", request_id="a-e1")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="end", request_id="a-e2")
        # Both read 950 g with candidate books 1000/900 -> diffs {-50,+50}
        # for BOTH weighers -> two common candidates, cannot quantify.
        self.st.report_reading(self.w1, assignment_id=a1["assignment_id"],
                               weight_mg=950_000, request_id="a-r1")
        self.st.report_reading(self.w2, assignment_id=a2["assignment_id"],
                               weight_mg=950_000, request_id="a-r2")
        b = self.st.round_detail(self.admin, rid)["batches"][0]
        self.assertEqual(b["verdict"], "ambiguous")
        self.assertEqual(b["candidate_common_diffs_mg"], [-50_000, 50_000])
        self.assert_api(
            lambda: self.st.post_round(self.admin, rid,
                                       request_id="post-amb"), 409)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM stocktake_adjustments").fetchone()["c"], 0)

    def test_12_negative_corrected_quantity_blocks_whole_post(self):
        # A: start -> pick 300 -> end (books 1000,700), reads 0.
        # B: start AFTER A's pick (book 700) -> pick 200 -> end (books 700,500),
        #    reads 0.  Intersection of diff sets is the unique d=-700, but
        #    current book is 500 (two active packages) -> corrected -200 < 0.
        req_a = self.rq.register_request(
            self.admin, request_no="REQ-NEG-A", shop_name="甲",
            required_weight_g=300, accepted_batch_ids=[self.bid],
            request_id="req-neg-a")
        req_b = self.rq.register_request(
            self.admin, request_no="REQ-NEG-B", shop_name="乙",
            required_weight_g=200, accepted_batch_ids=[self.bid],
            request_id="req-neg-b")
        rnd = self.create_round(no="PD-NEG", rid="neg-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="start", request_id="n-s1")
        self.rq.pick(self.admin, request_pk=req_a["id"],
                     lines=[{"production_batch_id": self.bid, "weight_g": 300}],
                     pick_no="PK-NEG-A", request_id="pick-neg-a")
        self.st.take_ticket(self.w1, assignment_id=a1["assignment_id"],
                            kind="end", request_id="n-e1")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="start", request_id="n-s2")
        self.rq.pick(self.admin, request_pk=req_b["id"],
                     lines=[{"production_batch_id": self.bid, "weight_g": 200}],
                     pick_no="PK-NEG-B", request_id="pick-neg-b")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="end", request_id="n-e2")
        self.st.report_reading(self.w1, assignment_id=a1["assignment_id"],
                               weight_mg=0, request_id="n-r1")
        self.st.report_reading(self.w2, assignment_id=a2["assignment_id"],
                               weight_mg=0, request_id="n-r2")
        view = self.st.round_detail(self.admin, rid)
        b = view["batches"][0]
        self.assertEqual(b["candidate_common_diffs_mg"], [-700_000])
        self.assertEqual(b["verdict"], "negative")
        self.assertLess(b["corrected_current_mg"], 0)
        err = self.assert_api(
            lambda: self.st.post_round(self.admin, rid,
                                       request_id="post-neg"), 409,
            "stocktake_not_postable")
        self.assertTrue(any("为负" in r for r in err.details["reasons"]))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM stocktake_adjustments").fetchone()["c"], 0)

    def test_13_multi_batch_round_is_atomic(self):
        b2 = self.build_second_batch(code="PB-ST-M2", raw="RA-ST-M2")
        rnd = self.create_round(no="PD-MULTI", bids=[self.bid, b2],
                                rid="multi-rd")
        rid = rnd["id"]
        # Batch 1: clean zero-difference complete round.
        for w, tag in ((self.w1, "m1"), (self.w2, "m2")):
            a = self.assignment(w, self.bid, rid)
            self.drive_tickets_and_reading(
                w, a, start_rid=f"{tag}-b1-s", end_rid=f"{tag}-b1-e",
                reading_mg=1_000_000, reading_rid=f"{tag}-b1-r")
        # Batch 2: contradictory readings.
        for w, tag, rd in ((self.w1, "m3", 900_000),
                            (self.w2, "m4", 800_000)):
            a = self.assignment(w, b2, rid)
            self.drive_tickets_and_reading(
                w, a, start_rid=f"{tag}-b2-s", end_rid=f"{tag}-b2-e",
                reading_mg=rd, reading_rid=f"{tag}-b2-r")
        view = self.st.round_detail(self.admin, rid)
        self.assertFalse(view["postable"])
        verdicts = {b["production_batch_id"]: b["verdict"]
                    for b in view["batches"]}
        self.assertEqual(verdicts[self.bid], "unique")
        self.assertEqual(verdicts[b2], "contradiction")
        self.assert_api(
            lambda: self.st.post_round(self.admin, rid,
                                       request_id="post-multi"), 409)
        # Neither batch got an adjustment.
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) c FROM stocktake_adjustments").fetchone()["c"], 0)
        self.assertEqual(loose_book_mg(self.conn, self.bid), 1_000_000)
        self.assertEqual(loose_book_mg(self.conn, b2), 1_000_000)

    def test_14_recheck_batch_is_counted_but_not_allocatable(self):
        raw_id = self.conn.execute(
            "SELECT batch_id FROM production_inputs "
            "WHERE production_batch_id=?", (self.bid,)).fetchone()["batch_id"]
        self.svc.correct_source(self.admin, raw_id, 3,
                                reason="盘点与复核联动测试")
        pb_row = self.conn.execute(
            "SELECT status FROM production_batches WHERE id=?",
            (self.bid,)).fetchone()
        self.assertEqual(pb_row["status"], "in_recheck")
        rnd = self.create_round(no="PD-RECHK", rid="rechk-rd")
        rid = rnd["id"]
        for w, tag in ((self.w1, "rc1"), (self.w2, "rc2")):
            a = self.assignment(w, self.bid, rid)
            self.drive_tickets_and_reading(
                w, a, start_rid=f"{tag}-s", end_rid=f"{tag}-e",
                reading_mg=1_000_000, reading_rid=f"{tag}-r")
        view = self.st.round_detail(self.admin, rid)
        self.assertTrue(view["postable"], view["reasons"])
        self.assertEqual(view["batches"][0]["verdict"], "unique")
        self.st.post_round(self.admin, rid, request_id="post-rechk")
        # The rechecking loose tea was counted and adjusted...
        self.assertEqual(loose_book_mg(self.conn, self.bid), 1_000_000)
        # ...but it still leaves the requisition allocation range.
        self.assertEqual(self.rq.bulk_available(apply_recheck=True)[self.bid],
                         0)
        self.assertEqual(
            self.rq.bulk_available(apply_recheck=False)[self.bid], 1_000_000)


# ---------------------------------------------------------------------------
# restart persistence + concurrency
# ---------------------------------------------------------------------------

class PersistenceConcurrencyTests(StocktakeFixture):
    def test_15_reopen_allows_late_report_and_original_review(self):
        rnd = self.create_round(no="PD-RESTART", rid="restart-rd")
        rid = rnd["id"]
        a1 = self.assignment(self.w1, self.bid, rid)
        a2 = self.assignment(self.w2, self.bid, rid)
        self.drive_tickets_and_reading(
            self.w1, a1, start_rid="rs-w1-s", end_rid="rs-w1-e",
            reading_mg=1_000_000, reading_rid="rs-w1-r")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="start", request_id="rs-w2-s")
        self.st.take_ticket(self.w2, assignment_id=a2["assignment_id"],
                            kind="end", request_id="rs-w2-e")
        # Post fails while w2 has not reported.
        self.assert_api(
            lambda: self.st.post_round(self.admin, rid,
                                       request_id="rs-post-early"), 409)
        # Simulate process restart: close the connection and reopen the DB.
        self.conn.close()
        conn2 = db.connect(self.path)
        try:
            svc2 = Service(conn2)
            st2 = StocktakeService(conn2)
            admin2 = dict(conn2.execute(
                "SELECT * FROM users WHERE username='admin'").fetchone())
            w2b = dict(conn2.execute(
                "SELECT * FROM users WHERE username='weigh2'").fetchone())
            a2b = next(a for a in st2.my_assignments(w2b)
                        if a["round_id"] == rid and a["production_batch_id"]
                        == self.bid)
            # Late supplement report after restart.
            rep = st2.report_reading(
                w2b, assignment_id=a2b["assignment_id"],
                weight_mg=1_000_000, request_id="rs-w2-r-late")
            self.assertEqual(rep["weight_mg"], 1_000_000)
            posted = st2.post_round(admin2, rid, request_id="rs-post")
            self.assertEqual(posted["status"], "posted")
            self.assertEqual(posted["posting"][0]["posted_diff_mg"], 0)
            frozen = st2.round_detail(admin2, rid)
            self.assertEqual(frozen["status"], "posted")
            readings = sorted(a["reading_mg"] for a in frozen["batches"][0]
                             ["assignments"])
            self.assertEqual(readings, [1_000_000, 1_000_000])
            self.assertTrue(
                all(a["start_ticket"] and a["end_ticket"]
                    for a in frozen["batches"][0]["assignments"]))
        finally:
            conn2.close()

    def test_16_concurrent_round_creation_for_same_batch_serializes(self):
        # Eight threads with their OWN connections race to open a round for
        # the same batch; exactly one may succeed.
        results = []
        lock = threading.Lock()

        def one(i: int):
            conn = db.connect(self.path)
            try:
                st = StocktakeService(conn)
                admin = dict(conn.execute(
                    "SELECT * FROM users WHERE username='admin'").fetchone())
                w1 = conn.execute(
                    "SELECT id FROM users WHERE username='weigh1'").fetchone()["id"]
                w2 = conn.execute(
                    "SELECT id FROM users WHERE username='weigh2'").fetchone()["id"]
                try:
                    r = st.create_round(
                        admin, stocktake_no=f"PD-RACE-{i:02d}",
                        production_batch_ids=[self.bid],
                        weigher_ids=[w1, w2],
                        request_id=f"race-rid-{i:02d}")
                    with lock:
                        results.append(("ok", r["id"]))
                except ApiError as e:
                    with lock:
                        results.append((e.status, e.code))
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(one, range(8)))
        oks = [r for r in results if r[0] == "ok"]
        self.assertEqual(len(oks), 1, results)
        open_rounds = self.conn.execute(
            """SELECT COUNT(*) c FROM stocktake_rounds sr
               JOIN stocktake_round_batches srb ON srb.round_id=sr.id
               WHERE srb.production_batch_id=? AND sr.status='open'""",
            (self.bid,)).fetchone()["c"]
        self.assertEqual(open_rounds, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
