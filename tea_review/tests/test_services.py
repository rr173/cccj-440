"""Service-layer tests covering every domain rule in the specification."""
from __future__ import annotations

import unittest

from tea_review.app import db
from tea_review.app.services import ApiError, allocate_largest_remainder, median_int
from tea_review.tests.helpers import batch, fresh_service, sub_id, uid, user


def reopen(path):
    conn = db.connect(path)
    from tea_review.app.services import Service
    return Service(conn)


class ArithmeticTests(unittest.TestCase):
    def test_largest_remainder_sums_exactly(self):
        for total, parts in [(100, [1, 1, 1]), (10, [3, 3, 3]),
                             (7, [1, 2, 4]), (1000, [333, 333, 334]),
                             (1, [5, 5])]:
            out = allocate_largest_remainder(total, parts)
            self.assertEqual(sum(out), total)
            self.assertTrue(all(x >= 0 for x in out))

    def test_median_even_average(self):
        self.assertEqual(median_int([3, 1, 2, 4]), 2.5)
        self.assertEqual(median_int([5, 1, 3]), 3)


class MaterialAccountingTests(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        s = self.svc
        admin = user(s, "admin")
        self.admin = admin
        s.create_raw_batch(admin, "T1", sub_id(s, "S01"), 1000)
        s.create_raw_batch(admin, "T2", sub_id(s, "S02"), 500)
        self.round = s.create_round(admin, "R1")
        self.rid = self.round["id"]

    def test_mix_portion_recover_ledger_balances(self):
        s, admin = self.svc, self.admin
        sample = s.mix_sample(admin, self.rid, [
            {"batch_id": batch(s, "T1")["id"], "weight_g": 300},
            {"batch_id": batch(s, "T2")["id"], "weight_g": 200},
        ], drinkable_note="85度水，3分钟")
        sid = sample["id"]
        # raw accounts were debited
        self.assertEqual(batch(s, "T1")["available_mg"], 700_000)
        self.assertEqual(batch(s, "T2")["available_mg"], 300_000)
        ledger = s.ledger(admin, batch_id=batch(s, "T1")["id"])
        self.assertEqual([e["entry_type"] for e in ledger],
                         ["intake", "mix_out"])
        self.assertEqual(ledger[-1]["destination"], "试样 B001 混合领用")

        # proportional portion 1/2: sample 500g -> 250g portion
        p = s.portion_sample(admin, sid, 1, 2, purpose="评审用")
        self.assertEqual(p["remaining_weight_g"], 250.0)
        # portioning must not change raw batch accounts
        self.assertEqual(batch(s, "T1")["available_mg"], 700_000)
        refs = [e for e in s.ledger(admin) if e["entry_type"] == "portion_ref"]
        self.assertEqual(len(refs), 2)
        self.assertTrue(all(e["amount_g"] == 0 for e in refs))

        # recover 100 g of the 250 g leftover by the same ratio 3:2
        r = s.recover_sample(admin, sid, 100, note="试后回收")
        self.assertEqual(r["remaining_weight_g"], 150.0)
        self.assertEqual(batch(s, "T1")["available_mg"], 760_000)
        self.assertEqual(batch(s, "T2")["available_mg"], 340_000)
        rec = [e for e in s.ledger(admin) if e["entry_type"] == "recover"]
        self.assertEqual(sum(e["amount_g"] for e in rec), 100.0)
        self.assertTrue(all(e["destination"].startswith("回收到原批")
                            for e in rec))

    def test_cannot_overdraw(self):
        s, admin = self.svc, self.admin
        with self.assertRaises(ApiError) as cm:
            s.mix_sample(admin, self.rid,
                         [{"batch_id": batch(s, "T2")["id"],
                           "weight_g": 999}])
        self.assertEqual(cm.exception.status, 409)

    def test_sealed_round_blocks_material_ops(self):
        s, admin = self.svc, self.admin
        sample = s.mix_sample(admin, self.rid,
                              [{"batch_id": batch(s, "T1")["id"],
                                "weight_g": 10}])
        self._add_four_groups_and_scores(sample["id"])
        s.seal_round(admin, self.rid)
        with self.assertRaises(ApiError):
            s.portion_sample(admin, sample["id"], 1, 2)
        with self.assertRaises(ApiError):
            s.recover_sample(admin, sample["id"], 1)

    def _add_four_groups_and_scores(self, sid):
        s, admin = self.svc, self.admin
        for i in range(1, 5):
            g = s.add_group(admin, self.rid, f"G{i}")
            s.add_group_member(admin, g["id"], uid(s, f"rev{i}"))
        # fifth reviewer cannot join a second group in the same round
        g1 = s._row("SELECT id FROM review_groups WHERE name='G1'")
        with self.assertRaises(ApiError):
            s.add_group_member(admin, g1["id"], uid(s, "rev2"))
        for i, sc in enumerate([80, 70, 90, 60], start=1):
            s.submit_score(user(s, f"rev{i}"), sid, sc)


class BlindReviewAndRankingTests(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        s = self.svc
        self.admin = user(s, "admin")
        s.create_raw_batch(self.admin, "T1", sub_id(s, "S01"), 1000)
        s.create_raw_batch(self.admin, "T2", sub_id(s, "S02"), 1000)
        self.rid = s.create_round(self.admin, "R1")["id"]
        self.s1 = s.mix_sample(self.admin, self.rid,
                               [{"batch_id": batch(s, "T1")["id"],
                                 "weight_g": 100}])
        self.s2 = s.mix_sample(self.admin, self.rid, [
            {"batch_id": batch(s, "T1")["id"], "weight_g": 50},
            {"batch_id": batch(s, "T2")["id"], "weight_g": 50}])
        for i in range(1, 5):
            g = s.add_group(self.admin, self.rid, f"G{i}")
            s.add_group_member(self.admin, g["id"], uid(s, f"rev{i}"))

    def test_reviewer_blind_view_hides_sources(self):
        s = self.svc
        bv = s.blind_view(user(s, "rev1"), self.rid)
        item = bv["samples"][0]
        self.assertEqual(set(item.keys()),
                         {"sample_id", "blind_code", "blind_order",
                          "drinkable_note", "already_scored",
                          "has_conflict"})
        self.assertNotIn("components", item)
        # reviewers cannot read production list or ledger submitter detail
        with self.assertRaises(ApiError):
            s.production_list(user(s, "rev1"))

    def test_one_score_per_person_duplicate_rejected(self):
        s = self.svc
        s.submit_score(user(s, "rev1"), self.s1["id"], 80)
        with self.assertRaises(ApiError):
            s.submit_score(user(s, "rev1"), self.s1["id"], 81)

    def test_earliest_legal_group_score_and_median_ranking(self):
        s, admin = self.svc, self.admin
        # s1 scores: 80, 90, (withdrawn 50), 70, backfill 88
        s.submit_score(user(s, "rev1"), self.s1["id"], 80)
        s.submit_score(user(s, "rev2"), self.s1["id"], 90)
        s.submit_score(user(s, "rev3"), self.s1["id"], 50)
        s.submit_score(user(s, "rev4"), self.s1["id"], 70)
        # s2 gets the same median (84.0) via its legal groups, so the tie
        # must be resolved by blind order
        s.submit_score(user(s, "rev1"), self.s2["id"], 80)
        s.submit_score(user(s, "rev2"), self.s2["id"], 88)
        s.submit_score(user(s, "rev4"), self.s2["id"], 80)

        # withdraw rev3 (mid-round exit), then backfill with rev5
        gm3 = s._row(
            "SELECT gm.id FROM group_members gm JOIN review_groups g "
            "ON g.id=gm.group_id WHERE g.round_id=? AND gm.user_id=?",
            (self.rid, uid(s, "rev3")))["id"]
        s.withdraw_member(admin, gm3)
        g3 = s._row("SELECT id FROM review_groups WHERE name='G3'")["id"]
        s.add_group_member(admin, g3, uid(s, "rev5"), backfill=True)
        # rev5 may now score; rev3's 50 stays in the scores table
        s.submit_score(user(s, "rev5"), self.s1["id"], 88)
        s.submit_score(user(s, "rev5"), self.s2["id"], 88)
        with self.assertRaises(ApiError):
            # rev3 cannot score after withdrawal
            s.submit_score(user(s, "rev3"), self.s2["id"], 60)

        s.seal_round(admin, self.rid)
        detail = s.round_detail(admin, self.rid)
        ranking = {r["sample_id"]: r for r in detail["ranking"]}
        r1 = ranking[self.s1["id"]]
        # G3 legal score is rev5's 88 (rev3's 50 retained but unused)
        used = sorted(e["score"] for e in r1["used_scores"])
        self.assertEqual(used, [70, 80, 88, 90])
        self.assertEqual(r1["median"], 84.0)   # even count: average of mids
        self.assertEqual(r1["qualified_group_count"], 4)
        # s2 legal scores are [80, 80, 88, 88] -> median 84.0 as well
        r2 = ranking[self.s2["id"]]
        self.assertEqual(r2["median"], 84.0)
        # tie on median -> blind order decides: s1 before s2
        self.assertEqual(r1["rank_position"], 1)
        self.assertEqual(r2["rank_position"], 2)

        # ranking snapshot is immutable: add a score after sealing -> impossible
        with self.assertRaises(ApiError):
            s.submit_score(user(s, "rev5"), self.s2["id"], 99)

    def test_conflict_excludes_score_but_keeps_it_on_record(self):
        s, admin = self.svc, self.admin
        # rev1 conflicts with T2, which is in s2 only
        s.declare_conflict(admin, uid(s, "rev1"), batch(s, "T2")["id"],
                           self.rid)
        # the conflicted opinion is still accepted and retained...
        retained = s.submit_score(user(s, "rev1"), self.s2["id"], 95)
        self.assertTrue(retained["conflicted"])
        self.assertIn("warning", retained)
        # ...and it physically stays in the scores table
        self.assertIsNotNone(s._row(
            "SELECT 1 FROM scores WHERE sample_id=? AND user_id=?",
            (self.s2["id"], uid(s, "rev1"))))
        # s1 contains only T1, so rev1 may still score it, unflagged
        clean = s.submit_score(user(s, "rev1"), self.s1["id"], 77)
        self.assertFalse(clean["conflicted"])
        for i in range(2, 5):
            s.submit_score(user(s, f"rev{i}"), self.s1["id"], 70 + i)
            s.submit_score(user(s, f"rev{i}"), self.s2["id"], 60 + i)
        s.seal_round(admin, self.rid)
        detail = s.round_detail(admin, self.rid)
        r2 = next(r for r in detail["ranking"]
                  if r["sample_id"] == self.s2["id"])
        # only 3 groups qualify for s2 (rev1 excluded); threshold still met
        self.assertEqual(r2["qualified_group_count"], 3)
        self.assertNotIn(uid(s, "rev1"),
                         [e["user_id"] for e in r2["used_scores"]])
        # but the retained 95 is still present in the raw scores table
        raw = s._row(
            "SELECT score FROM scores WHERE sample_id=? AND user_id=?",
            (self.s2["id"], uid(s, "rev1")))
        self.assertEqual(raw["score"], 95)

    def test_less_than_three_groups_has_no_result(self):
        s, admin = self.svc, self.admin
        s.submit_score(user(s, "rev1"), self.s1["id"], 80)
        s.submit_score(user(s, "rev2"), self.s1["id"], 81)
        s.seal_round(admin, self.rid)
        detail = s.round_detail(admin, self.rid)
        r1 = next(r for r in detail["ranking"]
                  if r["sample_id"] == self.s1["id"])
        self.assertFalse(r1["qualified"])
        self.assertIsNone(r1["rank_position"])
        # cannot authorize before unblinding, cannot unblind twice
        with self.assertRaises(ApiError):
            s.authorize_round(admin, self.rid)
        s.unblind_round(admin, self.rid)
        with self.assertRaises(ApiError):
            s.unblind_round(admin, self.rid)


class AuthorizationCorrectionRecheckTests(unittest.TestCase):
    def setUp(self):
        self.svc, self.path = fresh_service()
        s = self.svc
        self.admin = user(s, "admin")
        self.prod = user(s, "prod1")
        s.create_raw_batch(self.admin, "T1", sub_id(s, "S01"), 1000)
        s.create_raw_batch(self.admin, "T2", sub_id(s, "S02"), 1000)
        self.rid = s.create_round(self.admin, "R1")["id"]
        self.s1 = s.mix_sample(self.admin, self.rid, [
            {"batch_id": batch(s, "T1")["id"], "weight_g": 300},
            {"batch_id": batch(s, "T2")["id"], "weight_g": 100}])
        self.s2 = s.mix_sample(self.admin, self.rid,
                               [{"batch_id": batch(s, "T2")["id"],
                                 "weight_g": 100}])
        for i in range(1, 4):
            g = s.add_group(self.admin, self.rid, f"G{i}")
            s.add_group_member(self.admin, g["id"], uid(s, f"rev{i}"))
        for i in range(1, 4):
            s.submit_score(user(s, f"rev{i}"), self.s1["id"], 80 + i)
            s.submit_score(user(s, f"rev{i}"), self.s2["id"], 60 + i)
        s.seal_round(self.admin, self.rid)
        s.unblind_round(self.admin, self.rid)
        s.authorize_round(self.admin, self.rid)

    def test_authorization_freeze_and_production(self):
        s = self.svc
        plist = s.production_list(self.admin)
        active = [a for a in plist if a["status"] == "active"]
        # only qualified samples (both here); s1 ranks first
        self.assertEqual(active[0]["blind_code"], "B001")
        self.assertEqual(active[0]["fixed_rank_position"], 1)
        self.assertIn("available_weights_g_at_authorization", active[0])
        auth_id = active[0]["authorization_id"]
        pb = s.produce(self.prod, auth_id, "P-2026-001", 400)
        # 400 g split 3:1 -> 300/100
        weights = {i["batch_code"]: i["weight_g"]
                   for i in pb["inputs"]}
        self.assertEqual(weights, {"T1": 300.0, "T2": 100.0})
        # submitter snapshot ledger rows exist
        ledger = s.ledger(self.admin)
        outs = [e for e in ledger if e["entry_type"] == "production_out"]
        self.assertEqual(len(outs), 2)
        self.assertTrue(all(e["destination"].startswith("正式生产批")
                            for e in outs))

    def test_correction_before_production_withdraws_and_requires_rereview(self):
        s, admin = self.svc, self.admin
        t1 = batch(s, "T1")["id"]
        corr = s.correct_source(admin, t1, sub_id(s, "S03"),
                                reason="标签贴错")
        # raw batch submitter changed; weight untouched
        self.assertEqual(batch(s, "T1")["submitter_id"], sub_id(s, "S03"))
        # s1 authorization withdrawn (not yet produced)
        auth = s._row(
            "SELECT * FROM authorizations WHERE sample_id=?", (self.s1["id"],))
        self.assertEqual(auth["status"], "withdrawn")
        self.assertIn("补评", auth["withdraw_reason"])
        # production cannot start on a withdrawn authorization
        with self.assertRaises(ApiError):
            s.produce(self.prod, auth["id"], "P-X", 10)
        # supplementary round exists with placeholder samples carrying new blind
        sup = s._row(
            "SELECT * FROM review_rounds WHERE source_correction_id=?",
            (corr["id"],))
        self.assertEqual(sup["kind"], "supplementary")
        sup_samples = s._all(
            "SELECT * FROM samples WHERE round_id=? ORDER BY blind_order",
            (sup["id"],))
        self.assertTrue(all(smp["is_placeholder"] for smp in sup_samples))
        # old ranking snapshot still shows the original ranking unchanged
        old = s.round_detail(admin, self.rid)["ranking"]
        self.assertEqual(old[0]["rank_position"], 1)
        self.assertEqual(old[0]["sources"][0]["submitter_name"], "甲山作坊")

    def test_correction_after_production_keeps_facts_and_opens_recheck(self):
        s, admin = self.svc, self.admin
        auth_id = s._row(
            "SELECT id FROM authorizations WHERE sample_id=?",
            (self.s1["id"],))["id"]
        pb = s.produce(self.prod, auth_id, "P-2026-002", 200)
        s.correct_source(admin, batch(s, "T1")["id"], sub_id(s, "S03"),
                         reason="溯源纠错")
        # authorization stays active; production facts retained
        auth = s._row("SELECT * FROM authorizations WHERE id=?", (auth_id,))
        self.assertEqual(auth["status"], "active")
        self.assertEqual(
            s._row("SELECT status FROM production_batches WHERE id=?",
                   (pb["id"],))["status"], "in_recheck")
        rechecks = s.recheck_list(admin)
        self.assertEqual(len(rechecks), 1)
        self.assertEqual(rechecks[0]["production_code"], "P-2026-002")
        # ledger production rows still carry the submitter snapshot taken
        # at posting time (T1->S01, T2->S02); the correction does not rewrite
        # historical postings
        outs = [e for e in s.ledger(admin)
                if e["entry_type"] == "production_out"
                and e["production_batch_id"] == pb["id"]]
        self.assertEqual(len(outs), 2)
        expected = {batch(s, "T1")["id"]: sub_id(s, "S01"),
                    batch(s, "T2")["id"]: sub_id(s, "S02")}
        self.assertEqual({e["batch_id"]: e["submitter_id"] for e in outs},
                         expected)
        # resolving the only recheck returns the batch to normal
        s.resolve_recheck(admin, rechecks[0]["id"], note="复核合格")
        self.assertEqual(
            s._row("SELECT status FROM production_batches WHERE id=?",
                   (pb["id"],))["status"], "normal")


class PersistenceTests(unittest.TestCase):
    def test_views_survive_restart(self):
        svc, path = fresh_service()
        admin = user(svc, "admin")
        svc.create_raw_batch(admin, "T1", sub_id(svc, "S01"), 500)
        rid = svc.create_round(admin, "R1")["id"]
        smp = svc.mix_sample(admin, rid,
                             [{"batch_id": batch(svc, "T1")["id"],
                               "weight_g": 120}])
        for i in range(1, 4):
            g = svc.add_group(admin, rid, f"G{i}")
            svc.add_group_member(admin, g["id"], uid(svc, f"rev{i}"))
            svc.submit_score(user(svc, f"rev{i}"), smp["id"], 70 + i)
        svc.seal_round(admin, rid)
        svc.unblind_round(admin, rid)
        svc.authorize_round(admin, rid)
        svc.correct_source(admin, batch(svc, "T1")["id"],
                           sub_id(svc, "S02"), reason="restart test")

        # simulate process restart: brand new connection to the same file
        svc2 = reopen(path)
        a2 = user(svc2, "admin")
        # reviewer blind view still readable
        bv = svc2.blind_view(user(svc2, "rev1"), rid)
        self.assertEqual(bv["samples"][0]["blind_code"], "B001")
        # production list with withdrawn authorization still readable
        plist = svc2.production_list(a2)
        self.assertEqual(plist[0]["status"], "withdrawn")
        # recheck list readable (empty here as nothing was produced)
        self.assertEqual(svc2.recheck_list(a2), [])
        # supplementary round restored
        sup = svc2._all("SELECT * FROM review_rounds WHERE kind='supplementary'")
        self.assertEqual(len(sup), 1)
        # submitter ledger still readable by the submitter themselves
        sub_ledger = svc2.ledger(user(svc2, "sub1"))
        self.assertTrue(all(e["submitter_id"] ==
                            user(svc2, "sub1")["submitter_id"]
                            for e in sub_ledger))
        with self.assertRaises(ApiError):
            svc2.ledger(user(svc2, "sub1"),
                        submitter_id=sub_id(svc2, "S02"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
