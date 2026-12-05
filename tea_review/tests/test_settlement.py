"""Service-layer tests for the consignment settlement feature.

Covers the allocation arithmetic (floor + largest remainder + batch-id tie
break), sale weight caps, refund caps and recomputation, request-number
idempotency, instruction capacity / whole-order rejection, partial receipts,
remainder cancellation, the headline "source correction while a payment is in
transit followed by a partial receipt" process, restart persistence and
concurrent serialized writes.
"""
from __future__ import annotations

import os
import threading
import unittest

from tea_review.app import db
from tea_review.app.services import ApiError, Service
from tea_review.app.settlement import (
    SettlementService,
    allocate_cents_by_inputs,
)
from tea_review.tests.helpers import batch, fresh_service, sub_id, uid, user


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------

def build_formal_batch(svc: Service, admin: dict, code: str,
                       spec: list[tuple[str, str, float, float]],
                       total_g: float = 1000.0,
                       round_code: str | None = None) -> dict:
    """Drive the existing review -> authorize -> produce flow so that a real
    formal production batch with production_inputs exists.

    spec entries: (submitter_code, raw_batch_code, mixed_weight_g,
                   raw_initial_weight_g).  Raw initial weight must leave
    enough stock for the later formal production draw.
    """
    for sub_code, bcode, mix_g, init_g in spec:
        svc.create_raw_batch(admin, bcode, sub_id(svc, sub_code),
                              init_g, description=f"settlement fixture {bcode}")
    rid = svc.create_round(admin, round_code or f"ROUND-{code}")["id"]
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
    prod = user(svc, "prod1")
    return svc.produce(prod, auth_id, code, total_g)


def reopen_settlement(path: str) -> tuple[Service, SettlementService]:
    conn = db.connect(path)
    return Service(conn), SettlementService(conn)


class AllocationArithmeticTests(unittest.TestCase):
    def test_floor_then_largest_remainder(self):
        # 100 cents over 600:400 weights -> exact 60/40 (scaled).
        self.assertEqual(
            allocate_cents_by_inputs(100, [(1, 600), (2, 400)]), [60, 40])
        # 1 cent over two equal 1mg inputs: one leftover cent, equal
        # fractional remainder -> smaller batch id (1) wins.
        self.assertEqual(
            allocate_cents_by_inputs(1, [(1, 1), (2, 1)]), [1, 0])
        # Three equal shares of 10 cents: floors 3 each, one leftover;
        # all remainders equal -> batch ids 10 < 11 < 12.
        self.assertEqual(
            allocate_cents_by_inputs(10, [(10, 1), (11, 1), (12, 1)]),
            [4, 3, 3])
        # Remainder ordering by actual fraction, not input order.
        # W=10: fractions for weights [3,3,4] with total 10 -> exact.
        # Construct a case where the big remainder belongs to a later id:
        # total=100, weights [1, 1, 1] -> each 33.333, leftover 1;
        # tie -> id order.
        out = allocate_cents_by_inputs(100, [(5, 1), (6, 1), (7, 1)])
        self.assertEqual(out, [34, 33, 33])
        self.assertEqual(sum(out), 100)

    def test_negative_and_empty_rejected(self):
        with self.assertRaises(ValueError):
            allocate_cents_by_inputs(-1, [(1, 1)])
        with self.assertRaises(ApiError):
            allocate_cents_by_inputs(10, [])


class SettlementFixture(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        self.st = SettlementService(self.svc.conn)
        self.admin = user(self.svc, "admin")
        self.sub1 = user(self.svc, "sub1")
        self.sub2 = user(self.svc, "sub2")
        self.sub3 = user(self.svc, "sub3")
        self.s01 = sub_id(self.svc, "S01")
        self.s02 = sub_id(self.svc, "S02")
        self.s03 = sub_id(self.svc, "S03")
        # Formal batch PB-SET: 1000 g blend of RA(600g, S01) + RB(400g,S02)
        self.pb = build_formal_batch(
            self.svc, self.admin, "PB-SET",
            [("S01", "RA", 600.0, 1200.0),
             ("S02", "RB", 400.0, 800.0)],
            total_g=1000.0)
        self.pb_id = self.pb["id"]
        self.ra_id = batch(self.svc, "RA")["id"]
        self.rb_id = batch(self.svc, "RB")["id"]


class SaleAndRefundTests(SettlementFixture):
    def test_sale_allocation_matches_actual_input_ratio(self):
        sale = self.st.register_sale(
            self.admin, sale_no="SL-1", production_batch_id=self.pb_id,
            sold_weight_g=1000, received_cents=10000, request_id="req-sale-1")
        by_batch = {l["batch_code"]: l for l in sale["allocation"]}
        self.assertEqual(by_batch["RA"]["amount_cents"], 6000)
        self.assertEqual(by_batch["RA"]["submitter_id"], self.s01)
        self.assertEqual(by_batch["RB"]["amount_cents"], 4000)
        self.assertEqual(by_batch["RB"]["submitter_id"], self.s02)
        self.assertEqual(sum(l["amount_cents"] for l in sale["allocation"]),
                         sale["net_cents"])
        self.assertEqual(sale["allocation_version"], 1)

    def test_cumulative_weight_cap_and_refund_does_not_restore(self):
        self.st.register_sale(
            self.admin, sale_no="SL-A", production_batch_id=self.pb_id,
            sold_weight_g=600, received_cents=6000, request_id="r-a")
        self.st.register_sale(
            self.admin, sale_no="SL-B", production_batch_id=self.pb_id,
            sold_weight_g=400, received_cents=4000, request_id="r-b")
        # Batch fully sold: another 1 mg is over the cap.
        with self.assertRaises(ApiError) as cm:
            self.st.register_sale(
                self.admin, sale_no="SL-C", production_batch_id=self.pb_id,
                sold_weight_g=0.001, received_cents=1, request_id="r-c")
        self.assertEqual(cm.exception.status, 409)
        # A refund on SL-A must NOT free weight: still over cap.
        self.st.register_refund(
            self.admin, refund_no="RF-1", sale_id=self._sale_id("SL-A"),
            amount_cents=6000, request_id="r-rf-1")
        with self.assertRaises(ApiError) as cm2:
            self.st.register_sale(
                self.admin, sale_no="SL-D", production_batch_id=self.pb_id,
                sold_weight_g=1, received_cents=100, request_id="r-d")
        self.assertEqual(cm2.exception.status, 409)
        # But selling within the original cap of an unsold slice is fine:
        # the cap is cumulative sold, refunds ignored. Here 1000 already sold.

    def _sale_id(self, sale_no: str) -> int:
        return self.svc._row("SELECT id FROM consignment_sales WHERE sale_no=?",
                             (sale_no,))["id"]

    def test_refund_caps_and_recomputes_allocation(self):
        sale = self.st.register_sale(
            self.admin, sale_no="SL-R", production_batch_id=self.pb_id,
            sold_weight_g=100, received_cents=10000, request_id="r-sale")
        sid = sale["id"]
        # partial refund 3000 -> net 7000 split 4200/2800
        out = self.st.register_refund(
            self.admin, refund_no="RF-P", sale_id=sid, amount_cents=3000,
            request_id="r-rf-p")
        self.assertEqual(out["sale"]["net_cents"], 7000)
        by_batch = {l["batch_code"]: l["amount_cents"]
                    for l in out["sale"]["allocation"]}
        self.assertEqual(by_batch, {"RA": 4200, "RB": 2800})
        self.assertEqual(out["sale"]["allocation_version"], 2)
        # second refund would exceed the remaining 7000 net... rule is
        # cumulative refunds <= received (10000), so 7000 more is allowed
        # (full refund); 7001 is not.
        with self.assertRaises(ApiError) as cm:
            self.st.register_refund(
                self.admin, refund_no="RF-X", sale_id=sid, amount_cents=7001,
                request_id="r-rf-x")
        self.assertEqual(cm.exception.status, 409)
        self.st.register_refund(
            self.admin, refund_no="RF-F", sale_id=sid, amount_cents=7000,
            request_id="r-rf-f")
        detail = self.st.sale_detail(self.admin, sid)
        self.assertEqual(detail["net_cents"], 0)
        self.assertTrue(all(l["amount_cents"] == 0
                            for l in detail["allocation"]))
        self.assertEqual([r["refund_no"] for r in detail["refunds"]],
                         ["RF-P", "RF-F"])
        self.assertEqual([r["reason"] for r in detail["allocation_runs"]],
                         ["sale_created", "refund", "refund"])

    def test_positive_integer_money_and_mg_precision_validation(self):
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-BAD1", production_batch_id=self.pb_id,
                sold_weight_g=10, received_cents=0, request_id="r-bad1")
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-BAD2", production_batch_id=self.pb_id,
                sold_weight_g=10, received_cents=1.5, request_id="r-bad2")
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-BAD3", production_batch_id=self.pb_id,
                sold_weight_g=0, received_cents=100, request_id="r-bad3")
        with self.assertRaises(ApiError):
            self.st.register_sale(
                self.admin, sale_no="SL-BAD4", production_batch_id=99999,
                sold_weight_g=10, received_cents=100, request_id="r-bad4")
        # 1 mg precision accepted (0.001 g)
        s = self.st.register_sale(
            self.admin, sale_no="SL-MG", production_batch_id=self.pb_id,
            sold_weight_g=0.001, received_cents=1, request_id="r-mg")
        self.assertEqual(s["sold_weight_mg"], 1)

    def test_idempotent_replay_returns_original_and_key_conflict_rejected(self):
        first = self.st.register_sale(
            self.admin, sale_no="SL-IDEM", production_batch_id=self.pb_id,
            sold_weight_g=100, received_cents=5000, request_id="REQ-IDEM-1")
        # identical resend -> same result, no duplicate row
        again = self.st.register_sale(
            self.admin, sale_no="SL-IDEM", production_batch_id=self.pb_id,
            sold_weight_g=100, received_cents=5000, request_id="REQ-IDEM-1")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(
            self.svc._row("SELECT COUNT(*) c FROM consignment_sales "
                          "WHERE sale_no='SL-IDEM'")["c"], 1)
        # same request number, different content -> 409
        with self.assertRaises(ApiError) as cm:
            self.st.register_sale(
                self.admin, sale_no="SL-IDEM2", production_batch_id=self.pb_id,
                sold_weight_g=100, received_cents=5001, request_id="REQ-IDEM-1")
        self.assertEqual(cm.exception.status, 409)
        # refund replay likewise
        rf = self.st.register_refund(
            self.admin, refund_no="RF-IDEM", sale_id=first["id"],
            amount_cents=1000, request_id="REQ-RF-1")
        rf2 = self.st.register_refund(
            self.admin, refund_no="RF-IDEM", sale_id=first["id"],
            amount_cents=1000, request_id="REQ-RF-1")
        self.assertEqual(rf2["refund"]["id"], rf["refund"]["id"])
        self.assertEqual(
            self.svc._row("SELECT COUNT(*) c FROM sale_refunds "
                          "WHERE refund_no='RF-IDEM'")["c"], 1)

    def test_submitter_cannot_write_and_reviewer_cannot_view(self):
        with self.assertRaises(ApiError) as cm:
            self.st.register_sale(
                self.sub1, sale_no="SL-X", production_batch_id=self.pb_id,
                sold_weight_g=1, received_cents=1, request_id="r-x")
        self.assertEqual(cm.exception.status, 403)
        with self.assertRaises(ApiError):
            self.st.workshop_reconciliation(self.sub1)
        rev = user(self.svc, "rev1")
        with self.assertRaises(ApiError) as cm2:
            self.st.my_settlement(rev)
        self.assertEqual(cm2.exception.status, 403)
        # sub1 sees only S01 (RA) attribution
        mine = self.st.my_settlement(self.sub1)
        self.assertEqual(mine["submitter"]["code"], "S01")
        self.assertEqual(mine["account"]["earned_cents"], 0)  # no sales yet


class InstructionReceiptTests(SettlementFixture):
    def _sale(self, no="SL-PAY", cents=10000, weight=1000):
        return self.st.register_sale(
            self.admin, sale_no=no, production_batch_id=self.pb_id,
            sold_weight_g=weight, received_cents=cents, request_id=f"r-{no}")

    def test_instruction_capacity_and_whole_order_rejection(self):
        self._sale()  # S01 earned 6000, S02 earned 4000
        # exact capacity accepted in one multi-workshop instruction
        inst = self.st.issue_instruction(
            self.admin, instruction_no="PI-1",
            items=[{"submitter_id": self.s01, "amount_cents": 6000},
                   {"submitter_id": self.s02, "amount_cents": 4000}],
            request_id="req-pi-1")
        self.assertEqual(len(inst["items"]), 2)
        acct1 = self.st.workshop_balance(self.s01)
        self.assertEqual(acct1["instruction_open_cents"], 6000)
        self.assertEqual(acct1["balance_cents"], 0)
        # any positive amount beyond quota rejects the ENTIRE order
        with self.assertRaises(ApiError) as cm:
            self.st.issue_instruction(
                self.admin, instruction_no="PI-BAD",
                items=[{"submitter_id": self.s01, "amount_cents": 1},
                       {"submitter_id": self.s02, "amount_cents": 4000}],
                request_id="req-pi-bad")
        self.assertEqual(cm.exception.status, 409)
        self.assertIsNone(
            self.svc._row("SELECT id FROM payment_instructions "
                          "WHERE instruction_no='PI-BAD'"))
        # duplicate workshop in one order rejected
        with self.assertRaises(ApiError):
            self.st.issue_instruction(
                self.admin, items=[{"submitter_id": self.s02, "amount_cents": 1},
                                   {"submitter_id": self.s02, "amount_cents": 1}],
                request_id="req-pi-dup")
        # instruction idempotency replay
        again = self.st.issue_instruction(
            self.admin, instruction_no="PI-1",
            items=[{"submitter_id": self.s01, "amount_cents": 6000},
                   {"submitter_id": self.s02, "amount_cents": 4000}],
            request_id="req-pi-1")
        self.assertEqual(again["id"], inst["id"])

    def test_partial_receipts_cannot_exceed_open_and_cancel_remainder(self):
        self._sale()
        inst = self.st.issue_instruction(
            self.admin, instruction_no="PI-R",
            items=[{"submitter_id": self.s01, "amount_cents": 5000}],
            request_id="req-pi-r")
        item = inst["items"][0]
        # first partial arrival
        r1 = self.st.register_receipt(
            self.admin, receipt_no="BR-1", item_id=item["item_id"],
            amount_cents=2000, request_id="req-br-1")
        self.assertEqual(r1["submitter_id"], self.s01)  # original payee
        self.assertEqual(r1["amount_cents"], 2000)
        detail = self.st.instruction_detail(self.admin, inst["id"])
        it = detail["items"][0]
        self.assertEqual(it["received_cents"], 2000)
        self.assertEqual(it["remaining_cents"], 3000)
        self.assertEqual(it["state"], "partial")
        # over-receipt rejected
        with self.assertRaises(ApiError) as cm:
            self.st.register_receipt(
                self.admin, receipt_no="BR-X", item_id=item["item_id"],
                amount_cents=3001, request_id="req-br-x")
        self.assertEqual(cm.exception.status, 409)
        # cancel the un-arrived remainder (3000); received untouched
        canc = self.st.cancel_item_remainder(
            self.admin, item_id=item["item_id"], request_id="req-cx-1",
            reason="确认余款不再打出")
        self.assertEqual(canc["cancellation"]["amount_cents"], 3000)
        self.assertEqual(canc["item"]["canceled_cents"], 3000)
        self.assertEqual(canc["item"]["received_cents"], 2000)
        self.assertEqual(canc["item"]["remaining_cents"], 0)
        self.assertEqual(canc["item"]["state"], "canceled")
        # nothing left to cancel
        with self.assertRaises(ApiError):
            self.st.cancel_item_remainder(
                self.admin, item_id=item["item_id"], request_id="req-cx-2")
        # no further receipt possible against canceled remainder
        with self.assertRaises(ApiError):
            self.st.register_receipt(
                self.admin, receipt_no="BR-2", item_id=item["item_id"],
                amount_cents=1, request_id="req-br-2")
        acct = self.st.workshop_balance(self.s01)
        # earned 6000 - received 2000 - open 0 = 4000 free
        self.assertEqual(acct["balance_cents"], 4000)
        self.assertEqual(acct["canceled_cents"], 3000)

    def test_receipt_always_books_to_original_payee_after_correction(self):
        """Correction moves the earning; the instruction/receipt stay on S01."""
        self._sale(no="SL-MOVE", cents=10000)
        inst = self.st.issue_instruction(
            self.admin, instruction_no="PI-MOVE",
            items=[{"submitter_id": self.s01, "amount_cents": 6000}],
            request_id="req-pi-move")
        item_id = inst["items"][0]["item_id"]
        # correct RA (S01) -> S03 while the instruction is outstanding
        self.svc.correct_source(self.admin, self.ra_id, self.s03,
                                reason="标签溯源更正")
        # receipt arrives after correction; still credited to original S01
        r = self.st.register_receipt(
            self.admin, receipt_no="BR-MOVE", item_id=item_id,
            amount_cents=2500, request_id="req-br-move")
        self.assertEqual(r["submitter_id"], self.s01)
        acct1 = self.st.workshop_balance(self.s01)
        acct3 = self.st.workshop_balance(self.s03)
        self.assertEqual(acct1["earned_cents"], 0)
        self.assertEqual(acct1["received_cents"], 2500)
        self.assertEqual(acct1["instruction_open_cents"], 3500)
        self.assertEqual(acct1["balance_cents"], -6000)
        self.assertEqual(acct3["earned_cents"], 6000)
        self.assertEqual(acct3["balance_cents"], 6000)


class HeadlineScenarioTests(SettlementFixture):
    """The required business process: source correction happens in the middle
    of payment (instruction issued, no/partial receipt), then a partial bank
    receipt arrives; everything is re-checkable after restart."""

    def test_correction_mid_payment_then_partial_receipt_and_restart(self):
        # 1) sale of the whole 1000 g formal batch for 100.00 yuan
        sale = self.st.register_sale(
            self.admin, sale_no="SL-H", production_batch_id=self.pb_id,
            sold_weight_g=1000, received_cents=10000, request_id="h-sale")
        sid = sale["id"]
        self.assertEqual(
            {l["batch_code"]: l["amount_cents"] for l in sale["allocation"]},
            {"RA": 6000, "RB": 4000})

        # 2) station issues one multi-workshop instruction to finance
        inst = self.st.issue_instruction(
            self.admin, instruction_no="PI-H",
            items=[{"submitter_id": self.s01, "amount_cents": 6000},
                   {"submitter_id": self.s02, "amount_cents": 4000}],
            request_id="h-pi", note="11月代销货款")
        item_s01 = next(i for i in inst["items"]
                        if i["submitter_id"] == self.s01)
        item_s02 = next(i for i in inst["items"]
                        if i["submitter_id"] == self.s02)

        # 3) source correction lands BETWEEN instruction and receipt:
        #    RA really belongs to 丙山 S03 now.
        corr = self.svc.correct_source(
            self.admin, self.ra_id, self.s03, reason="产地标签纠错")
        self.assertEqual(corr["new_submitter_id"], self.s03)

        # allocation transferred to S03 via a new version; old version kept
        detail = self.st.sale_detail(self.admin, sid)
        self.assertEqual(detail["allocation_version"], 2)
        current = {l["batch_code"]: l for l in detail["allocation"]}
        self.assertEqual(current["RA"]["amount_cents"], 6000)
        self.assertEqual(current["RA"]["submitter_id"], self.s03)
        self.assertEqual(current["RB"]["submitter_id"], self.s02)
        self.assertEqual(detail["allocation_runs"][0]["lines"][0]
                         ["payee_submitter_id"], self.s01)
        self.assertEqual(detail["allocation_runs"][1]["reason"],
                         "source_correction")

        # workshop reconciliation right after correction
        recon = {r["code"]: r for r in self.st.workshop_reconciliation(self.admin)}
        self.assertEqual(recon["S01"]["earned_cents"], 0)
        self.assertEqual(recon["S01"]["received_cents"], 0)
        self.assertEqual(recon["S01"]["instruction_open_cents"], 6000)
        self.assertEqual(recon["S01"]["balance_cents"], -6000)
        self.assertEqual(recon["S02"]["earned_cents"], 4000)
        self.assertEqual(recon["S02"]["instruction_open_cents"], 4000)
        self.assertEqual(recon["S02"]["balance_cents"], 0)
        self.assertEqual(recon["S03"]["earned_cents"], 6000)
        self.assertEqual(recon["S03"]["instruction_open_cents"], 0)
        self.assertEqual(recon["S03"]["balance_cents"], 6000)

        # S03 can immediately be instructed for the transferred due amount
        inst3 = self.st.issue_instruction(
            self.admin, instruction_no="PI-H-S03",
            items=[{"submitter_id": self.s03, "amount_cents": 6000}],
            request_id="h-pi-s03")
        self.assertEqual(inst3["items"][0]["amount_cents"], 6000)

        # 4) later, a partial bank receipt arrives for the ORIGINAL S01 item
        receipt = self.st.register_receipt(
            self.admin, receipt_no="BR-H-1", item_id=item_s01["item_id"],
            amount_cents=2000, request_id="h-br-1",
            note="银行回单：部分到账")
        self.assertEqual(receipt["submitter_id"], self.s01)
        self.assertEqual(receipt["item_id"], item_s01["item_id"])

        # ...and a second partial receipt for S02's item
        self.st.register_receipt(
            self.admin, receipt_no="BR-H-2", item_id=item_s02["item_id"],
            amount_cents=4000, request_id="h-br-2")

        recon = {r["code"]: r for r in self.st.workshop_reconciliation(self.admin)}
        # S01: earns nothing now; 2000 arrived against the old instruction;
        # 4000 still open -> negative balance -6000 carried forward.
        self.assertEqual(recon["S01"]["received_cents"], 2000)
        self.assertEqual(recon["S01"]["instruction_open_cents"], 4000)
        self.assertEqual(recon["S01"]["balance_cents"], -6000)
        # S02 fully settled
        self.assertEqual(recon["S02"]["received_cents"], 4000)
        self.assertEqual(recon["S02"]["instruction_open_cents"], 0)
        self.assertEqual(recon["S02"]["balance_cents"], 0)
        # S03 has its own instruction outstanding (6000) -> free balance 0
        self.assertEqual(recon["S03"]["received_cents"], 0)
        self.assertEqual(recon["S03"]["instruction_open_cents"], 6000)
        self.assertEqual(recon["S03"]["balance_cents"], 0)

        # sub1 (S01) self-service view shows the carried negative balance and
        # the original instruction + receipt history
        mine1 = self.st.my_settlement(self.sub1)
        self.assertEqual(mine1["account"]["balance_cents"], -6000)
        self.assertTrue(any(r["receipt_no"] == "BR-H-1"
                            for r in mine1["receipts"]))
        self.assertTrue(any(i["instruction_no"] == "PI-H"
                            for i in mine1["instructions"]))
        # sub3 (S03) sees the transferred sale allocation
        mine3 = self.st.my_settlement(self.sub3)
        self.assertEqual(mine3["account"]["earned_cents"], 6000)
        self.assertTrue(any(s["sale_no"] == "SL-H" for s in mine3["sales"]))

        # 5) restart: new service objects on the same database file
        svc2, st2 = reopen_settlement(self.path)
        recon2 = {r["code"]: r
                  for r in st2.workshop_reconciliation(
                      user(svc2, "admin"))}
        self.assertEqual(recon2["S01"]["balance_cents"], -6000)
        self.assertEqual(recon2["S01"]["received_cents"], 2000)
        self.assertEqual(recon2["S01"]["instruction_open_cents"], 4000)
        self.assertEqual(recon2["S03"]["earned_cents"], 6000)
        self.assertEqual(len(st2.list_instructions(user(svc2, "admin"))), 2)
        self.assertEqual(len(st2.list_receipts(user(svc2, "admin"))), 2)
        detail2 = st2.sale_detail(user(svc2, "admin"), sid)
        self.assertEqual(detail2["allocation_version"], 2)
        self.assertEqual(
            next(l for l in detail2["allocation"] if l["batch_code"] == "RA")
            ["submitter_id"], self.s03)
        svc2.conn.close()


class ConcurrencyTests(SettlementFixture):
    def _thread_admin_conn(self):
        conn = db.connect(self.path)
        adm = dict(conn.execute(
            "SELECT * FROM users WHERE username='admin'").fetchone())
        return conn, adm

    def test_concurrent_sales_cap_is_exactly_enforced(self):
        n = 20
        barrier = threading.Barrier(n)
        ok: list[int] = []
        rejected: list[int] = []
        lock = threading.Lock()

        def worker(i: int):
            conn, adm = self._thread_admin_conn()
            try:
                st = SettlementService(conn)
                barrier.wait()
                try:
                    res = st.register_sale(
                        adm, sale_no=f"CS-{i:02d}",
                        production_batch_id=self.pb_id,
                        sold_weight_g=100, received_cents=100,
                        request_id=f"REQ-CS-{i:02d}")
                    with lock:
                        ok.append(res["id"])
                except ApiError as e:
                    with lock:
                        rejected.append(e.status)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(sorted(rejected), [409] * 10)
        self.assertEqual(len(ok), 10)
        total_mg = self.svc._row(
            "SELECT COALESCE(SUM(sold_mg),0) c FROM consignment_sales "
            "WHERE production_batch_id=?", (self.pb_id,))["c"]
        self.assertEqual(total_mg, 1_000_000)

    def test_concurrent_refunds_cumulative_cap(self):
        sale = self.st.register_sale(
            self.admin, sale_no="SL-CR", production_batch_id=self.pb_id,
            sold_weight_g=100, received_cents=10000, request_id="cr-sale")
        n = 10
        barrier = threading.Barrier(n)
        ok, rejected = [], []
        lock = threading.Lock()

        def worker(i: int):
            conn, adm = self._thread_admin_conn()
            try:
                st = SettlementService(conn)
                barrier.wait()
                try:
                    st.register_refund(
                        adm, refund_no=f"CRF-{i:02d}", sale_id=sale["id"],
                        amount_cents=1500, request_id=f"REQ-CRF-{i:02d}")
                    with lock:
                        ok.append(i)
                except ApiError as e:
                    with lock:
                        rejected.append(e.status)
            finally:
                conn.close()

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        # 6 * 1500 = 9000 <= 10000; the 7th would exceed
        self.assertEqual(len(ok), 6)
        self.assertEqual(len(rejected), 4)
        refunded = self.svc._row(
            "SELECT COALESCE(SUM(amount_cents),0) c FROM sale_refunds "
            "WHERE sale_id=?", (sale["id"],))["c"]
        self.assertEqual(refunded, 9000)

    def test_concurrent_instructions_respect_workshop_quota(self):
        self.st.register_sale(
            self.admin, sale_no="SL-CI", production_batch_id=self.pb_id,
            sold_weight_g=1000, received_cents=10000, request_id="ci-sale")
        # S01 quota = 6000 cents; ten threads each ask 1000 -> 6 win.
        n = 10
        barrier = threading.Barrier(n)
        ok, rejected = [], []
        lock = threading.Lock()

        def worker(i: int):
            conn, adm = self._thread_admin_conn()
            try:
                st = SettlementService(conn)
                barrier.wait()
                try:
                    st.issue_instruction(
                        adm, instruction_no=f"CPI-{i:02d}",
                        items=[{"submitter_id": self.s01,
                                "amount_cents": 1000}],
                        request_id=f"REQ-CPI-{i:02d}")
                    with lock:
                        ok.append(i)
                except ApiError as e:
                    with lock:
                        rejected.append(e.status)
            finally:
                conn.close()

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        self.assertEqual(len(ok), 6)
        self.assertEqual(len(rejected), 4)
        open_cents = self.st.workshop_balance(self.s01)["instruction_open_cents"]
        self.assertEqual(open_cents, 6000)

    def test_concurrent_receipts_cannot_over_settle_item(self):
        self.st.register_sale(
            self.admin, sale_no="SL-CRCP", production_batch_id=self.pb_id,
            sold_weight_g=1000, received_cents=10000, request_id="crcp-sale")
        inst = self.st.issue_instruction(
            self.admin, instruction_no="PI-CRCP",
            items=[{"submitter_id": self.s01, "amount_cents": 6000}],
            request_id="crcp-pi")
        item_id = inst["items"][0]["item_id"]
        n = 10
        barrier = threading.Barrier(n)
        ok, rejected = [], []
        lock = threading.Lock()

        def worker(i: int):
            conn, adm = self._thread_admin_conn()
            try:
                st = SettlementService(conn)
                barrier.wait()
                try:
                    st.register_receipt(
                        adm, receipt_no=f"CRCP-{i:02d}", item_id=item_id,
                        amount_cents=1000, request_id=f"REQ-CRCP-{i:02d}")
                    with lock:
                        ok.append(i)
                except ApiError as e:
                    with lock:
                        rejected.append(e.status)
            finally:
                conn.close()

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=30)
        # item open is 6000; ten competing 1000-cent receipts -> 6 land
        self.assertEqual(len(ok), 6)
        self.assertEqual(sorted(rejected), [409] * 4)
        received = self.svc._row(
            "SELECT COALESCE(SUM(amount_cents),0) c FROM bank_receipts "
            "WHERE item_id=?", (item_id,))["c"]
        self.assertEqual(received, 6000)
        item = self.st.instruction_detail(self.admin, inst["id"])["items"][0]
        self.assertEqual(item["remaining_cents"], 0)
        self.assertEqual(item["state"], "settled")

    def test_concurrent_corrections_keep_allocation_consistent(self):
        sale = self.st.register_sale(
            self.admin, sale_no="SL-CC", production_batch_id=self.pb_id,
            sold_weight_g=1000, received_cents=10000, request_id="cc-sale")
        # create 10 fresh workshops as possible correction targets
        target_ids = []
        for i in range(10):
            ws = self.svc.create_submitter(
                self.admin, f"CX{i:02d}", f"更正作坊{i}")
            target_ids.append(ws["id"])
        n = 10
        barrier = threading.Barrier(n)
        errors: list[int] = []
        lock = threading.Lock()

        def worker(i: int):
            conn = db.connect(self.path)
            try:
                svc = Service(conn)
                adm = dict(conn.execute(
                    "SELECT * FROM users WHERE username='admin'").fetchone())
                barrier.wait()
                try:
                    svc.correct_source(adm, self.ra_id, target_ids[i],
                                       reason=f"并发更正 {i}")
                except ApiError as e:
                    with lock:
                        errors.append(e.status)
            finally:
                conn.close()

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        # final owner is one of the targets; current allocation payee matches
        owner = self.svc._row("SELECT submitter_id FROM raw_batches WHERE id=?",
                              (self.ra_id,))["submitter_id"]
        self.assertIn(owner, target_ids)
        detail = self.st.sale_detail(self.admin, sale["id"])
        ra_line = next(l for l in detail["allocation"]
                       if l["batch_code"] == "RA")
        self.assertEqual(ra_line["submitter_id"], owner)
        # total attributed cents across all workshops always equals net
        recon = self.st.workshop_reconciliation(self.admin)
        self.assertEqual(sum(r["earned_cents"] for r in recon), 10000)
        # one new allocation run per correction (+ the initial sale run)
        versions = self.svc._row(
            "SELECT COUNT(*) c FROM allocation_runs WHERE sale_id=?",
            (sale["id"],))["c"]
        self.assertEqual(versions, 11)


if __name__ == "__main__":
    unittest.main(verbosity=2)
