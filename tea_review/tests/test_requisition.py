"""Service-layer tests for the shop tasting requisition (领用) feature.

Covers:
* greedy registration-order priority with simultaneous max-flow feasibility
  and the headline "earlier order switches batch so a later order survives";
* full-weight picking with alternative compositions, pick validation and the
  rule that other currently allocatable requests must remain satisfiable;
* whole-package returns (original queue position restored), single shipping;
* cancellation of still-waiting requests;
* product recheck opening: bulk leaves the allocation range, picked packages
  are held whole, held packages can be returned, resolution releases them;
* shared finished-goods weight with consignment sales (one deduction from
  pick to ship, sales may not starve allocatable requisitions);
* request-number idempotency, restart persistence and concurrent writes.
"""
from __future__ import annotations

import threading
import unittest

from tea_review.app import db
from tea_review.app.services import ApiError, Service
from tea_review.app.settlement import SettlementService
from tea_review.app.requisition import (
    RequisitionService,
    max_flow_suggestion,
)
from tea_review.tests.helpers import fresh_service, sub_id, uid, user


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def build_formal_batch(svc: Service, admin: dict, code: str,
                       spec: list[tuple[str, str, float, float]],
                       total_g: float = 1000.0) -> dict:
    """Drive review -> seal -> unblind -> authorize -> produce to create a
    real formal production batch."""
    for sub_code, bcode, mix_g, init_g in spec:
        svc.create_raw_batch(admin, bcode, sub_id(svc, sub_code),
                             init_g, description=f"requisition fixture {bcode}")
    rid = svc.create_round(admin, f"ROUND-{code}")["id"]
    recipe = [{
        "batch_id": svc._row("SELECT id FROM raw_batches WHERE code=?",
                             (bcode,))["id"],
        "weight_g": mix_g,
    } for _, bcode, mix_g, _ in spec]
    sample = svc.mix_sample(admin, rid, recipe, drinkable_note="85℃")
    sid = sample["id"]
    for i in range(1, 5):
        g = svc.add_group(admin, rid, f"G-{code}-{i}")
        svc.add_group_member(admin, g["id"], uid(svc, f"rev{i}"))
    for i, score in enumerate([80, 82, 85, 90], start=1):
        svc.submit_score(user(svc, f"rev{i}"), sid, score)
    svc.seal_round(admin, rid)
    svc.unblind_round(admin, rid)
    svc.authorize_round(admin, rid)
    auth_id = svc._row("SELECT id FROM authorizations WHERE sample_id=?",
                       (sid,))["id"]
    return svc.produce(user(svc, "prod1"), auth_id, code, total_g)


def reopen(path: str) -> tuple[Service, RequisitionService]:
    conn = db.connect(path)
    return Service(conn), RequisitionService(conn)


class RequisitionFixture(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        self.rq = RequisitionService(self.svc.conn)
        self.st = SettlementService(self.svc.conn)
        self.admin = user(self.svc, "admin")
        # Two independent 1000 g formal production batches.
        self.p1 = build_formal_batch(
            self.svc, self.admin, "PB-RQ-1",
            [("S01", "RA1", 600.0, 1200.0), ("S02", "RB1", 400.0, 800.0)])
        self.p2 = build_formal_batch(
            self.svc, self.admin, "PB-RQ-2",
            [("S01", "RA2", 600.0, 1200.0), ("S02", "RB2", 400.0, 800.0)])
        self.p1_id, self.p2_id = self.p1["id"], self.p2["id"]

    def register(self, no, shop, weight_g, batches, **kw):
        return self.rq.register_request(
            self.admin, request_no=no, shop_name=shop,
            required_weight_g=weight_g, accepted_batch_ids=list(batches),
            request_id=kw.get("request_id"), note=kw.get("note", ""))

    def status_of(self, request_pk: int) -> str:
        return self.rq._get("requisition_requests", request_pk)["status"]


# ---------------------------------------------------------------------------
# max-flow engine unit tests
# ---------------------------------------------------------------------------

class MaxFlowTests(unittest.TestCase):
    def test_feasible_and_infeasible(self):
        reqs = [
            {"id": 1, "required_mg": 800, "accepted": [1, 2]},
            {"id": 2, "required_mg": 800, "accepted": [1]},
        ]
        sug = max_flow_suggestion(reqs, {1: 1000, 2: 1000})
        self.assertIsNotNone(sug)
        self.assertEqual(sum(sug[1].values()), 800)
        self.assertEqual(sum(sug[2].values()), 800)
        # request 2 can only use batch 1, so it is protected in full and the
        # earlier request 1 must free enough of batch 1 (use <= 200 of it)
        self.assertEqual(sug[2], {1: 800})
        self.assertLessEqual(sug[1].get(1, 0), 200)
        self.assertEqual(sug[1].get(1, 0) + sug[1].get(2, 0), 800)
        # impossible: two 800 requests both pinned to one 1000 batch
        reqs2 = [
            {"id": 1, "required_mg": 800, "accepted": [1]},
            {"id": 2, "required_mg": 800, "accepted": [1]},
        ]
        self.assertIsNone(max_flow_suggestion(reqs2, {1: 1000, 2: 1000}))

    def test_multi_batch_split_and_determinism(self):
        reqs = [{"id": 7, "required_mg": 1000, "accepted": [1, 2]}]
        sug = max_flow_suggestion(reqs, {1: 300, 2: 900})
        self.assertEqual(sug[7], {1: 300, 2: 700})
        # repeated calls yield the same deterministic suggestion
        self.assertEqual(
            max_flow_suggestion(reqs, {1: 300, 2: 900}), sug)

    def test_recheck_batch_absent_from_avail(self):
        reqs = [{"id": 1, "required_mg": 500, "accepted": [1, 2]}]
        # batch 1 in recheck -> only batch 2 usable
        self.assertEqual(
            max_flow_suggestion(reqs, {1: 0, 2: 600}), {1: {2: 500}})
        self.assertIsNone(max_flow_suggestion(reqs, {1: 0, 2: 400}))

    def test_empty_requests(self):
        self.assertEqual(max_flow_suggestion([], {1: 10}), {})


# ---------------------------------------------------------------------------
# allocation behaviour
# ---------------------------------------------------------------------------

class AllocationTests(RequisitionFixture):
    def test_01_greedy_priority_early_order_switches_batch(self):
        # R1 accepts both batches, R2 only P1, R3 only P2; each needs 800 g.
        r1 = self.register("REQ-1", "门店甲", 800, [self.p1_id, self.p2_id])
        self.assertEqual(r1["status"], "allocatable")
        r2 = self.register("REQ-2", "门店乙", 800, [self.p1_id])
        self.assertEqual(r2["status"], "allocatable")
        # The suggestion protects the later P1-only R2: it gets all 800 g of
        # P1, while the earlier R1 is re-assigned (allowed to switch batches)
        # and keeps within P2's headroom, so both are simultaneously filled.
        sug = self.rq.suggestions(self.admin)
        plan = {p["request_id"]: {
            l["production_batch_id"]: l["amount_mg"]
            for l in p["suggested_lines"]} for p in sug["plan"]}
        self.assertEqual(plan[r2["id"]], {self.p1_id: 800_000})
        r1_p1 = plan[r1["id"]].get(self.p1_id, 0)
        r1_p2 = plan[r1["id"]].get(self.p2_id, 0)
        self.assertEqual(r1_p1 + r1_p2, 800_000)
        self.assertLessEqual(r1_p1, 200_000)  # P1 headroom after serving R2
        self.assertGreaterEqual(r1_p2, 600_000)

        # R3 (P2 only) cannot fit any more: P2 would need 1600 of 1000.
        r3 = self.register("REQ-3", "门店丙", 800, [self.p2_id])
        self.assertEqual(r3["status"], "waiting")
        sug = self.rq.suggestions(self.admin)
        self.assertEqual(sorted(sug["allocatable_request_ids"]),
                         sorted([r1["id"], r2["id"]]))

    def test_02_waiting_becomes_allocatable_after_cancel_frees_stock(self):
        r1 = self.register("REQ-1", "门店甲", 800, [self.p1_id, self.p2_id])
        r2 = self.register("REQ-2", "门店乙", 800, [self.p1_id])
        r3 = self.register("REQ-3", "门店丙", 800, [self.p2_id])
        self.assertEqual(self.status_of(r3["id"]), "waiting")
        # cancel the still-waiting... r2 is allocatable; cancel r2 (open)
        self.rq.cancel_request(self.admin, request_pk=r2["id"],
                               request_id="cancel-r2")
        # now P1 is free; R1 can take P1, R3 takes P2 -> both fit
        self.assertEqual(self.status_of(r1["id"]), "allocatable")
        self.assertEqual(self.status_of(r3["id"]), "allocatable")

    def test_03_suggestion_lines_sum_to_required(self):
        r1 = self.register("REQ-1", "门店甲", 1000,
                           [self.p1_id, self.p2_id])
        sug = self.rq.suggestions(self.admin)
        lines = sug["plan"][0]["suggested_lines"]
        self.assertEqual(sum(l["amount_mg"] for l in lines), 1_000_000)
        self.assertEqual(sug["plan"][0]["request_id"], r1["id"])


class PickingTests(RequisitionFixture):
    def setUp(self):
        super().setUp()
        self.r1 = self.register("REQ-1", "门店甲", 800,
                                [self.p1_id, self.p2_id])
        self.r2 = self.register("REQ-2", "门店乙", 800, [self.p1_id])
        self.r3 = self.register("REQ-3", "门店丙", 800, [self.p2_id])

    def test_01_pick_composition_that_starves_other_order_rejected(self):
        # Suggestion puts R1 on P2; trying to pick R1 from P1 would leave
        # R2 (P1-only) short -> whole pick rejected.
        with self.assertRaises(ApiError) as cm:
            self.rq.pick(self.admin, request_pk=self.r1["id"],
                         lines=[{"production_batch_id": self.p1_id,
                                 "weight_g": 800}],
                         pick_no="PK-BAD", request_id="pick-bad")
        self.assertEqual(cm.exception.status, 409)
        # nothing was picked
        self.assertEqual(self.rq.list_packages(self.admin), [])
        self.assertEqual(self.status_of(self.r1["id"]), "allocatable")

    def test_02_pick_alternative_multi_batch_composition_ok(self):
        # A different composition than the suggestion is fine as long as it
        # is full weight, within accepted batches, and keeps R2 feasible:
        # R1 takes 200 P1 + 600 P2, leaving P1 800 for R2.
        pkg = self.rq.pick(
            self.admin, request_pk=self.r1["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 200},
                   {"production_batch_id": self.p2_id, "weight_g": 600}],
            pick_no="PK-1", request_id="pick-1")
        self.assertEqual(pkg["status"], "picked")
        self.assertEqual(sum(l["amount_mg"] for l in pkg["lines"]), 800_000)
        self.assertEqual(self.status_of(self.r1["id"]), "picked")
        # R2 remains allocatable; R3 still waiting.
        self.assertEqual(self.status_of(self.r2["id"]), "allocatable")
        self.assertEqual(self.status_of(self.r3["id"]), "waiting")
        # picked tea has left bulk: P1 free 800, P2 free 400
        avail = self.rq.bulk_available()
        self.assertEqual(avail[self.p1_id], 800_000)
        self.assertEqual(avail[self.p2_id], 400_000)

    def test_03_pick_validation_errors(self):
        # not full weight
        with self.assertRaises(ApiError):
            self.rq.pick(self.admin, request_pk=self.r1["id"],
                         lines=[{"production_batch_id": self.p2_id,
                                 "weight_g": 799}],
                         request_id="pick-short")
        # batch outside accepted range: use a raw batch id style mismatch;
        # create a third formal batch and do not accept it.
        p3 = build_formal_batch(
            self.svc, self.admin, "PB-RQ-3",
            [("S03", "RA3", 600.0, 1200.0), ("S01", "RB3", 400.0, 800.0)])
        with self.assertRaises(ApiError) as cm:
            self.rq.pick(self.admin, request_pk=self.r1["id"],
                         lines=[{"production_batch_id": p3["id"],
                                 "weight_g": 800}],
                         request_id="pick-foreign")
        self.assertEqual(cm.exception.status, 409)
        # non-positive weight
        with self.assertRaises(ApiError):
            self.rq.pick(self.admin, request_pk=self.r1["id"],
                         lines=[{"production_batch_id": self.p2_id,
                                 "weight_g": 0}],
                         request_id="pick-zero")

    def test_04_cannot_pick_waiting_request(self):
        with self.assertRaises(ApiError) as cm:
            self.rq.pick(self.admin, request_pk=self.r3["id"],
                         lines=[{"production_batch_id": self.p2_id,
                                 "weight_g": 800}],
                         request_id="pick-waiting")
        self.assertEqual(cm.exception.status, 409)


class ReturnShipCancelTests(RequisitionFixture):
    def register(self, no, shop, weight_g, batches, **kw):
        return self.rq.register_request(
            self.admin, request_no=no, shop_name=shop,
            required_weight_g=weight_g, accepted_batch_ids=list(batches),
            request_id=kw.get("request_id"), note=kw.get("note", ""))

    def setUp(self):
        super().setUp()
        self.r1 = self.register("REQ-1", "门店甲", 800,
                                [self.p1_id, self.p2_id])
        self.r2 = self.register("REQ-2", "门店乙", 800, [self.p1_id])
        self.pkg1 = self.rq.pick(
            self.admin, request_pk=self.r1["id"],
            lines=[{"production_batch_id": self.p2_id, "weight_g": 800}],
            pick_no="PK-RET", request_id="pick-ret")
        self.pkg2 = self.rq.pick(
            self.admin, request_pk=self.r2["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 800}],
            pick_no="PK-SHIP", request_id="pick-ship")

    def test_01_return_whole_package_requeues_in_original_order(self):
        ret = self.rq.return_package(
            self.admin, package_id=self.pkg1["package_id"],
            request_id="ret-1", reason="门店改期")
        self.assertEqual(ret["status"], "returned")
        self.assertEqual(self.status_of(self.r1["id"]), "allocatable")
        # original registration position kept: R1 (id smaller) still wins;
        # return history is retained
        returns = self.rq.list_returns(self.admin)
        self.assertEqual(len(returns), 1)
        self.assertEqual(returns[0]["pick_no"], "PK-RET")
        # returned tea is bulk again (P2 back to 1000)
        self.assertEqual(self.rq.bulk_available()[self.p2_id], 1_000_000)

    def test_02_ship_once_and_record_kept(self):
        ship = self.rq.ship_package(
            self.admin, package_id=self.pkg2["package_id"],
            request_id="ship-1")
        self.assertEqual(ship["pick_no"], "PK-SHIP")
        self.assertEqual(ship["shop_name"], "门店乙")
        self.assertEqual(sum(l["amount_mg"] for l in ship["lines"]), 800_000)
        self.assertEqual(self.status_of(self.r2["id"]), "shipped")
        # one shipment per requisition / package
        with self.assertRaises(ApiError):
            self.rq.ship_package(
                self.admin, package_id=self.pkg2["package_id"],
                request_id="ship-2")
        shipments = self.rq.list_shipments(self.admin)
        self.assertEqual(len(shipments), 1)
        # shipped weight stays deducted from bulk
        self.assertEqual(self.rq.bulk_available()[self.p1_id], 200_000)
        # a returned package cannot be shipped
        self.rq.return_package(self.admin,
                               package_id=self.pkg1["package_id"],
                               request_id="ret-2")
        with self.assertRaises(ApiError):
            self.rq.ship_package(
                self.admin, package_id=self.pkg1["package_id"],
                request_id="ship-3")

    def test_03_cancel_rules(self):
        # picked requisition cannot be canceled until its package returns
        with self.assertRaises(ApiError) as cm:
            self.rq.cancel_request(self.admin, request_pk=self.r1["id"],
                                   request_id="cancel-x")
        self.assertEqual(cm.exception.status, 409)
        r3 = self.register("REQ-3", "门店丙", 800, [self.p2_id])
        self.assertEqual(self.status_of(r3["id"]), "waiting")
        out = self.rq.cancel_request(self.admin, request_pk=r3["id"],
                                     request_id="cancel-3", reason="门店撤单")
        self.assertEqual(out["status"], "canceled")
        # canceled requests never come back into the suggestion set
        ids = self.rq.suggestions(self.admin)["allocatable_request_ids"]
        self.assertNotIn(r3["id"], ids)


class RecheckTests(RequisitionFixture):
    def _raw_id(self, code: str) -> int:
        return self.svc._row("SELECT id FROM raw_batches WHERE code=?",
                             (code,))["id"]

    def test_01_recheck_holds_picked_package_and_rejudges(self):
        # requisition spanning BOTH batches, picked across both
        r1 = self.register("REQ-1", "门店甲", 800,
                           [self.p1_id, self.p2_id])
        pkg = self.rq.pick(
            self.admin, request_pk=r1["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 300},
                   {"production_batch_id": self.p2_id, "weight_g": 500}],
            pick_no="PK-HOLD", request_id="pick-hold")
        # a later P1-only request that is currently allocatable
        r2 = self.register("REQ-2", "门店乙", 700, [self.p1_id])
        self.assertEqual(self.status_of(r2["id"]), "allocatable")

        # open recheck on P1 by correcting its raw input RA1
        self.svc.correct_source(
            self.admin, self._raw_id("RA1"), sub_id(self.svc, "S03"),
            reason="成品复核联调")
        # package held whole; requisition held
        held = self.rq._get("pick_packages", pkg["package_id"])
        self.assertEqual(held["status"], "held")
        self.assertEqual(self.status_of(r1["id"]), "held")
        # P1 bulk leaves the allocation range -> R2 can no longer be filled
        self.assertEqual(self.rq.bulk_available()[self.p1_id], 0)
        self.assertEqual(self.status_of(r2["id"]), "waiting")
        # cannot ship while held
        with self.assertRaises(ApiError) as cm:
            self.rq.ship_package(self.admin,
                                 package_id=pkg["package_id"],
                                 request_id="ship-held")
        self.assertEqual(cm.exception.status, 409)

        # finish recheck -> package resumes, R2 allocatable again, ship works
        item = self.svc._row(
            "SELECT * FROM recheck_items WHERE production_batch_id=? "
            "AND status='open'", (self.p1_id,))
        self.svc.resolve_recheck(self.admin, item["id"], note="复核无误")
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "picked")
        self.assertEqual(self.status_of(r1["id"]), "picked")
        self.assertEqual(self.status_of(r2["id"]), "allocatable")
        ship = self.rq.ship_package(
            self.admin, package_id=pkg["package_id"], request_id="ship-ok")
        self.assertEqual(ship["pick_no"], "PK-HOLD")

    def test_02_return_while_held_then_recheck_resolves(self):
        r1 = self.register("REQ-1", "门店甲", 500, [self.p1_id])
        pkg = self.rq.pick(
            self.admin, request_pk=r1["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 500}],
            pick_no="PK-H2", request_id="pick-h2")
        self.svc.correct_source(
            self.admin, self._raw_id("RA1"), sub_id(self.svc, "S03"),
            reason="暂扣退回联调")
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "held")
        # returning a held package is allowed
        ret = self.rq.return_package(
            self.admin, package_id=pkg["package_id"], request_id="ret-held")
        self.assertEqual(ret["status"], "returned")
        # request waits again; P1 still in recheck so it cannot be allocated
        self.assertEqual(self.status_of(r1["id"]), "waiting")
        item = self.svc._row(
            "SELECT * FROM recheck_items WHERE production_batch_id=? "
            "AND status='open'", (self.p1_id,))
        self.svc.resolve_recheck(self.admin, item["id"], note="结束")
        # returned bulk is allocatable again once recheck ends
        self.assertEqual(self.status_of(r1["id"]), "allocatable")

    def test_03_multi_batch_package_released_only_after_all_rechecks(self):
        # A package spanning both batches stays held until every touched
        # batch finishes its own recheck.
        r1 = self.register("REQ-1", "门店甲", 700,
                           [self.p1_id, self.p2_id])
        pkg = self.rq.pick(
            self.admin, request_pk=r1["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 300},
                   {"production_batch_id": self.p2_id, "weight_g": 400}],
            pick_no="PK-MULTI", request_id="pick-multi")
        self.svc.correct_source(
            self.admin, self._raw_id("RA1"), sub_id(self.svc, "S03"),
            reason="P1 复核")
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "held")
        # opening a second recheck on the other input keeps the same package
        self.svc.correct_source(
            self.admin, self._raw_id("RA2"), sub_id(self.svc, "S03"),
            reason="P2 复核")
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "held")
        rc1 = self.svc._row(
            "SELECT * FROM recheck_items WHERE production_batch_id=? "
            "AND status='open'", (self.p1_id,))
        self.svc.resolve_recheck(self.admin, rc1["id"], note="P1 结束")
        # P1 resolved but P2 still open -> package remains held
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "held")
        rc2 = self.svc._row(
            "SELECT * FROM recheck_items WHERE production_batch_id=? "
            "AND status='open'", (self.p2_id,))
        self.svc.resolve_recheck(self.admin, rc2["id"], note="P2 结束")
        # all involved batches normal -> package resumes and can ship
        self.assertEqual(
            self.rq._get("pick_packages", pkg["package_id"])["status"],
            "picked")
        ship = self.rq.ship_package(
            self.admin, package_id=pkg["package_id"], request_id="ship-multi")
        self.assertEqual(ship["pick_no"], "PK-MULTI")

    def test_04_sale_on_rechecking_batch_respects_requisition_view(self):
        # An allocatable request on P1, then P1 enters recheck (the request
        # drops to waiting).  A sale of P1 is allowed (recheck does not
        # destroy tea and no allocatable request depends on it anymore), but
        # it still cannot exceed the physical bulk weight.
        r1 = self.register("REQ-1", "门店甲", 600, [self.p1_id])
        self.assertEqual(self.status_of(r1["id"]), "allocatable")
        self.svc.correct_source(
            self.admin, self._raw_id("RA1"), sub_id(self.svc, "S03"),
            reason="P1 复核-代销联动")
        self.assertEqual(self.status_of(r1["id"]), "waiting")
        sale = self.st.register_sale(
            self.admin, sale_no="SL-RECHECK",
            production_batch_id=self.p1_id, sold_weight_g=400,
            received_cents=4000, request_id="sale-recheck")
        self.assertEqual(sale["sold_weight_mg"], 400_000)
        # physical bulk of P1 is now 600 g; one more gram over 600 fails
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-RECHECK-2",
                production_batch_id=self.p1_id, sold_weight_g=601,
                received_cents=6010, request_id="sale-recheck-2")


class SharedStockTests(RequisitionFixture):
    def test_01_sale_rejected_when_it_would_starve_requisition(self):
        r1 = self.register("REQ-1", "门店甲", 600, [self.p1_id])
        self.assertEqual(self.status_of(r1["id"]), "allocatable")
        # a 500 g sale would leave only 500 g bulk for the 600 g request
        with self.assertRaises(ApiError) as cm:
            self.st.register_sale(
                self.admin, sale_no="SL-BIG",
                production_batch_id=self.p1_id, sold_weight_g=500,
                received_cents=5000, request_id="sale-big")
        self.assertEqual(cm.exception.status, 409)
        # a 400 g sale leaves exactly 600 g -> accepted, request stays ok
        sale = self.st.register_sale(
            self.admin, sale_no="SL-OK",
            production_batch_id=self.p1_id, sold_weight_g=400,
            received_cents=4000, request_id="sale-ok")
        self.assertEqual(sale["sold_weight_mg"], 400_000)
        self.assertEqual(self.status_of(r1["id"]), "allocatable")
        # one more gram breaks it
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-ONE",
                production_batch_id=self.p1_id, sold_weight_g=1,
                received_cents=10, request_id="sale-one")

    def test_02_picked_and_shipped_weight_deducted_once(self):
        r1 = self.register("REQ-1", "门店甲", 600, [self.p1_id])
        pkg = self.rq.pick(
            self.admin, request_pk=r1["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 600}],
            pick_no="PK-DED", request_id="pick-ded")
        # sale cannot touch the picked 600 g: only 400 g bulk remains
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-TAKE",
                production_batch_id=self.p1_id, sold_weight_g=401,
                received_cents=4010, request_id="sale-take")
        self.st.register_sale(
            self.admin, sale_no="SL-400",
            production_batch_id=self.p1_id, sold_weight_g=400,
            received_cents=4000, request_id="sale-400")
        # ship: no second deduction, bulk free for P1 stays 0
        self.rq.ship_package(self.admin,
                             package_id=pkg["package_id"],
                             request_id="ship-ded")
        self.assertEqual(self.rq.bulk_available()[self.p1_id], 0)
        # history retains the actual pick lines
        shipped = self.rq.list_shipments(self.admin)[0]
        self.assertEqual(shipped["lines"][0]["amount_mg"], 600_000)


class IdempotencyRestartConcurrencyTests(RequisitionFixture):
    def _thread_services(self):
        # SQLite connections are not shareable across threads; each worker
        # opens its own connection to the same database file and serialises
        # through BEGIN IMMEDIATE + the file lock.
        conn = db.connect(self.path)
        adm = dict(conn.execute(
            "SELECT * FROM users WHERE username='admin'").fetchone())
        return conn, RequisitionService(conn), SettlementService(conn), adm

    def test_01_request_id_replay_and_content_conflict(self):
        body = dict(request_no="REQ-IDEM", shop_name="门店幂",
                    required_weight_g=100,
                    accepted_batch_ids=[self.p1_id], note="")
        r1 = self.rq.register_request(
            self.admin, request_id="rid-1",
            request_no=body["request_no"], shop_name=body["shop_name"],
            required_weight_g=body["required_weight_g"],
            accepted_batch_ids=body["accepted_batch_ids"])
        # identical replay -> first result, no duplicate
        again = self.rq.register_request(
            self.admin, request_id="rid-1",
            request_no=body["request_no"], shop_name=body["shop_name"],
            required_weight_g=body["required_weight_g"],
            accepted_batch_ids=body["accepted_batch_ids"])
        self.assertEqual(again["id"], r1["id"])
        self.assertEqual(len(self.rq.list_requests(self.admin)), 1)
        # same number, changed content -> 409
        with self.assertRaises(ApiError) as cm:
            self.rq.register_request(
                self.admin, request_id="rid-1",
                request_no="REQ-IDEM", shop_name="门店幂",
                required_weight_g=200,
                accepted_batch_ids=[self.p1_id])
        self.assertEqual(cm.exception.status, 409)

    def test_02_restart_preserves_full_state(self):
        r1 = self.register("REQ-1", "门店甲", 800,
                           [self.p1_id, self.p2_id])
        r2 = self.register("REQ-2", "门店乙", 800, [self.p1_id])
        pkg = self.rq.pick(
            self.admin, request_pk=r2["id"],
            lines=[{"production_batch_id": self.p1_id, "weight_g": 800}],
            pick_no="PK-RESTART", request_id="pick-restart")
        self.rq.ship_package(self.admin, package_id=pkg["package_id"],
                             request_id="ship-restart")
        svc2, rq2 = reopen(self.path)
        admin2 = user(svc2, "admin")
        reqs = {r["request_no"]: r for r in rq2.list_requests(admin2)}
        self.assertEqual(reqs["REQ-1"]["status"], "allocatable")
        self.assertEqual(reqs["REQ-2"]["status"], "shipped")
        # shipment history with actual lines survives
        ships = rq2.list_shipments(admin2)
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0]["pick_no"], "PK-RESTART")
        self.assertEqual(ships[0]["shop_name"], "门店乙")
        # suggestion engine still works after restart and still protects the
        # plan: R1's 800 g is covered by the two batches within their stock
        sug = rq2.suggestions(admin2)
        self.assertEqual(sug["allocatable_request_ids"], [r1["id"]])
        lines = {l["production_batch_id"]: l["amount_mg"]
                 for l in sug["plan"][0]["suggested_lines"]}
        self.assertEqual(sum(lines.values()), 800_000)
        self.assertTrue(all(w <= 1_000_000 for w in lines.values()))

    def test_03_concurrent_picks_serialized_single_winner(self):
        r1 = self.register("REQ-1", "门店甲", 100, [self.p1_id])
        n = 12
        barrier = threading.Barrier(n)
        results: list[int] = []
        lock = threading.Lock()

        def worker(i: int):
            conn, rq, _st, adm = self._thread_services()
            try:
                barrier.wait()
                try:
                    rq.pick(
                        adm, request_pk=r1["id"],
                        lines=[{"production_batch_id": self.p1_id,
                                "weight_g": 100}],
                        pick_no=f"PK-C{i}", request_id=f"rid-pick-{i}")
                    code = 200
                except ApiError as exc:
                    code = exc.status
                with lock:
                    results.append(code)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), n - 1)
        active = self.rq.list_packages(self.admin)
        self.assertEqual(len(active), 1)

    def test_04_concurrent_sale_and_pick_keep_invariant(self):
        r1 = self.register("REQ-1", "门店甲", 600, [self.p1_id])
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def do_pick():
            conn, rq, _st, adm = self._thread_services()
            try:
                barrier.wait()
                try:
                    rq.pick(
                        adm, request_pk=r1["id"],
                        lines=[{"production_batch_id": self.p1_id,
                                "weight_g": 600}],
                        pick_no="PK-RACE", request_id="rid-race-pick")
                    res = "pick-ok"
                except ApiError:
                    res = "pick-fail"
                with lock:
                    outcomes.append(res)
            finally:
                conn.close()

        def do_sale():
            conn, _rq, st, adm = self._thread_services()
            try:
                barrier.wait()
                try:
                    st.register_sale(
                        adm, sale_no="SL-RACE",
                        production_batch_id=self.p1_id, sold_weight_g=600,
                        received_cents=6000, request_id="rid-race-sale")
                    res = "sale-ok"
                except ApiError:
                    res = "sale-fail"
                with lock:
                    outcomes.append(res)
            finally:
                conn.close()

        threads = [threading.Thread(target=do_pick),
                   threading.Thread(target=do_sale)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        # Exactly one wins; whichever order is serialised, stock never goes
        # negative and the two never both consume the same 600 g.
        self.assertEqual(sorted(outcomes), ["pick-ok", "sale-fail"])
        self.assertGreaterEqual(
            self.rq.bulk_available()[self.p1_id], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
