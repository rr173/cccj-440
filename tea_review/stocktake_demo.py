"""Runnable end-to-end demo for the loose-tea stocktake (散茶盘点).

Starts the REAL HTTP server on an ephemeral port with a throwaway database,
bootstraps one 1000 g formal production batch through the existing review ->
production workflow, then walks the required headline process:

    站务建盘点轮次（批次 + 两名不同称量人员 weigh1/weigh2）
      -> 两人各取开始号
      -> 一笔 300 g 领用拣货把散茶拣走，随后整包退回（账上一减一加）
      -> 两人各取结束号、各报一次实称重量（988 g / 688 g）
      -> 候选差额交集唯一 = -12000 mg（盘亏 12 g）
         · weigh1 的 988 g 对齐退回后的 1000 g 账面
         · weigh2 的 688 g 对齐拣走后的 700 g 账面
      -> 过账 -12 g，批次散茶 1000 g -> 988 g
      -> 此前可配的 990 g 领用单变为缺货；988 g 领用单仍可足额拣货；
         990 g 代销登记被库存校验拒绝

Every HTTP call is printed and the script asserts the invariants.

Run:
    python3 -m tea_review.stocktake_demo
"""
from __future__ import annotations

import json
import os
import socket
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
        if len(snippet) > 1800:
            snippet = snippet[:1800] + " …"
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


def bootstrap_batch(admin: str, prod: str, revs: list[str], tag: str) -> int:
    """Drive review -> seal -> unblind -> authorize -> produce."""
    _, pb = call("POST", "/raw-batches", {
        "code": f"RA-{tag}", "submitter_id": 1,
        "initial_weight_g": 2000, "description": f"stocktake demo {tag}"},
        token=admin)
    raw_id = pb["data"]["id"]
    _, p = call("POST", "/rounds", {"code": f"R-STOCK-{tag}"}, token=admin)
    rid = p["data"]["id"]
    _, mix = call("POST", f"/rounds/{rid}/samples/mix", {
        "recipe": [{"batch_id": raw_id, "weight_g": 1000}],
        "drinkable_note": "85度"}, token=admin)
    sample_id = mix["data"]["id"]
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
    _, made = call("POST", f"/authorizations/{auth_id}/produce", {
        "code": f"PB-STOCK-{tag}", "total_weight_g": 1000}, token=prod)
    return made["data"]["id"]


def main() -> None:
    global BASE
    tmpdir = tempfile.mkdtemp(prefix="tea_stocktake_demo_")
    db_path = os.path.join(tmpdir, "stocktake_demo.db")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = build_server("127.0.0.1", port, db_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)
    BASE = f"http://127.0.0.1:{port}/api/v1"
    try:
        admin = login("admin", "admin123")
        w1 = login("weigh1", "weigh123")
        w2 = login("weigh2", "weigh123")
        prod = login("prod1", "prod123")
        revs = [login(f"rev{i}", "review123") for i in range(1, 5)]

        line("准备一个 1000 g 正式生产批 PB-STOCK-HEAD（散茶初始账面 1,000,000 mg）")
        pb = bootstrap_batch(admin, prod, revs, "HEAD")
        print(f"生产批 id = {pb}")
        _, wlist = call("GET", "/weighers", token=admin, quiet=True)
        wids = {w["username"]: w["id"] for w in wlist["data"]}
        print(f"称量人员: {wids}（weigh1/weigh2 为种子账号，密码 weigh123）")

        line("预备一笔 300 g 领用单（稍后在取号区间内拣走又整包退回）")
        _, req = call("POST", "/requisitions", {
            "request_no": "REQ-STOCK-PK", "shop_name": "盘点演示门店",
            "required_weight_g": 300, "accepted_batch_ids": [pb],
            "request_id": "demo-req-pk"}, token=admin)
        req_pk = req["data"]["id"]
        assert req["data"]["status"] == "allocatable"

        line("站务用盘点号 PD-STOCK-001 选定批次与两名不同称量人员")
        _, rd = call("POST", "/stocktake-rounds", {
            "stocktake_no": "PD-STOCK-001",
            "note": "拣走又退回场景的不停业盘点",
            "production_batch_ids": [pb],
            "weigher_ids": [wids["weigh1"], wids["weigh2"]],
            "request_id": "demo-round"}, token=admin)
        rid = rd["data"]["id"]
        assert rd["data"]["status"] == "open"

        _, mine1 = call("GET", "/my/stocktake-assignments", token=w1,
                        quiet=True)
        _, mine2 = call("GET", "/my/stocktake-assignments", token=w2,
                        quiet=True)
        a1 = next(a["assignment_id"] for a in mine1["data"]
                  if a["round_id"] == rid and a["production_batch_id"] == pb)
        a2 = next(a["assignment_id"] for a in mine2["data"]
                  if a["round_id"] == rid and a["production_batch_id"] == pb)
        print(f"指派: weigh1 assignment={a1}, weigh2 assignment={a2}")

        line("两人分别在线取开始号（必须本人令牌）")
        _, t1s = call("POST", f"/stocktake-assignments/{a1}/tickets", {
            "kind": "start", "request_id": "demo-w1-start"}, token=w1)
        _, t2s = call("POST",
                       f"/stocktake-rounds/{rid}/batches/{pb}/tickets", {
                           "kind": "start", "request_id": "demo-w2-start"},
                       token=w2)
        print(f"开始号: weigh1 {t1s['data']['ticket_no']} "
              f"(seq={t1s['data']['order_seq']}); "
              f"weigh2 {t2s['data']['ticket_no']} "
              f"(seq={t2s['data']['order_seq']})")

        line("区间内业务照常：300 g 拣走（散茶 1000g -> 700g），随后整包退回（-> 1000g）")
        _, pk = call("POST", f"/requisitions/{req_pk}/picks", {
            "pick_no": "PK-STOCK-001", "request_id": "demo-pick",
            "lines": [{"production_batch_id": pb, "weight_g": 300}]},
            token=admin)
        pkg = pk["data"]["package_id"]
        assert pk["data"]["status"] == "picked"
        _, ret = call("POST", f"/pick-packages/{pkg}/return", {
            "request_id": "demo-return", "reason": "盘点演示：拣走后整包退回"},
            token=admin)
        assert ret["data"]["status"] == "returned"
        call("POST", f"/requisitions/{req_pk}/cancel", {
            "request_id": "demo-req-cancel", "reason": "拣退演示单作废"},
            token=admin)

        line("两人取结束号，随后各报一次实称全部散茶重量（整数毫克）")
        _, t1e = call("POST", f"/stocktake-assignments/{a1}/end-ticket",
                      {"request_id": "demo-w1-end"}, token=w1)
        _, t2e = call("POST", f"/stocktake-assignments/{a2}/tickets", {
            "kind": "end", "request_id": "demo-w2-end"}, token=w2)
        print(f"结束号: weigh1 {t1e['data']['ticket_no']} "
              f"(seq={t1e['data']['order_seq']}); "
              f"weigh2 {t2e['data']['ticket_no']} "
              f"(seq={t2e['data']['order_seq']})")
        # 真实差额为盘亏 12 g：w1 在退回后称量 -> 988 g；
        # w2 在拣走未退回期间称量 -> 688 g（两人都不知道秤赶在哪笔账前后）。
        _, r1 = call("POST", f"/stocktake-assignments/{a1}/reading", {
            "weight_mg": 988_000, "request_id": "demo-w1-reading"}, token=w1)
        _, r2 = call("POST",
                     f"/stocktake-rounds/{rid}/batches/{pb}/reading", {
                         "weight_g": 688.0,
                         "request_id": "demo-w2-reading"}, token=w2)
        assert r1["data"]["weight_mg"] == 988_000
        assert r2["data"]["weight_mg"] == 688_000

        line("站务查本轮资料：两份读数的候选差额、共同候选与区间出入账依据")
        _, detail = call("GET", f"/stocktake-rounds/{rid}", token=admin)
        d = detail["data"]
        b = d["batches"][0]
        for av in b["assignments"]:
            print(f"\n称量员 {av['weigher_display_name']} "
                  f"读数 {av['reading_mg']} mg，候选差额集合 "
                  f"{av['candidate_diffs_mg']} mg")
            for c in av["candidate_books"]:
                entry = c["entry"]
                basis = ""
                if entry:
                    basis = (f" 依据={entry['kind_label']} "
                             f"单号={entry['document_no']} "
                             f"变动={entry['delta_mg']}mg")
                print(f"  候选账面 {c['book_mg']:>8d} mg "
                      f"({c['point_label']}) -> 差额 {c['diff_mg']:>8d} mg"
                      f"{basis}")
        print(f"\n共同候选: {b['candidate_common_diffs_mg']} mg；"
              f"判定: {b['verdict']}；整轮可过账: {d['postable']}")
        assert b["verdict"] == "unique"
        assert b["candidate_common_diffs_mg"] == [-12_000]
        assert d["postable"] is True

        line("过账前先登记 990 g 领用单：账面 1000 g 时它可配")
        _, big = call("POST", "/requisitions", {
            "request_no": "REQ-STOCK-BIG", "shop_name": "盘点后大门店",
            "required_weight_g": 990, "accepted_batch_ids": [pb],
            "request_id": "demo-req-big"}, token=admin)
        big_id = big["data"]["id"]
        assert big["data"]["status"] == "allocatable"

        line("站务整轮过账：唯一差额 -12,000 mg 只调整该批散茶")
        _, posted = call("POST", f"/stocktake-rounds/{rid}/post", {
            "request_id": "demo-post"}, token=admin)
        p = posted["data"]
        receipt = p["posting"][0]
        print(f"轮次状态={p['status']}；实际过账差额="
              f"{receipt['posted_diff_mg']} mg；"
              f"修正前散茶={receipt['book_before_mg']} mg；"
              f"修正后散茶={receipt['book_after_mg']} mg")
        assert p["status"] == "posted"
        assert receipt["posted_diff_mg"] == -12_000
        assert receipt["book_after_mg"] == 988_000

        line("盘点影响后续配货与代销校验")
        _, big_after = call("GET", f"/requisitions/{big_id}", token=admin,
                            quiet=True)
        print(f"990 g 领用单 {big_after['data']['request_no']} 过账后状态: "
              f"{big_after['data']['status']}（盘亏 12 g 后变为缺货等待）")
        assert big_after["data"]["status"] == "waiting"
        _, sug = call("GET", "/requisitions/suggestions", token=admin,
                      quiet=True)
        bulk = [x for x in sug["data"]["bulk_available"]
                if x["production_batch_id"] == pb][0]
        print(f"配货建议中的该批散茶余量: {bulk['available_mg']} mg "
              f"({bulk['available_weight_g']} g)")
        assert bulk["available_mg"] == 988_000

        st_bad, sale_bad = call("POST", "/consignment/sales", {
            "sale_no": "SL-STOCK-990", "production_batch_id": pb,
            "sold_weight_g": 990, "received_cents": 9900,
            "request_id": "demo-sale-bad"}, token=admin)
        print(f"代销 990 g（超过修正后余量）-> HTTP {st_bad}: "
              f"{sale_bad['error']['message']}")
        assert st_bad == 409

        _, ok_req = call("POST", "/requisitions", {
            "request_no": "REQ-STOCK-OK", "shop_name": "准量门店",
            "required_weight_g": 988, "accepted_batch_ids": [pb],
            "request_id": "demo-req-ok"}, token=admin)
        ok_id = ok_req["data"]["id"]
        assert ok_req["data"]["status"] == "allocatable"
        _, ok_pick = call("POST", f"/requisitions/{ok_id}/picks", {
            "pick_no": "PK-STOCK-OK", "request_id": "demo-pick-ok",
            "lines": [{"production_batch_id": pb, "weight_g": 988}]},
            token=admin)
        print(f"988 g 领用单足额拣货 -> HTTP 200, 包状态 "
              f"{ok_pick['data']['status']}（改后余量正好够用）")
        assert ok_pick["data"]["status"] == "picked"

        line("结案后可查原始读数、判断依据与实际过账差额")
        _, frozen = call("GET", f"/stocktake-rounds/{rid}", token=admin,
                         quiet=True)
        fd = frozen["data"]
        fb = fd["batches"][0]
        print(f"轮次 {fd['round_no']} 状态={fd['status']}")
        print("原始读数:",
              sorted((a["weigher_display_name"], a["reading_mg"])
                     for a in fb["assignments"]))
        print("共同候选:", fb["candidate_common_diffs_mg"],
              "实际过账:", fb["posted_diff_mg"], "mg")
        assert fd["status"] == "posted"
        assert fb["posted_diff_mg"] == -12_000

        print("\n全部断言通过 ✔  两次称量在「拣走又退回」区间内合出唯一 "
              "-12 g 差额，并已驱动后续领用缺货/准量拣货与代销校验。")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__ == "__main__":
    main()
