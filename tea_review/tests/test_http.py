"""End-to-end HTTP tests against a real server, including a restart."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from tea_review.app.server import build_server


class HttpClient:
    def __init__(self, base: str):
        self.base = base
        self.tokens: dict[str, str] = {}

    def request(self, method: str, path: str, body=None, token=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def login(self, username: str, password: str) -> str:
        status, payload = self.request(
            "POST", "/auth/login",
            {"username": username, "password": password})
        assert status == 200, payload
        token = payload["data"]["token"]
        self.tokens[username] = token
        return token


class HttpEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="tea_http_")
        cls.db_path = os.path.join(cls.tmpdir, "e2e.db")
        cls.base, cls.server, cls.thread = cls._start(cls.db_path, 8091)
        cls.http = HttpClient(cls.base)
        # log everyone in
        cls.admin = cls.http.login("admin", "admin123")
        cls.rev = [cls.http.login(f"rev{i}", "review123") for i in range(1, 6)]
        cls.prod = cls.http.login("prod1", "prod123")
        cls.sub1 = cls.http.login("sub1", "sub123")

    @classmethod
    def _start(cls, db_path, port):
        server = build_server("127.0.0.1", port, db_path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        time.sleep(0.1)
        return f"http://127.0.0.1:{port}/api/v1", server, thread

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_01_auth_required_and_role_gates(self):
        h = self.http
        status, _ = h.request("GET", "/raw-batches")
        self.assertEqual(status, 401)
        # reviewer cannot touch admin/production endpoints
        status, payload = h.request("POST", "/rounds",
                                    {"code": "X"}, token=self.rev[0])
        self.assertEqual(status, 403)
        status, payload = h.request("GET", "/production/list",
                                    token=self.rev[0])
        self.assertEqual(status, 403)
        status, payload = h.request("POST", "/auth/login",
                                    {"username": "admin", "password": "wrong"})
        self.assertEqual(status, 401)

    def test_02_full_workflow(self):
        h, admin, prod = self.http, self.admin, self.prod
        # raw tea
        _, p = h.request("POST", "/raw-batches", {
            "code": "RA", "submitter_id": 1, "initial_weight_g": 1000,
            "description": "春茶"}, token=admin)
        self.assertEqual(p["data"]["available_weight_g"], 1000.0)
        _, p = h.request("POST", "/raw-batches", {
            "code": "RB", "submitter_id": 2, "initial_weight_g": 800},
            token=admin)
        rb_id = p["data"]["id"]

        _, p = h.request("POST", "/rounds", {"code": "ROUND-1"}, token=admin)
        rid = p["data"]["id"]

        # blind samples with recipe: s1 only RA, s2 mixes RA+RB, so a
        # reviewer conflicted on RB can still score s1 but never s2
        _, p = h.request("POST", f"/rounds/{rid}/samples/mix", {
            "recipe": [{"batch_id": 1, "weight_g": 400}],
            "drinkable_note": "水温85度"}, token=admin)
        s1 = p["data"]["id"]
        _, p = h.request("POST", f"/rounds/{rid}/samples/mix", {
            "recipe": [{"batch_id": 1, "weight_g": 100},
                       {"batch_id": 2, "weight_g": 200}],
            "drinkable_note": "水温90度"}, token=admin)
        s2 = p["data"]["id"]

        # portion 1/2 then recover part of the leftover
        status, p = h.request("POST", f"/samples/{s1}/portions",
                              {"ratio_num": 1, "ratio_den": 2,
                               "purpose": "评审杯"}, token=admin)
        self.assertEqual(status, 200)
        self.assertEqual(p["data"]["remaining_weight_g"], 200.0)
        status, p = h.request("POST", f"/samples/{s1}/recover",
                              {"weight_g": 80, "note": "余茶回收"},
                              token=admin)
        self.assertEqual(status, 200)
        self.assertEqual(p["data"]["remaining_weight_g"], 120.0)
        # raw batch 1: 1000 - 400 (s1) - 100 (s2) + 80 recovered = 580 g
        _, p = h.request("GET", "/raw-batches", token=admin)
        ra = next(b for b in p["data"] if b["code"] == "RA")
        self.assertEqual(ra["available_weight_g"], 580.0)

        # independent groups
        for i in range(4):
            h.request("POST", f"/rounds/{rid}/groups",
                      {"name": f"PANEL-{i+1}"}, token=admin)
        _, p = h.request("GET", f"/rounds/{rid}/groups", token=admin)
        group_ids = [g["group_id"] for g in p["data"]]
        # seeded users: admin=1, rev1..rev5 = 2..6
        for i, gid in enumerate(group_ids):
            h.request("POST", f"/groups/{gid}/members",
                      {"user_id": i + 2}, token=admin)  # rev1..rev4

        # reviewer blind view contains no source information
        status, p = h.request("GET", f"/rounds/{rid}/blind-view",
                              token=self.rev[0])
        self.assertEqual(status, 200)
        item = p["data"]["samples"][0]
        self.assertNotIn("components", item)
        self.assertIn("blind_code", item)
        self.assertIn("drinkable_note", item)

        # conflict: rev1 has an interest in raw batch RB (id 2)
        status, p = h.request("POST", f"/rounds/{rid}/conflicts",
                              {"user_id": 2, "batch_id": rb_id}, token=admin)
        self.assertEqual(status, 200)
        # the conflicted opinion on s2 is retained but flagged unusable
        status, p = h.request("POST", f"/samples/{s2}/scores",
                              {"score": 99}, token=self.rev[0])
        self.assertEqual(status, 200)
        self.assertTrue(p["data"]["conflicted"])
        self.assertIn("warning", p["data"])
        # rev1 can score s1 (only RA) and is not flagged
        status, p = h.request("POST", f"/samples/{s1}/scores",
                              {"score": 82}, token=self.rev[0])
        self.assertEqual(status, 200)
        self.assertFalse(p["data"]["conflicted"])
        # duplicate score rejected
        status, _ = h.request("POST", f"/samples/{s1}/scores",
                              {"score": 83}, token=self.rev[0])
        self.assertEqual(status, 409)

        scores_s1 = [82, 75, 90, 88]
        scores_s2 = [70, 72, 74]  # only 3 panels (rev1 conflicted)
        for i, sc in enumerate(scores_s1):
            if i == 0:
                continue
            h.request("POST", f"/samples/{s1}/scores", {"score": sc},
                      token=self.rev[i])
        for i, sc in enumerate(scores_s2, start=1):
            h.request("POST", f"/samples/{s2}/scores", {"score": sc},
                      token=self.rev[i])

        # seal: ranking fixed; s2 has exactly 3 groups -> still qualified
        status, p = h.request("POST", f"/rounds/{rid}/seal", token=admin)
        self.assertEqual(status, 200)
        status, p = h.request("GET", f"/rounds/{rid}", token=admin)
        ranking = {r["sample_id"]: r for r in p["data"]["ranking"]}
        self.assertEqual(ranking[s1]["median"], 85.0)  # median of 75,82,88,90
        self.assertEqual(ranking[s2]["qualified_group_count"], 3)
        # sealed round rejects new scores
        status, _ = h.request("POST", f"/samples/{s2}/scores",
                              {"score": 50}, token=self.rev[3])
        self.assertEqual(status, 409)

        # unblind + authorize: sources and stock frozen
        h.request("POST", f"/rounds/{rid}/unblind", token=admin)
        h.request("POST", f"/rounds/{rid}/authorize", token=admin)
        status, p = h.request("GET", "/production/list", token=prod)
        self.assertEqual(status, 200)
        active = [a for a in p["data"] if a["status"] == "active"]
        self.assertEqual(active[0]["fixed_rank_position"], 1)
        self.assertIn("available_weights_g_at_authorization", active[0])
        auth_id = active[0]["authorization_id"]

        # production draws from the single source of the top-ranked sample
        status, p = h.request("POST",
                              f"/authorizations/{auth_id}/produce",
                              {"code": "PB-001", "total_weight_g": 400},
                              token=prod)
        self.assertEqual(status, 200)
        weights = {i["batch_code"]: i["weight_g"]
                   for i in p["data"]["inputs"]}
        self.assertEqual(weights, {"RA": 400.0})

        # submitter can read only their own ledger
        status, p = h.request("GET", "/ledger", token=self.sub1)
        self.assertEqual(status, 200)
        self.assertTrue(all(e["submitter_id"] == 1 for e in p["data"]))
        status, _ = h.request("GET", "/ledger?submitter_id=2",
                              token=self.sub1)
        self.assertEqual(status, 403)

        # source correction after production -> recheck, facts retained
        status, p = h.request("POST", "/raw-batches/1/correct-source",
                              {"new_submitter_id": 3,
                               "reason": "标签溯源纠错"}, token=admin)
        self.assertEqual(status, 200)
        status, p = h.request("GET", "/rechecks", token=admin)
        self.assertEqual(len(p["data"]), 1)
        self.assertEqual(p["data"][0]["production_code"], "PB-001")
        # old ranking never changes
        status, p = h.request("GET", f"/rounds/{rid}", token=admin)
        first = p["data"]["ranking"][0]
        src_ra = next(s for s in first["sources"] if s["batch_code"] == "RA")
        self.assertEqual(src_ra["submitter_name"], "甲山作坊")
        # supplementary round created for re-review under new relationship
        status, p = h.request("GET", "/rounds", token=admin)
        kinds = {r["kind"]: r["status"] for r in p["data"]}
        self.assertIn("supplementary", kinds)

    def test_03_restart_preserves_role_views(self):
        # simulate a process restart: new server, same database file
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        base, server, thread = self._start(self.db_path, 8092)
        self.__class__.server = server
        self.__class__.thread = thread
        self.http.base = base

        h = self.http
        # tokens are persistent (stored in DB)
        status, p = h.request("GET", "/me", token=self.admin)
        self.assertEqual(status, 200)
        # reviewer blind view still available after restart
        status, p = h.request("GET", "/rounds", token=self.rev[0])
        self.assertEqual(status, 200)
        initial = next(r for r in p["data"] if r["kind"] == "initial")
        rid = initial["id"]
        status, p = h.request("GET", f"/rounds/{rid}/blind-view",
                              token=self.rev[0])
        self.assertEqual(status, 200)
        self.assertEqual(p["data"]["round_status"], "authorized")
        # production list restored
        status, p = h.request("GET", "/production/list", token=self.prod)
        self.assertEqual(status, 200)
        self.assertTrue(any(a["status"] == "active" for a in p["data"]))
        # recheck list restored
        status, p = h.request("GET", "/rechecks", token=self.admin)
        self.assertEqual(len(p["data"]), 1)
        # submitter ledger restored
        status, p = h.request("GET", "/ledger", token=self.sub1)
        self.assertTrue(len(p["data"]) > 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
