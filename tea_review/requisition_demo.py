"""Runnable end-to-end call example for the shop tasting requisition (领用).

Starts the real HTTP server on an ephemeral port with a throwaway database,
drives the existing review -> production workflow to obtain two formal
production batches, then walks through the whole requisition process:

    register (registration-order priority) -> simultaneous suggestion
    -> an earlier order switching batch to protect a later pinned order
    -> full-weight pick (alternative composition) -> ship
    -> product recheck opening holding a picked package -> return / resolve.

Every HTTP call is printed (method + path + request body) together with the
key response fields, and the script asserts the allocation invariants.

Run:
    python3 -m tea_review.requisition_demo
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request

from tea_review.app.server import build_server

BASE = ""


def call(method: str, path: str, body=None, token: str | None = None,
         *, quiet: bool = False):
    url = BASE + path
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            parsed = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        status = e.code
        parsed = json.loads(e.read().decode("utf-8"))
    if not quiet:
        print(f"\n>>> {method} {path}")
        if body is not None:
            print("    request : " + json.dumps(body, ensure_ascii=False))
        snippet = json.dumps(parsed, ensure_ascii=False, default=str)
        if len(snippet) > 1500:
            snippet = snippet[:1500] + " …"
        print(f"    {status} response: {snippet}")
    return status, parsed


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def login(username: str, password: str) -> str:
    _, p = call("POST", "/auth/login",
                {"username": username, "password": password}, quiet=True)
    return p["data"]["token"]


def bootstrap(admin: str, prod: str, revs: list[str], tag: str):
    _, pb = call("POST", "/raw-batches", {
        "code": f"RA-{tag}", "submitter_id": 1,
        "initial_weight_g": 1200, "description": tag}, token=admin)
    _, pb2 = call("POST", "/raw-batches", {
        "code": f"RB-{tag}", "submitter_id": 2,
        "initial_weight_g": 800, "description": tag}, token=admin)
    ids = [pb["data"]["id"], pb2["data"]["id"]]
    _, p = call("POST", "/rounds", {"code": f"R-{tag}"}, token=admin)
    rid = p["data"]["id"]
    call("POST", f"/rounds/{rid}/samples/mix", {
        "recipe": [{"batch_id": ids[0], "weight_g": 600},
                   {"batch_id": ids[1], "weight_g": 400}],
        "drinkable_note": "85度"}, token=admin)
    _, sp = call("GET", f"/rounds/{rid}/samples", token=admin)
    sample_id = sp["data"][0]["sample_id"]
    for i in range(1, 5):
        _, g = call("POST", f"/rounds/{rid}/groups",
                    {"name": f"G-{tag}-{i}"}, token=admin)
        call("POST", f"/groups/{g['data']['id']}/members",
             {"user_id": i + 1}, token=admin)
    for i, score in enumerate([80, 82, 85, 90]):
        call("POST", f"/samples/{sample_id}/scores", {"score": score},
             token=revs[i])
    for action in ("seal", "unblind", "authorize"):
        call("POST", f"/rounds/{rid}/{action}", token=admin)
    _, pl = call("GET", "/production/list", token=prod)
    auth_id = next(a["authorization_id"] for a in pl["data"]
                   if a["round_id"] == rid and a["status"] == "active")
    _, made = call("POST", f"/authorizations/{auth_id}/produce",
                   {"code": f"PB-{tag}", "total_weight_g": 1000}, token=prod)
    return made["data"]["id"], ids[0]


def main() -> None:
    global BASE
    tmpdir = tempfile.mkdtemp(prefix="tea_requisition_demo_")
    db_path = os.path.join(tmpdir, "requisition_demo.db")
    import socket
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    port_no = port.getsockname()[1]
    port.close()
    server = build_server("127.0.0.1", port_no, db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)
    BASE = f"http://127.0.0.1:{port_no}/api/v1"
    try:
        admin = login("admin", "admin123")
        prod = login("prod1", "prod123")
        revs = [login(f"rev{i}", "review123") for i in range(1, 5)]

        line("准备两个 1000g 正式生产批 PB-DEMO1 / PB-DEMO2")
        p1, ra1 = bootstrap(admin, prod, revs, "DEMO1")
        p2, _ = bootstrap(admin, prod, revs, "DEMO2")
        print(f"生产批 id: {p1}, {p2}")

        line("登记申请：R1 接受两批、R2 仅接受 P1，各需 800g")
        _, a1 = call("POST", "/requisitions", {
            "request_no": "REQ-DEMO-1", "shop_name": "门店甲",
            "required_weight_g": 800, "accepted_batch_ids": [p1, p2],
            "request_id": "demo-req-1"}, token=admin)
        r1 = a1["data"]
        _, a2 = call("POST", "/requisitions", {
            "request_no": "REQ-DEMO-2", "shop_name": "门店乙",
            "required_weight_g": 800, "accepted_batch_ids": [p1],
            "request_id": "demo-req-2"}, token=admin)
        r2 = a2["data"]
        assert r1["status"] == "allocatable" and r2["status"] == "allocatable"

        line("同时配齐建议：早单 R1 换批，保住只接受 P1 的后单 R2")
        _, sug = call("GET", "/requisitions/suggestions", token=admin)
        plan = {x["request_id"]: x["suggested_lines"]
                for x in sug["data"]["plan"]}
        print(json.dumps(sug["data"], ensure_ascii=False, indent=2))
        r2_lines = {l["production_batch_id"]: l["amount_mg"]
                    for l in plan[r2["id"]]}
        assert r2_lines == {p1: 800_000}, r2_lines
        assert sum(l["amount_mg"] for l in plan[r1["id"]]) == 800_000

        line("错误配法（R1 全拿 P1）会让 R2 缺货 -> 409 拒绝")
        st, bad = call("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "PK-BAD", "request_id": "demo-pick-bad",
            "lines": [{"production_batch_id": p1, "weight_g": 800}]},
            token=admin)
        assert st == 409, bad

        line("改用 200g P1 + 600g P2 足额拣 R1，R2 仍可配")
        _, pk1 = call("POST", f"/requisitions/{r1['id']}/picks", {
            "pick_no": "PK-DEMO-1", "request_id": "demo-pick-1",
            "lines": [{"production_batch_id": p1, "weight_g": 200},
                      {"production_batch_id": p2, "weight_g": 600}]},
            token=admin)
        assert pk1["data"]["status"] == "picked"
        _, d2 = call("GET", f"/requisitions/{r2['id']}", token=admin)
        assert d2["data"]["status"] == "allocatable"

        line("拣 R2（P1 800g）并交运，一单只交运一次")
        _, pk2 = call("POST", f"/requisitions/{r2['id']}/picks", {
            "pick_no": "PK-DEMO-2", "request_id": "demo-pick-2",
            "lines": [{"production_batch_id": p1, "weight_g": 800}]},
            token=admin)
        pkg2 = pk2["data"]["package_id"]
        _, ship = call("POST", f"/pick-packages/{pkg2}/ship", {
            "request_id": "demo-ship-2", "note": "交运门店乙"}, token=admin)
        assert ship["data"]["shop_name"] == "门店乙"
        st, _ = call("POST", f"/pick-packages/{pkg2}/ship", {
            "request_id": "demo-ship-again"}, token=admin)
        assert st == 409
        _, ships = call("GET", "/shipments", token=admin)
        print(f"交运记录 {len(ships['data'])} 条，拣货号 "
              f"{ships['data'][0]['pick_no']}")

        line("成品复核打开：含该批的已拣包整包暂扣")
        # Reopen a fresh batch + requisition for the recheck demonstration.
        p3, ra3 = bootstrap(admin, prod, revs, "DEMO3")
        _, a3 = call("POST", "/requisitions", {
            "request_no": "REQ-DEMO-3", "shop_name": "门店丙",
            "required_weight_g": 500, "accepted_batch_ids": [p3],
            "request_id": "demo-req-3"}, token=admin)
        r3 = a3["data"]
        _, pk3 = call("POST", f"/requisitions/{r3['id']}/picks", {
            "pick_no": "PK-DEMO-3", "request_id": "demo-pick-3",
            "lines": [{"production_batch_id": p3, "weight_g": 500}]},
            token=admin)
        pkg3 = pk3["data"]["package_id"]
        call("POST", f"/raw-batches/{ra3}/correct-source", {
            "new_submitter_id": 3, "reason": "成品复核联调"}, token=admin)
        _, held = call("GET", f"/requisitions/{r3['id']}", token=admin)
        assert held["data"]["status"] == "held"
        assert held["data"]["active_package"]["status"] == "held"
        st, _ = call("POST", f"/pick-packages/{pkg3}/ship", {
            "request_id": "demo-ship-held"}, token=admin)
        assert st == 409

        line("暂扣期间可整包退回；复核结束后申请重新可配")
        _, ret = call("POST", f"/pick-packages/{pkg3}/return", {
            "request_id": "demo-return-3", "reason": "暂扣退回"}, token=admin)
        assert ret["data"]["status"] == "returned"
        _, rcs = call("GET", "/rechecks", token=admin)
        rc_id = next(r["id"] for r in rcs["data"]
                     if r["production_batch_id"] == p3 and r["status"] == "open")
        call("POST", f"/rechecks/{rc_id}/resolve",
             {"note": "复核结束"}, token=admin)
        _, back = call("GET", f"/requisitions/{r3['id']}", token=admin)
        assert back["data"]["status"] == "allocatable", back["data"]["status"]

        line("历史记录可查：拣货包 / 退回 / 交运")
        _, pkgs = call("GET", "/pick-packages", token=admin)
        _, rets = call("GET", "/pick-returns", token=admin)
        print(f"拣货包 {len(pkgs['data'])} 个；退回 {len(rets['data'])} 次；"
              f"交运 {len(ships['data'])} 次")
        print("\n全部断言通过 ✔")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == "__main__":
    main()
